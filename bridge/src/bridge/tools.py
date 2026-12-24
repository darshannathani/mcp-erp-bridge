"""The five tools agents see. There is none to approve: only a person decides.

Text that came from the ERP is returned in fields of its own, never inside a message of ours.
"""

import logging
import re
import uuid
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal

from bridge.config import Settings
from bridge.erp import ErpClient, ErpRefused, ErpUnavailable
from bridge.mcp import Tool, ToolError
from bridge.models import Order
from bridge.rules import RuleBroken, check_delivery_date, check_quantity, check_reason, plain
from bridge.store import (
    Change,
    LineBusy,
    Store,
    StoreOutcomeUnknown,
    StoreUnavailable,
    acting_as,
)

log = logging.getLogger(__name__)

ERP_DOWN = "The ERP is not answering. Nothing was changed. Try again later."
STORE_DOWN = "The bridge's store is not available. Nothing was changed. Try again later."
# A status is asked about a change that may well have been saved: no claim about changes.
_NO_STATUS = "The bridge's store is not available, so the status can't be read. Ask again later."
_NOT_CONFIRMED = (
    "The bridge's store did not confirm the proposal, so it may or may not have been stored. "
    "Nothing is written to the ERP unless a person decides so. Propose it again: if it was "
    "stored, the answer names its change ID."
)
_NO_SUCH_CHANGE = "There is no change with this ID."
_NEXT_STEP = (
    "A person must approve this on the approval page. Use get_change_status to follow it."
)
_ORDER_NOT_FOUND = "010"
# Characters that neither XML nor the database can hold.
_UNUSABLE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")

_WHAT_HAPPENED = {
    "pending": "Waiting for a person to decide on the approval page. Nothing has been written "
    "to the ERP. It expires at expires_at. Ask again later.",
    "approved": "A person accepted it, and it is waiting to be saved. Ask again shortly.",
    "saving": "It is being saved to the ERP. Ask again shortly.",
    "checking": "The bridge has no record of the ERP's confirmation, so it is checking whether "
    "the change was saved. Do not propose it again. Ask again shortly.",
    "saved": "The change was saved to the ERP.",
    "rejected": "A person rejected it. Nothing was written to the ERP. Do not propose it again "
    "unless a person asks you to.",
    "expired": "Nobody decided in time. Nothing was written to the ERP. You may propose it again.",
    "conflict": "Not saved: the order changed in the ERP after the preview, and nothing was "
    "written. Read the order again with get_purchase_order and make a new proposal.",
    "failed": "The change was not saved and nothing was written to the ERP. Read the order "
    "again with get_purchase_order before making a new proposal.",
    "needs_attention": "The bridge could not confirm that the change was saved, and has stopped "
    "trying. The detail says what is known. "
    "A person must check the ERP. Do not propose it again.",
}


def build_tools(
    erp: ErpClient, store: Store, settings: Settings, clock: Callable[[], datetime]
) -> list[Tool]:
    """clock returns the current time, with a time zone."""
    limits = settings.limits

    def today() -> date:
        return clock().astimezone(settings.timezone).date()

    async def find_purchase_orders(arguments: dict, agent: str) -> dict:
        supplier = arguments.get("supplier")
        if supplier is not None:
            _check_text("supplier", supplier)
        date_from, date_to = (
            _parse_date(name, arguments[name]) if name in arguments else None
            for name in ("delivery_date_from", "delivery_date_to")
        )
        orders, more = await erp.find_orders(
            supplier, arguments.get("status"), date_from, date_to, arguments.get("limit", 20)
        )
        return {
            "orders": [
                {
                    "order_number": order.number,
                    "supplier_number": order.supplier_number,
                    "supplier_name": order.supplier_name,
                    "status": order.status,
                    "next_delivery_date": order.next_delivery_date.isoformat(),
                }
                for order in orders
            ],
            "more_exist": more,
        }

    async def read_order(number: str) -> Order:
        try:
            return await erp.get_order(number)
        except ErpRefused as refusal:
            if refusal.code != _ORDER_NOT_FOUND:
                raise
            raise ToolError(f"There is no purchase order {number}.") from None

    async def get_purchase_order(arguments: dict, agent: str) -> dict:
        order = await read_order(arguments["order_number"])
        return {
            "order_number": order.number,
            "supplier_number": order.supplier_number,
            "supplier_name": order.supplier_name,
            "status": order.status,
            "lines": [
                {
                    "line": line.line,
                    "description": line.description,
                    "quantity": plain(line.quantity),
                    "received_quantity": plain(line.received),
                    "unit": line.unit,
                    "delivery_date": line.delivery_date.isoformat(),
                }
                for line in order.lines
            ],
        }

    async def propose(arguments: dict, agent: str, kind: str, check: Callable) -> dict:
        """check(order, line number, reason) applies the rules and returns the new value."""
        number, line_number = arguments["order_number"], arguments["line"]
        _check_text("reason", arguments["reason"])
        try:
            reason = check_reason(arguments["reason"], limits)
            order = await read_order(number)
            after = check(order, line_number)
        except RuleBroken as broken:
            raise ToolError(broken.message) from None
        # The rules have made sure that the line exists.
        line = next(line for line in order.lines if line.line == line_number)
        before = (
            plain(line.quantity) if kind == "quantity" else line.delivery_date.isoformat()
        )
        try:
            change = await store.create_change(
                order_number=number,
                line=line_number,
                kind=kind,
                before=before,
                after=after,
                change_counter=order.change_counter,
                reason=reason,
                agent=agent,
                description=line.description,
                supplier_name=order.supplier_name,
                unit=line.unit,
                lifetime=timedelta(minutes=limits.approval_expiry_minutes),
            )
        except LineBusy as busy:
            other = await store.get_change(busy.change_id)
            # An agent learns the IDs of its own changes only.
            if other is None or other.agent != agent:
                raise ToolError(
                    "This line already has an unfinished change by another agent. "
                    "Try again later."
                ) from None
            raise ToolError(
                f"This line already has an unfinished change: {busy.change_id}. "
                "Use get_change_status to follow it."
            ) from None
        return _summary(change, change.state) | {"next_step": _NEXT_STEP}

    async def propose_delivery_date_change(arguments: dict, agent: str) -> dict:
        new = _parse_date("new_date", arguments["new_date"])

        def check(order: Order, line: int) -> str:
            check_delivery_date(order, line, new, today(), limits)
            return new.isoformat()

        return await propose(arguments, agent, "delivery_date", check)

    async def propose_quantity_change(arguments: dict, agent: str) -> dict:
        new = Decimal(arguments["new_quantity"])

        def check(order: Order, line: int) -> str:
            check_quantity(order, line, new, limits)
            return plain(new)

        return await propose(arguments, agent, "quantity", check)

    async def get_change_status(arguments: dict, agent: str) -> dict:
        change_id = _parse_id(arguments["change_id"])
        change = await store.get_change(change_id) if change_id else None
        if change is None or change.agent != agent:
            raise ToolError(_NO_SUCH_CHANGE)
        state = change.state
        # It may not have been swept yet.
        if state == "pending" and change.expires_at <= clock():
            state = "expired"
        return _summary(change, state) | {
            "what_happened": _WHAT_HAPPENED[state],
            "detail": change.detail,
        }

    def _summary(change: Change, state: str) -> dict:
        return {
            "change_id": str(change.id),
            "state": state,
            "order_number": change.order_number,
            "line": change.line,
            "field": change.kind,
            "before": change.before,
            "after": change.after,
            "expires_at": change.expires_at.astimezone(settings.timezone).isoformat(
                timespec="seconds"
            ),
        }

    def tool(
        run, title, description, inputs, output, stores=False, store_down=STORE_DOWN
    ) -> Tool:
        """A tool whose every call is audited. stores: a result means a change was stored."""
        name = run.__name__

        async def record(arguments: dict, agent: str, result: dict) -> bool:
            change_id = _parse_id(result.get("change_id") or arguments.get("change_id"))
            try:
                await store.audit("agent", agent, name, change_id, arguments, result)
            except (StoreUnavailable, StoreOutcomeUnknown) as error:
                log.error("The audit row of %s was not written: %s", name, error)
                return False
            return True

        async def handler(arguments: dict, agent: str) -> dict:
            with acting_as("agent", agent):
                try:
                    try:
                        result = await run(arguments, agent)
                    except ErpUnavailable:
                        raise ToolError(ERP_DOWN) from None
                    except ErpRefused as refusal:
                        # The ERP's own words are in the audit row of the ERP call.
                        raise ToolError(
                            f"The ERP refused the request (error ZM {refusal.code}). "
                            "Nothing was changed."
                        ) from None
                    except StoreUnavailable as error:
                        log.error("%s could not use the store: %s", name, error)
                        raise ToolError(store_down) from None
                    except StoreOutcomeUnknown as error:
                        # Only storing a proposal writes anything a tool depends on.
                        log.error("%s was not confirmed by the store: %s", name, error)
                        raise ToolError(_NOT_CONFIRMED) from None
                except ToolError as error:
                    await record(arguments, agent, {"error": str(error)})
                    raise
                except Exception as exception:
                    # Type only: the message may hold a secret.
                    await record(arguments, agent, {"error": type(exception).__name__})
                    raise
                # A stored proposal is reported even so: its row in changes records it,
                # and saying that nothing was stored would be wrong.
                if not await record(arguments, agent, result) and not stores:
                    raise ToolError(store_down)
                return result

        return Tool(name, title, description, _object(**inputs), output, handler)

    order_number = {
        "type": "string",
        "pattern": r"^[0-9]{10}$",
        "maxLength": 10,
        "description": "Purchase order number, ten digits",
    }
    line = {
        "type": "integer",
        "minimum": 1,
        "maximum": 99999,
        "description": "Line number in the order, for example 10",
    }
    reason = {
        "type": "string",
        "description": f"Why, for the person who decides. {limits.reason_min_length} to "
        f"{limits.reason_max_length} characters.",
    }
    status = {"type": "string", "enum": ["open", "partly_received", "closed"]}
    propose_note = (
        "Proposing does not change the ERP: a person decides on the approval page whether "
        "it is saved. Follow it with get_change_status."
    )
    proposal = _SUMMARY_PROPERTIES | {"next_step": _STRING}

    return [
        tool(
            find_purchase_orders,
            "Find purchase orders",
            "Search purchase orders. Returns summaries and whether more orders match.",
            {
                "supplier?": {
                    "type": "string",
                    "maxLength": 100,
                    "description": "Supplier number or name",
                },
                "status?": status,
                "delivery_date_from?": _date_input("Earliest delivery date"),
                "delivery_date_to?": _date_input("Latest delivery date"),
                "limit?": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
            },
            _object(
                orders=_array(
                    _object(
                        order_number=_STRING,
                        supplier_number=_STRING,
                        supplier_name=_STRING,
                        status=status,
                        next_delivery_date=_DATE,
                    )
                ),
                more_exist={"type": "boolean"},
            ),
        ),
        tool(
            get_purchase_order,
            "Get a purchase order",
            "Read one purchase order: supplier, status, lines and received quantities.",
            {"order_number": order_number},
            _object(
                order_number=_STRING,
                supplier_number=_STRING,
                supplier_name=_STRING,
                status=status,
                lines=_array(
                    _object(
                        line={"type": "integer"},
                        description=_STRING,
                        quantity=_QUANTITY,
                        received_quantity=_QUANTITY,
                        unit=_STRING,
                        delivery_date=_DATE,
                    )
                ),
            ),
        ),
        tool(
            propose_delivery_date_change,
            "Propose a new delivery date",
            f"Propose a new delivery date for an order line. {propose_note} The date must be "
            f"today or later, at most {limits.max_days_ahead} days ahead.",
            {
                "order_number": order_number,
                "line": line,
                "new_date": _date_input("New delivery date"),
                "reason": reason,
            },
            _object(**proposal),
            stores=True,
        ),
        tool(
            propose_quantity_change,
            "Propose a new quantity",
            f"Propose a new quantity for an order line. {propose_note} The quantity must be "
            f"within {limits.max_quantity_change_percent}% of the current one and not below "
            "what has been received.",
            {
                "order_number": order_number,
                "line": line,
                "new_quantity": {"type": "number", "description": "At most 3 decimals"},
                "reason": reason,
            },
            _object(**proposal),
            stores=True,
        ),
        tool(
            get_change_status,
            "Get the status of a change",
            "Where a change you proposed stands, what happened and what you may do next.",
            {"change_id": {"type": "string", "description": "From a propose tool"}},
            _object(
                **_SUMMARY_PROPERTIES,
                what_happened=_STRING,
                detail={"type": ["string", "null"]},
            ),
            store_down=_NO_STATUS,
        ),
    ]


_STRING = {"type": "string"}
_DATE = {"type": "string", "format": "date"}
_QUANTITY = {"type": "string", "pattern": r"^\d+(\.\d{1,3})?$"}
_SUMMARY_PROPERTIES = {
    "change_id": {"type": "string", "format": "uuid"},
    "state": {"type": "string", "enum": list(_WHAT_HAPPENED)},
    "order_number": _STRING,
    "line": {"type": "integer"},
    "field": {"type": "string", "enum": ["delivery_date", "quantity"]},
    "before": _STRING,
    "after": _STRING,
    "expires_at": {"type": "string", "format": "date-time"},
}


def _object(**properties) -> dict:
    """An object with exactly these properties. A name ending in ? may be left out."""
    return {
        "type": "object",
        "properties": {name.rstrip("?"): value for name, value in properties.items()},
        "required": [name for name in properties if not name.endswith("?")],
        "additionalProperties": False,
    }


def _array(items: dict) -> dict:
    return {"type": "array", "items": items}


def _date_input(description: str) -> dict:
    return {"type": "string", "format": "date", "description": f"{description}, YYYY-MM-DD"}


def _parse_date(name: str, value: str) -> date:
    # fromisoformat alone would also take 20270131 and week dates.
    if re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ToolError(f"{name} must be a date written as YYYY-MM-DD, for example 2027-01-31.")


def _parse_id(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _check_text(name: str, value: str) -> None:
    if _UNUSABLE.search(value):
        raise ToolError(f"{name} holds characters that can't be used, such as control characters.")
