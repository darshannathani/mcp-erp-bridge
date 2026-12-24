"""Purchase orders as the bridge sees them."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

# An order's status is "open", "partly_received" or "closed".


@dataclass(frozen=True)
class OrderSummary:
    number: str
    supplier_number: str
    supplier_name: str
    status: str
    next_delivery_date: date


@dataclass(frozen=True)
class OrderLine:
    line: int
    description: str
    quantity: Decimal
    received: Decimal
    unit: str
    delivery_date: date


@dataclass(frozen=True)
class Order:
    number: str
    supplier_number: str
    supplier_name: str
    status: str
    change_counter: int
    lines: list[OrderLine]


@dataclass(frozen=True)
class HistoryEntry:
    line: int
    field: str  # the ERP's field name, EINDT or MENGE
    old: str  # old and new are in the ERP's own formats
    new: str
    user: str
    reference: str
    changed_at: datetime
