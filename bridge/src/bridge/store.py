"""Proposed changes and the audit log, in PostgreSQL.

The database enforces the life of a change (see store/01-schema.sql): this code can propose
and report progress, but it can not approve.

A write that fails raises StoreUnavailable if it was certainly not made, and
StoreOutcomeUnknown if it may have been: the statement that commits it was on its way.
"""

import asyncio
import contextlib
import re
import socket
import uuid
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from bridge.config import Limits, Settings, load_limits
from bridge.erp import OnCall

_UNFINISHED = "('pending', 'approved', 'saving', 'checking')"
_EXPIRE = (
    "UPDATE changes SET state = 'expired', finished_at = now()"
    " WHERE state = 'pending' AND expires_at <= now()"
)
_FINISHED = {"saved", "rejected", "expired", "conflict", "failed", "needs_attention"}
_PROGRESS_FIELDS = {"detail", "resend_count", "checking_since"}
_SECRET_KEYS = {"password", "session_id", "authorization"}
_REMOVED = "[removed]"
# PostgreSQL can't hold NUL or half a surrogate pair.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def _audited(update: str) -> str:
    """An UPDATE of changes that returns the rows and writes their audit rows with them.

    In one statement, so that the audit log has a move exactly if it was made. Its last
    parameter is the state the changes come from.
    """
    return (
        f"WITH moved AS ({update} RETURNING *), logged AS ("
        "INSERT INTO audit_log (actor_kind, actor, action, change_id, request, result)"
        " SELECT 'worker', 'bridge', 'change_state', id, jsonb_build_object('from', %s::text),"
        " jsonb_build_object('state', state, 'detail', detail, 'resend_count', resend_count)"
        " FROM moved) SELECT * FROM moved"
    )


@dataclass(frozen=True)
class Change:
    id: uuid.UUID
    order_number: str
    line: int
    kind: str  # delivery_date or quantity
    before: str
    after: str
    change_counter: int
    reason: str
    agent: str
    state: str
    detail: str | None
    resend_count: int
    checking_since: datetime | None
    created_at: datetime
    expires_at: datetime
    decided_by: str | None
    decided_at: datetime | None
    finished_at: datetime | None
    description: str
    supplier_name: str
    unit: str


class LineBusy(Exception):
    """The order line has an unfinished change already."""

    def __init__(self, change_id: uuid.UUID):
        super().__init__(f"The line has an unfinished change: {change_id}")
        self.change_id = change_id


class StoreUnavailable(Exception):
    """The database did not do the work: nothing was written. The message holds no secrets."""


class StoreOutcomeUnknown(Exception):
    """A write that was not confirmed. It may have been made. The message holds no secrets.

    Deliberately not a StoreUnavailable, so that it is never taken to mean "not written".
    """


class Store:
    def __init__(
        self, database_url: str, secrets: Iterable[str] = (), limits: Limits | None = None
    ):
        """secrets are removed wherever they turn up in an audit row."""
        self._url = database_url
        self._limits = limits or load_limits()
        password = conninfo_to_dict(database_url).get("password")
        # Longest first: one secret may hold another.
        self._secrets = sorted(filter(None, {*secrets, password}), key=len, reverse=True)

    @classmethod
    def from_settings(cls, settings: Settings) -> "Store":
        secrets = [*settings.agent_tokens.values(), settings.erp_password]
        return cls(settings.database_url, secrets, settings.limits)

    async def create_change(
        self,
        *,
        order_number: str,
        line: int,
        kind: str,
        before: str,
        after: str,
        change_counter: int,
        reason: str,
        agent: str,
        description: str,
        supplier_name: str,
        unit: str,
        lifetime: timedelta,
    ) -> Change:
        """Store a pending change. Raises LineBusy if the line has an unfinished one."""
        values = (order_number, line, kind, before, after, change_counter, reason, agent,
                  description, supplier_name, unit, lifetime)  # fmt: skip
        # Twice more in case the change in the way finishes between the two statements.
        for _ in range(3):
            busy = None
            async with (
                self._connect() as (connection, committing),
                connection.transaction(),
            ):
                await connection.execute(
                    _audited(f"{_EXPIRE} AND order_number = %s AND line = %s"),
                    (order_number, line, "pending"),
                )
                cursor = connection.cursor(row_factory=class_row(Change))
                await cursor.execute(
                    "INSERT INTO changes (order_number, line, kind, before, after, change_counter,"
                    " reason, agent, description, supplier_name, unit, expires_at)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now() + %s)"
                    f" ON CONFLICT (order_number, line) WHERE state IN {_UNFINISHED} DO NOTHING"
                    " RETURNING *",
                    values,
                )
                change = await cursor.fetchone()
                if change is None:
                    await cursor.execute(
                        "SELECT * FROM changes WHERE order_number = %s AND line = %s"
                        f" AND state IN {_UNFINISHED}",
                        (order_number, line),
                    )
                    busy = await cursor.fetchone()
                else:
                    committing()  # the block ends here, and that sends COMMIT
            if change:
                return change
            if busy:
                raise LineBusy(busy.id)
        raise StoreUnavailable("The line's changes kept moving")

    async def get_change(self, change_id: uuid.UUID) -> Change | None:
        rows = await self._changes("SELECT * FROM changes WHERE id = %s", (change_id,))
        return rows[0] if rows else None

    async def claim_approved(self) -> Change | None:
        """Take the approved change that was decided first and mark it saving."""
        rows = await self._changes(
            _audited(
                "UPDATE changes SET state = 'saving' WHERE id ="
                " (SELECT id FROM changes WHERE state = 'approved'"
                "  ORDER BY decided_at FOR UPDATE SKIP LOCKED LIMIT 1)"
            ),
            ("approved",),
            writes=True,
        )
        return rows[0] if rows else None

    async def move(
        self,
        id: uuid.UUID,
        from_state: str,
        to_state: str,
        *,
        if_resend_count: int | None = None,
        **fields,
    ) -> bool:
        """Move a change on. False if it was not in from_state.

        With if_resend_count, also False if it was not at that count. So a move that reaches
        the database late can't touch a later attempt.
        fields may be detail, resend_count and checking_since. finished_at is set here.
        """
        if unknown := set(fields) - _PROGRESS_FIELDS:
            raise ValueError(f"move can't set {', '.join(sorted(unknown))}")
        assignments = [sql.SQL("state = %s")]
        assignments += [sql.SQL("{} = %s").format(sql.Identifier(name)) for name in fields]
        if to_state in _FINISHED:
            assignments.append(sql.SQL("finished_at = now()"))
        update = "UPDATE changes SET {} WHERE id = %s AND state = %s"
        params = [to_state, *fields.values(), id, from_state]
        if if_resend_count is not None:
            update += " AND resend_count = %s"
            params.append(if_resend_count)
        statement = sql.SQL(_audited(update)).format(sql.SQL(", ").join(assignments))
        return len(await self._changes(statement, (*params, from_state), writes=True)) == 1

    async def recover_interrupted(self) -> int:
        """What nobody is saving any more may or may not have been written: check it.

        Only for when no change is being saved.
        """
        statement = _audited(
            "UPDATE changes SET state = 'checking', checking_since = now() WHERE state = 'saving'"
        )
        return len(await self._changes(statement, ("saving",), writes=True))

    async def list_checking(self) -> list[Change]:
        return await self._changes(
            "SELECT * FROM changes WHERE state = 'checking' ORDER BY checking_since"
        )

    async def expire_old(self) -> int:
        """Expire the pending changes whose time is up."""
        return len(await self._changes(_audited(_EXPIRE), ("pending",), writes=True))

    async def audit(
        self,
        actor_kind: str,
        actor: str,
        action: str,
        change_id: uuid.UUID | None = None,
        request: dict | None = None,
        result: dict | None = None,
    ) -> None:
        """Write an audit row, without secrets."""
        row = (
            actor_kind,
            actor,
            action,
            change_id,
            None if request is None else Jsonb(self._clean(request)),
            None if result is None else Jsonb(self._clean(result)),
        )
        async with self._connect() as (connection, committing):
            committing()
            await connection.execute(
                "INSERT INTO audit_log (actor_kind, actor, action, change_id, request, result)"
                " VALUES (%s, %s, %s, %s, %s, %s)",
                row,
            )

    def _clean(self, value):
        """A copy fit for jsonb, with secrets removed."""
        if isinstance(value, dict):
            return {
                self._clean(str(name)): _REMOVED
                if str(name).lower() in _SECRET_KEYS
                else self._clean(item)
                for name, item in value.items()
            }
        if isinstance(value, list | tuple):
            return [self._clean(item) for item in value]
        if value is None or isinstance(value, bool | int | float):
            return value
        # Everything else as text. A Decimal stays exact this way, however large.
        text = value.isoformat() if isinstance(value, date) else str(value)
        return _UNSTORABLE.sub("\ufffd", self._redact(text))

    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, _REMOVED)
        return text

    async def _changes(
        self, statement: str | sql.Composed, params: tuple = (), writes: bool = False
    ) -> list[Change]:
        async with self._connect() as (connection, committing):
            if writes:
                committing()
            cursor = connection.cursor(row_factory=class_row(Change))
            await cursor.execute(statement, params)
            return await cursor.fetchall()

    @contextlib.asynccontextmanager
    async def _connect(self):
        """A connection for one operation, so a restarted database needs no care.

        Each statement commits by itself, unless a transaction is opened. Yields the
        connection and committing(), to be called before sending what commits a write.
        """
        failure = StoreUnavailable
        limits = self._limits
        loop = asyncio.get_running_loop()
        deadline = loop.time() + limits.store_timeout_seconds
        hung_up = False

        def committing() -> None:
            nonlocal failure
            failure = StoreOutcomeUnknown

        def hang_up(connection: psycopg.AsyncConnection) -> None:
            # Cancelling would wait for the server once more. This ends every wait at once.
            nonlocal hung_up
            hung_up = True
            with contextlib.suppress(OSError, psycopg.Error):
                family = socket.AF_INET  # not looked at when shutting down
                with socket.fromfd(connection.fileno(), family, socket.SOCK_STREAM) as end:
                    end.shutdown(socket.SHUT_RDWR)

        try:
            connection = await psycopg.AsyncConnection.connect(
                self._url,
                autocommit=True,
                connect_timeout=5,
                options=f"-c statement_timeout={limits.store_statement_timeout_seconds}s",
            )
            timer = loop.call_at(deadline, hang_up, connection)
            try:
                async with connection:
                    yield connection, committing
            finally:
                timer.cancel()
        except psycopg.Error as error:
            if hung_up:
                raise failure(f"no answer within {limits.store_timeout_seconds} s") from None
            if error.diag.severity_nonlocalized == "ERROR":
                # The server answered that it did not do it, and rolled back.
                # Type and code only: the message may quote a row.
                raise StoreUnavailable(f"{type(error).__name__} {error.sqlstate}") from None
            cause = f"{type(error).__name__} {error.sqlstate or ''}: {error}"
            raise failure(self._redact(cause)) from None


# Who is acting, for the audit rows of ERP calls: (actor kind, actor, change ID).
_acting: ContextVar[tuple[str, str, uuid.UUID | None]] = ContextVar(
    "acting", default=("worker", "bridge", None)
)


@contextlib.contextmanager
def acting_as(actor_kind: str, actor: str, change_id: uuid.UUID | None = None):
    """ERP calls made inside the block are audited under this name."""
    token = _acting.set((actor_kind, actor, change_id))
    try:
        yield
    finally:
        _acting.reset(token)


def erp_audit(store: Store) -> OnCall:
    """The on_call of an ErpClient that writes to the audit log."""

    async def on_call(operation: str, request: dict, reply: dict | None, error: str | None) -> None:
        actor_kind, actor, change_id = _acting.get()
        await store.audit(
            actor_kind, actor, operation, change_id, request, {"reply": reply, "error": error}
        )

    return on_call
