import dataclasses
from datetime import date, timedelta
from decimal import Decimal

import pytest

from bridge.config import load_limits
from bridge.models import Order, OrderLine
from bridge.rules import RuleBroken, check_delivery_date, check_quantity, check_reason

LIMITS = load_limits({})
TODAY = date(2026, 12, 24)
CURRENT = date(2027, 1, 8)


def order(status="open", quantity="100.000", received="40.000") -> Order:
    line = OrderLine(10, "M8 steel bolts", Decimal(quantity), Decimal(received), "PC", CURRENT)
    return Order("4500004711", "100006", "Nordwind Metall", status, 3, [line])


def refusal(check, *arguments) -> str:
    with pytest.raises(RuleBroken) as caught:
        check(*arguments)
    assert caught.value.message == str(caught.value)
    return caught.value.message


def date_refusal(new, on=None, line=10) -> str:
    return refusal(check_delivery_date, on or order(), line, new, TODAY, LIMITS)


def quantity_refusal(new, on=None, line=10) -> str:
    return refusal(check_quantity, on or order(), line, Decimal(new), LIMITS)


@pytest.mark.parametrize("days", [0, 365])
def test_date_in_range_is_accepted(days):
    check_delivery_date(order(), 10, TODAY + timedelta(days), TODAY, LIMITS)


@pytest.mark.parametrize("days", [-1, 366])
def test_date_out_of_range_is_refused(days):
    assert date_refusal(TODAY + timedelta(days)) == (
        "Delivery date must be between 2026-12-24 and 2027-12-24 "
        "(today or at most 365 days ahead)."
    )


def test_same_date_is_refused():
    assert date_refusal(CURRENT) == (
        "Delivery date must differ from the current 2027-01-08. It must be between "
        "2026-12-24 and 2027-12-24 (today or at most 365 days ahead)."
    )


@pytest.mark.parametrize("new", ["150", "50", "99.999", "100.001", "120.3400", "120.340000000"])
def test_quantity_in_range_is_accepted(new):
    check_quantity(order(), 10, Decimal(new), LIMITS)


@pytest.mark.parametrize("new", ["150.001", "49.999", "0", "-1", "1E+400", "-1E+400"])
def test_quantity_out_of_range_is_refused(new):
    assert quantity_refusal(new) == (
        "Quantity must be between 50 and 150 (within 50% of the current 100)."
    )


def test_same_quantity_is_refused():
    assert quantity_refusal("100") == (
        "Quantity must differ from the current 100. It must be between 50 and 150 "
        "(within 50% of the current 100)."
    )


def test_received_quantity_raises_the_lower_bound():
    on = order(received="60.000")
    check_quantity(on, 10, Decimal("60"), LIMITS)
    assert quantity_refusal("59", on) == (
        "Quantity must be between 60 and 150 "
        "(within 50% of the current 100, and not below the 60 already received)."
    )


@pytest.mark.parametrize("new", ["12.3456", "120.0001", "1E-400", "1E-999999999"])
def test_more_than_three_decimals_is_refused(new):
    assert quantity_refusal(new) == (
        "Quantity can have at most 3 decimals. It must be between 50 and 150 "
        "(within 50% of the current 100)."
    )


@pytest.mark.parametrize("new", ["NaN", "sNaN", "Infinity", "-Infinity"])
def test_quantity_that_is_not_a_number_is_refused(new):
    assert quantity_refusal(new) == (
        "Quantity must be a number. It must be between 50 and 150 "
        "(within 50% of the current 100)."
    )


def test_enormous_exponent_is_refused():
    assert "between 50 and 150" in quantity_refusal("1E+999999999")


def test_stated_bounds_can_themselves_be_used():
    on = order(quantity="100.001", received="0")
    assert "between 50.001 and 150.001 " in quantity_refusal("200", on)
    check_quantity(on, 10, Decimal("50.001"), LIMITS)
    check_quantity(on, 10, Decimal("150.001"), LIMITS)


def test_lower_bound_stays_above_zero():
    limits = dataclasses.replace(LIMITS, max_quantity_change_percent=100)
    on = order(received="0")
    message = refusal(check_quantity, on, 10, Decimal(0), limits)
    assert message.startswith("Quantity must be between 0.001 and 200 ")


def test_limits_come_from_the_settings():
    limits = dataclasses.replace(
        LIMITS,
        max_days_ahead=10,
        max_quantity_change_percent=10,
        reason_min_length=3,
        reason_max_length=5,
    )
    far = TODAY + timedelta(11)
    assert "2027-01-03" in refusal(check_delivery_date, order(), 10, far, TODAY, limits)
    assert "between 90 and 110" in refusal(check_quantity, order(), 10, Decimal(111), limits)
    assert check_reason("abc", limits) == "abc"
    assert "between 3 and 5" in refusal(check_reason, "abcdef", limits)


@pytest.mark.parametrize("status", ["open", "partly_received"])
def test_open_order_is_accepted(status):
    check_quantity(order(status), 10, Decimal(120), LIMITS)


@pytest.mark.parametrize(
    "on, line, expected",
    [
        (order("closed"), 10, "Order 4500004711 is closed and can't be changed."),
        (order(), 20, "Order 4500004711 has no line 20. Its lines are: 10."),
        (
            order(received="100.000"),
            10,
            "Line 10 of order 4500004711 is fully received and can't be changed.",
        ),
        (
            order(received="101"),
            10,
            "Line 10 of order 4500004711 is fully received and can't be changed.",
        ),
    ],
)
def test_line_that_cannot_be_changed_is_refused(on, line, expected):
    assert date_refusal(TODAY, on, line) == expected
    assert quantity_refusal("120", on, line) == expected


@pytest.mark.parametrize("length", [10, 200])
def test_reason_is_returned_trimmed(length):
    assert check_reason(f"  {'x' * length}\n", LIMITS) == "x" * length


@pytest.mark.parametrize("length", [0, 9, 201])
def test_reason_of_wrong_length_is_refused(length):
    assert refusal(check_reason, f"  {'x' * length}  ", LIMITS) == (
        "Reason must be between 10 and 200 characters, not counting spaces at the "
        f"start and end. It has {length}."
    )
