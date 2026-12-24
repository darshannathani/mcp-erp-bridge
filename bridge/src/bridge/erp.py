"""Client of the ERP's SOAP API.

The rule that matters: a change is never written twice. Z_PO_CHANGE is sent at most once per
call, and it ends in one of three ways: success, ErpRefused (the ERP said no, nothing was
written) or OutcomeUnknown (anything else; it may have been written).

Cancelling change() also means the outcome is unknown: the request may be on its way.
"""

import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal

import httpx

from bridge import soap
from bridge.config import Settings
from bridge.models import HistoryEntry, Order, OrderSummary

log = logging.getLogger(__name__)

# (operation, request fields, reply fields or None, error or None)
OnCall = Callable[[str, dict, dict | None, str | None], Awaitable[None]]

_CHANGE = "Z_PO_CHANGE"
_LOGOFF = "Z_LOGOFF"
# Sending one of these again does no harm. A second logon leaves at most an unused session
# that expires, and a session may lock an order it already holds. Unlock and logoff are not
# here: repeating one that did succeed is answered with an error. Change must never be.
_REPEATABLE = {"Z_LOGON", "Z_PO_LIST", "Z_PO_READ", "Z_PO_LOCK", "Z_PO_HISTORY"}
_ATTEMPTS = 3
_LOCKED = "020"
_REMOVED = "[removed]"
_HEADERS = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""'}


class ErpRefused(Exception):
    """The ERP answered with an error. Nothing was written."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code} {message}")
        self.code = code
        self.message = message


class ErpLocked(ErpRefused):
    """Another session holds the order."""


class ErpUnavailable(Exception):
    """No usable answer to an operation that is not a change."""


class OutcomeUnknown(Exception):
    """No usable answer to a change. It may or may not have been written."""


class ErpClient:
    def __init__(
        self,
        settings: Settings,
        on_call: OnCall | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._settings = settings
        self._on_call = on_call
        self._transport = transport

    async def find_orders(
        self,
        supplier: str | None,
        status: str | None,
        date_from: date | None,
        date_to: date | None,
        limit: int,
    ) -> tuple[list[OrderSummary], bool]:
        """Orders that match, and whether there are more than the limit."""
        fields = {}
        if supplier:
            number = re.fullmatch("[0-9]+", supplier)
            fields["LIFNR" if number else "NAME1"] = supplier
        if status:
            fields["STATUS"] = soap.STATUS_CODES[status]
        if date_from:
            fields["EINDT_FROM"] = soap.format_date(date_from)
        if date_to:
            fields["EINDT_TO"] = soap.format_date(date_to)
        fields["MAXROWS"] = str(limit)
        async with self.session() as session:
            return await session._call("Z_PO_LIST", fields, soap.read_order_list)

    async def get_order(self, number: str) -> Order:
        async with self.session() as session:
            return await session.read(number)

    @contextlib.asynccontextmanager
    async def session(self):
        """Log on, and log off when the block is left, however it is left."""
        credentials = {"USER": self._settings.erp_user, "PASSWORD": self._settings.erp_password}
        session = ErpSession(self, await self._call("Z_LOGON", credentials, soap.read_logon))
        try:
            yield session
        finally:
            try:
                await session.logoff()
            except Exception as exception:
                # The ERP ends an idle session by itself. What the block did matters more.
                log.warning("Z_LOGOFF failed with %s", type(exception).__name__)

    async def _call(self, operation: str, fields: dict[str, str], read=None):
        """Send an operation and return what read makes of the reply."""
        attempts = _ATTEMPTS if operation in _REPEATABLE else 1
        for attempt in range(1, attempts + 1):
            try:
                return await self._send(operation, fields, read)
            except ErpUnavailable:
                if attempt == attempts:
                    raise

    async def _send(self, operation: str, fields: dict[str, str], read):
        """One attempt: send, check the reply, tell on_call."""
        # Building fails before anything is sent, so it is not an unknown outcome.
        content = soap.build_request(operation, fields)
        result = None
        try:
            reply = await self._exchange(operation, content)
            result = reply.as_dict()
            if reply.type == "E":
                refusal = ErpLocked if reply.number == _LOCKED else ErpRefused
                raise refusal(reply.number, self._redact(reply.message, fields.get("SESSION_ID")))
            value = read(reply.element) if read else None
        except ErpRefused as refusal:
            error = f"E {reply.id} {refusal.code}: {refusal.message}"
            await self._report(operation, fields, result, error)
            raise
        except asyncio.CancelledError:
            if operation == _CHANGE:
                await self._report(operation, fields, None, "cancelled, outcome unknown")
            raise
        except Exception as exception:
            # Deliberately everything: whatever went wrong after sending, a change
            # may have been written.
            reason = self._reason(operation, fields, exception)
            await self._report(operation, fields, None, reason)
            failure = OutcomeUnknown if operation == _CHANGE else ErpUnavailable
            raise failure(f"{operation}: {reason}") from None
        await self._report(operation, fields, result, None)
        return value

    async def _exchange(self, operation: str, content: bytes) -> soap.Reply:
        settings = self._settings
        url = settings.erp_change_url if operation == _CHANGE else settings.erp_read_url
        # A client per call, so every call has a connection of its own and a network fault
        # set up now applies to it. httpx does not send a request again by itself.
        async with asyncio.timeout(self._timeout(operation)):
            async with httpx.AsyncClient(
                transport=self._transport, timeout=None, trust_env=False
            ) as client:
                response = await client.post(url, content=content, headers=_HEADERS)
        if response.status_code != 200:
            # A SOAP fault arrives this way. Whatever the body says, it is not an answer.
            detail = ""
            try:
                soap.parse_reply(operation, response.content)
            except soap.BadReply as bad:
                detail = f": {bad}"
            raise soap.BadReply(f"HTTP {response.status_code}{detail}")
        return soap.parse_reply(operation, response.content)

    def _timeout(self, operation: str) -> float:
        limits = self._settings.limits
        # The ERP answers logoff only after the session's running request has ended.
        if operation == _LOGOFF:
            return limits.erp_logoff_timeout_seconds
        return limits.erp_timeout_seconds

    def _reason(self, operation: str, fields: dict, exception: Exception) -> str:
        """Why a call failed, without secrets."""
        if isinstance(exception, TimeoutError):
            return f"no reply within {self._timeout(operation)} s"
        if not isinstance(exception, soap.BadReply):
            return type(exception).__name__
        return self._redact(str(exception), fields.get("SESSION_ID"))

    def _redact(self, value, session_id: str | None):
        """Remove secrets from text the ERP sent, which may quote the request."""
        if isinstance(value, dict):
            return {name: self._redact(item, session_id) for name, item in value.items()}
        if isinstance(value, list):
            return [self._redact(item, session_id) for item in value]
        secrets = (self._settings.erp_password, self._settings.erp_user, session_id)
        # Longest first: one secret may hold another.
        for secret in sorted(filter(None, secrets), key=len, reverse=True):
            value = value.replace(secret, _REMOVED)
        return value

    async def _report(
        self, operation: str, fields: dict, result: dict | None, error: str | None
    ) -> None:
        if self._on_call is None:
            return
        request = {name: value for name, value in fields.items() if name != "PASSWORD"}
        if result is not None:
            result = self._redact(result, fields.get("SESSION_ID"))
        for values in (request, result):
            if values and "SESSION_ID" in values:
                values["SESSION_ID"] = _REMOVED
        # A task of its own, shielded: cancelling the caller does not drop the record. The
        # cancellation waits for it, which the time limit in _record bounds, and then goes on.
        record = asyncio.create_task(self._record(operation, request, result, error))
        cancellation = None
        while not record.done():
            try:
                await asyncio.shield(record)
            except asyncio.CancelledError as cancelled:
                cancellation = cancelled
        if cancellation:
            raise cancellation

    async def _record(
        self, operation: str, request: dict, result: dict | None, error: str | None
    ) -> None:
        """Run on_call. Nothing it does changes the outcome of the ERP call."""
        try:
            async with asyncio.timeout(self._settings.limits.audit_timeout_seconds):
                await self._on_call(operation, request, result, error)
        except (Exception, asyncio.CancelledError) as exception:
            # In this task a CancelledError is the callback's own, never the caller's.
            # Type only: the message may hold a secret.
            log.error("on_call for %s failed with %s", operation, type(exception).__name__)


class ErpSession:
    """One logon. Locks belong to it and end with it."""

    def __init__(self, client: ErpClient, session_id: str):
        self._client = client
        self._session_id = session_id
        self._logged_off = False

    async def lock(self, number: str) -> None:
        await self._call("Z_PO_LOCK", {"EBELN": number})

    async def read(self, number: str) -> Order:
        def read_it(element) -> Order:
            order = soap.read_order(element)
            # Everything after trusts that this is the order asked for.
            if order.number != number:
                raise soap.BadReply("The reply is about another order")
            return order

        return await self._call("Z_PO_READ", {"EBELN": number}, read_it)

    async def change(
        self,
        number: str,
        line: int,
        reference: str,
        *,
        delivery_date: date | None = None,
        quantity: Decimal | None = None,
    ) -> None:
        """Change a locked order line, sending the request once."""
        if delivery_date is None and quantity is None:
            raise ValueError("A change needs a delivery date or a quantity")
        fields = {"EBELN": number, "EBELP": soap.format_line(line)}
        if delivery_date is not None:
            fields["EINDT"] = soap.format_date(delivery_date)
        if quantity is not None:
            fields["MENGE"] = soap.format_quantity(quantity)
        fields["XREF"] = reference
        await self._call(_CHANGE, fields, soap.read_change_counter)

    async def history(self, number: str) -> list[HistoryEntry]:
        return await self._call("Z_PO_HISTORY", {"EBELN": number}, soap.read_history)

    async def unlock(self, number: str) -> None:
        await self._call("Z_PO_UNLOCK", {"EBELN": number})

    async def logoff(self) -> None:
        """End the session. It waits for a running request and releases the locks."""
        if self._logged_off:
            return
        # A refusal means the ERP has ended the session already. After any other
        # failure the session may live on, so a later call tries again.
        with contextlib.suppress(ErpRefused):
            await self._call(_LOGOFF, {})
        self._logged_off = True

    async def _call(self, operation: str, fields: dict[str, str], read=None):
        return await self._client._call(operation, {"SESSION_ID": self._session_id} | fields, read)
