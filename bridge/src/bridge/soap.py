"""XML of the ERP's SOAP API: requests, replies and value formats.

The contract is erp/src/main/resources/po.xsd.
"""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from lxml import etree

from bridge.models import HistoryEntry, Order, OrderLine, OrderSummary

NAMESPACE = "urn:demo-erp:po:v1"
SOAP_NAMESPACE = "http://schemas.xmlsoap.org/soap/envelope/"

STATUS_CODES = {"open": "O", "partly_received": "P", "closed": "C"}
_STATUSES = {code: status for status, code in STATUS_CODES.items()}
_THOUSANDTH = Decimal("0.001")


class BadReply(ValueError):
    """The reply is not the answer the contract promises."""


@dataclass(frozen=True)
class Reply:
    element: etree._Element  # the <Name>Response element
    type: str  # S or E
    id: str
    number: str
    message: str

    def as_dict(self) -> dict:
        return _as_value(self.element)


def build_request(operation: str, fields: dict[str, str]) -> bytes:
    """A request with the given fields, in the order given."""
    envelope = etree.Element(
        f"{{{SOAP_NAMESPACE}}}Envelope", nsmap={"soapenv": SOAP_NAMESPACE, "po": NAMESPACE}
    )
    body = etree.SubElement(envelope, f"{{{SOAP_NAMESPACE}}}Body")
    request = etree.SubElement(body, _name(operation))
    for name, value in fields.items():
        etree.SubElement(request, _name(name)).text = value
    return etree.tostring(envelope, xml_declaration=True, encoding="UTF-8")


def parse_reply(operation: str, content: bytes) -> Reply:
    """Read the answer to an operation. Raises BadReply for anything else."""
    element = _body_element(content)
    if element.tag == f"{{{SOAP_NAMESPACE}}}Fault":
        raise BadReply(f"SOAP fault: {element.findtext('faultstring', '')}")
    if element.tag != _name(f"{operation}Response"):
        raise BadReply("The reply answers something else")
    result = _child(element, "RETURN")
    reply = Reply(element, *(_text(result, name) for name in ("TYPE", "ID", "NUMBER", "MESSAGE")))
    if reply.type not in ("S", "E"):
        raise BadReply("RETURN/TYPE is neither S nor E")
    if reply.type == "E":
        # Only the ERP's own error is taken as proof that nothing was written.
        if reply.id != "ZM" or not re.fullmatch("[0-9]{3}", reply.number):
            raise BadReply("RETURN is not an ERP error number")
        if len(element) != 1:
            raise BadReply("An error reply holds more than RETURN")
    return reply


def _body_element(content: bytes) -> etree._Element:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    try:
        root = etree.fromstring(content, parser)
    except etree.XMLSyntaxError:
        raise BadReply("The reply is not XML") from None
    document = root.getroottree().docinfo
    if document.doctype or document.internalDTD is not None:
        raise BadReply("The reply has a DOCTYPE")
    body = root.find(f"{{{SOAP_NAMESPACE}}}Body")
    if root.tag != f"{{{SOAP_NAMESPACE}}}Envelope" or body is None or len(body) != 1:
        raise BadReply("The reply is not a SOAP message")
    return body[0]


def _name(name: str) -> str:
    return f"{{{NAMESPACE}}}{name}"


def _child(element: etree._Element, name: str) -> etree._Element:
    children = element.findall(_name(name))
    if len(children) != 1:
        raise BadReply(f"Expected one {name}")
    return children[0]


def _text(element: etree._Element, name: str) -> str:
    return _child(element, name).text or ""


def _as_value(element: etree._Element) -> dict | str:
    """Field names to text, for the audit log. ITEM is always a list."""
    children = list(element.iterchildren(etree.Element))
    if not children:
        return element.text or ""
    fields: dict = {}
    for child in children:
        name = etree.QName(child).localname
        if name == "ITEM":
            fields.setdefault(name, []).append(_as_value(child))
        else:
            fields[name] = _as_value(child)
    return fields


# --- replies as models ---


def read_logon(element: etree._Element) -> str:
    session_id = _text(element, "SESSION_ID")
    if not session_id:
        raise BadReply("SESSION_ID is empty")
    return session_id


def read_order_list(element: etree._Element) -> tuple[list[OrderSummary], bool]:
    """The orders found, and whether there are more."""
    orders = [
        OrderSummary(
            number=_text(item, "EBELN"),
            supplier_number=_text(item, "LIFNR"),
            supplier_name=_text(item, "NAME1"),
            status=parse_status(_text(item, "STATUS")),
            next_delivery_date=parse_date(_text(item, "EINDT")),
        )
        for item in element.findall(_name("ITEM"))
    ]
    more = _text(element, "MORE")
    if more not in ("", "X"):
        raise BadReply("MORE is neither X nor empty")
    return orders, more == "X"


def read_order(element: etree._Element) -> Order:
    header = _child(element, "HEADER")
    return Order(
        number=_text(header, "EBELN"),
        supplier_number=_text(header, "LIFNR"),
        supplier_name=_text(header, "NAME1"),
        status=parse_status(_text(header, "STATUS")),
        change_counter=int(_text(header, "CHGCNT")),
        lines=[
            OrderLine(
                line=parse_line(_text(item, "EBELP")),
                description=_text(item, "TXZ01"),
                quantity=parse_quantity(_text(item, "MENGE")),
                received=parse_quantity(_text(item, "WEMNG")),
                unit=_text(item, "MEINS"),
                delivery_date=parse_date(_text(item, "EINDT")),
            )
            for item in element.findall(_name("ITEM"))
        ],
    )


def read_change_counter(element: etree._Element) -> int:
    return int(_text(element, "CHGCNT"))


def read_history(element: etree._Element) -> list[HistoryEntry]:
    return [
        HistoryEntry(
            line=parse_line(_text(item, "EBELP")),
            field=_text(item, "FIELD"),
            old=_text(item, "OLDVAL"),
            new=_text(item, "NEWVAL"),
            user=_text(item, "UNAME"),
            reference=_text(item, "XREF"),
            changed_at=parse_timestamp(_text(item, "CHANGED_AT")),
        )
        for item in element.findall(_name("ITEM"))
    ]


# --- value formats ---


def format_date(value: date) -> str:
    return f"{value.year:04}{value.month:02}{value.day:02}"


def parse_date(text: str) -> date:
    return date.fromisoformat(_digits(text, 8))


def parse_timestamp(text: str) -> datetime:
    return datetime.strptime(_digits(text, 14), "%Y%m%d%H%M%S").replace(tzinfo=UTC)


def _digits(text: str, length: int) -> str:
    if not isinstance(text, str) or not re.fullmatch(rf"[0-9]{{{length}}}", text):
        raise BadReply(f"Expected {length} digits")
    return text


def format_line(line: int) -> str:
    return f"{line:05}"


def parse_line(text: str) -> int:
    return int(text)


def format_quantity(quantity: Decimal) -> str:
    """Three decimals. A quantity that would need rounding is refused."""
    if not quantity.is_finite() or quantity != quantity.quantize(_THOUSANDTH):
        raise ValueError("A quantity has at most three decimals")
    return f"{quantity.quantize(_THOUSANDTH):f}"


def parse_quantity(text: str) -> Decimal:
    try:
        quantity = Decimal(text)
    except (InvalidOperation, TypeError):
        raise BadReply("Not a quantity") from None
    if not quantity.is_finite():
        raise BadReply("Not a quantity")
    return quantity


def parse_status(code: str) -> str:
    if code not in _STATUSES:
        raise BadReply("Unknown order status")
    return _STATUSES[code]
