"""Whether a proposed change is allowed. Checked when proposed and again before saving.

The messages go back to the agent, so they say what would be allowed.
"""

from datetime import date, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from bridge.config import Limits
from bridge.models import Order, OrderLine

# The ERP stores quantities with 3 decimals.
_DECIMALS = 3
_STEP = Decimal(1).scaleb(-_DECIMALS)


class RuleBroken(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def check_delivery_date(
    order: Order, line: int, new: date, today: date, limits: Limits
) -> None:
    current = _changeable_line(order, line).delivery_date
    latest = today + timedelta(days=limits.max_days_ahead)
    allowed = (
        f"between {today.isoformat()} and {latest.isoformat()} "
        f"(today or at most {limits.max_days_ahead} days ahead)"
    )
    if not today <= new <= latest:
        raise RuleBroken(f"Delivery date must be {allowed}.")
    if new == current:
        raise RuleBroken(
            f"Delivery date must differ from the current {current.isoformat()}. "
            f"It must be {allowed}."
        )


def check_quantity(order: Order, line: int, new: Decimal, limits: Limits) -> None:
    item = _changeable_line(order, line)
    current = item.quantity
    percent = limits.max_quantity_change_percent
    lowest = current * (100 - percent) / 100
    highest = current * (100 + percent) / 100
    reason = f"within {percent}% of the current {_plain(current)}"
    if item.received > lowest:
        lowest = item.received
        reason += f", and not below the {_plain(item.received)} already received"
    # Rounded inwards, so that both stated bounds are themselves allowed. Never zero.
    lowest = max(lowest.quantize(_STEP, rounding=ROUND_CEILING), _STEP)
    highest = highest.quantize(_STEP, rounding=ROUND_FLOOR)
    allowed = f"between {_plain(lowest)} and {_plain(highest)} ({reason})"

    # The new quantity is never printed or computed with: its exponent may be enormous.
    if not new.is_finite():
        raise RuleBroken(f"Quantity must be a number. It must be {allowed}.")
    if _has_too_many_decimals(new):
        raise RuleBroken(
            f"Quantity can have at most {_DECIMALS} decimals. It must be {allowed}."
        )
    if not lowest <= new <= highest:
        raise RuleBroken(f"Quantity must be {allowed}.")
    if new == current:
        raise RuleBroken(
            f"Quantity must differ from the current {_plain(current)}. It must be {allowed}."
        )


def check_reason(reason: str, limits: Limits) -> str:
    """The reason without surrounding spaces."""
    trimmed = reason.strip()
    if not limits.reason_min_length <= len(trimmed) <= limits.reason_max_length:
        raise RuleBroken(
            f"Reason must be between {limits.reason_min_length} and "
            f"{limits.reason_max_length} characters, not counting spaces at the start "
            f"and end. It has {len(trimmed)}."
        )
    return trimmed


def _changeable_line(order: Order, number: int) -> OrderLine:
    if order.status == "closed":
        raise RuleBroken(f"Order {order.number} is closed and can't be changed.")
    for line in order.lines:
        if line.line == number:
            if line.received >= line.quantity:
                raise RuleBroken(
                    f"Line {number} of order {order.number} is fully received "
                    "and can't be changed."
                )
            return line
    numbers = ", ".join(str(line.line) for line in order.lines)
    raise RuleBroken(f"Order {order.number} has no line {number}. Its lines are: {numbers}.")


def _has_too_many_decimals(value: Decimal) -> bool:
    """Whether a digit other than zero comes after the last allowed decimal."""
    _, digits, exponent = value.as_tuple()
    excess = -_DECIMALS - exponent
    return excess > 0 and any(digits[-excess:])


def _plain(value: Decimal) -> str:
    """100, not 100.000 or 1E+2."""
    return f"{value.normalize():f}"
