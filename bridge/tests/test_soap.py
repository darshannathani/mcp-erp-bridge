from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from lxml import etree

from bridge import soap

NS = "urn:demo-erp:po:v1"
SOAP = "http://schemas.xmlsoap.org/soap/envelope/"


def envelope(body: str, prolog: str = "") -> bytes:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>{prolog}'
        f'<SOAP-ENV:Envelope xmlns:SOAP-ENV="{SOAP}"><SOAP-ENV:Header/>'
        f"<SOAP-ENV:Body>{body}</SOAP-ENV:Body></SOAP-ENV:Envelope>"
    ).encode()


def reply(operation: str, content: str = "", type_="S", number="000", message="") -> bytes:
    return envelope(
        f'<ns2:{operation}Response xmlns:ns2="{NS}"><ns2:RETURN><ns2:TYPE>{type_}</ns2:TYPE>'
        f"<ns2:ID>ZM</ns2:ID><ns2:NUMBER>{number}</ns2:NUMBER><ns2:MESSAGE>{message}</ns2:MESSAGE>"
        f"</ns2:RETURN>{content}</ns2:{operation}Response>"
    )


def test_dates_convert_both_ways():
    assert soap.format_date(date(2027, 1, 8)) == "20270108"
    assert soap.parse_date("20270108") == date(2027, 1, 8)


def test_line_numbers_convert_both_ways():
    assert soap.format_line(10) == "00010"
    assert soap.parse_line("00010") == 10


def test_quantities_convert_both_ways():
    assert soap.parse_quantity("100.000") == Decimal("100.000")
    assert str(soap.parse_quantity("100.000")) == "100.000"
    assert soap.format_quantity(Decimal("100.000")) == "100.000"
    assert soap.format_quantity(Decimal("1E+2")) == "100.000"


def test_timestamps_are_utc():
    assert soap.parse_timestamp("20261224153005") == datetime(2026, 12, 24, 15, 30, 5, tzinfo=UTC)


@pytest.mark.parametrize("text", ["", "2027-01-08", "202718", "20271301", None])
def test_bad_dates_are_refused(text):
    with pytest.raises(ValueError):
        soap.parse_date(text)


@pytest.mark.parametrize("text", ["", "NaN", "Infinity", "ten", None])
def test_bad_quantities_are_refused(text):
    with pytest.raises(ValueError):
        soap.parse_quantity(text)


@pytest.mark.parametrize("quantity", [Decimal("1.0005"), Decimal("NaN")])
def test_a_quantity_is_never_rounded_on_the_way_out(quantity):
    with pytest.raises(ValueError):
        soap.format_quantity(quantity)


def test_request_shape():
    content = soap.build_request("Z_PO_LOCK", {"SESSION_ID": "abc", "EBELN": "4500004711"})

    operation = etree.fromstring(content).find(f"{{{SOAP}}}Body")[0]
    assert operation.tag == f"{{{NS}}}Z_PO_LOCK"
    assert [(child.tag, child.text) for child in operation] == [
        (f"{{{NS}}}SESSION_ID", "abc"),
        (f"{{{NS}}}EBELN", "4500004711"),
    ]


def test_text_with_markup_and_umlauts_survives_a_round_trip():
    name = "Müller & Söhne <Nord>"
    sent = etree.fromstring(soap.build_request("Z_PO_LIST", {"NAME1": name}))
    assert sent.findtext(f".//{{{NS}}}NAME1") == name

    item = etree.Element(f"{{{NS}}}ITEM", nsmap={"ns2": NS})
    for field, value in [
        ("EBELN", "4500004700"),
        ("LIFNR", "100001"),
        ("NAME1", name),
        ("STATUS", "O"),
        ("EINDT", "20270108"),
    ]:
        etree.SubElement(item, f"{{{NS}}}{field}").text = value
    content = etree.tostring(item).decode() + f'<ns2:MORE xmlns:ns2="{NS}"/>'

    received = soap.parse_reply("Z_PO_LIST", reply("Z_PO_LIST", content))

    orders, more = soap.read_order_list(received.element)
    assert (orders[0].supplier_name, more) == (name, False)


@pytest.mark.parametrize(
    "doctype",
    [
        "<!DOCTYPE x>",
        '<!DOCTYPE x [<!ENTITY e "boom">]>',
        '<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>',
        '<!DOCTYPE x SYSTEM "http://evil.example/x.dtd">',
    ],
)
def test_a_reply_with_a_doctype_is_refused(doctype):
    content = reply("Z_PO_LOCK").replace(b"?>", b"?>" + doctype.encode(), 1)

    with pytest.raises(soap.BadReply, match="DOCTYPE"):
        soap.parse_reply("Z_PO_LOCK", content)


def test_an_external_entity_is_never_expanded(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret")
    content = envelope(
        f'<ns2:Z_LOGONResponse xmlns:ns2="{NS}">&e;</ns2:Z_LOGONResponse>',
        f'<!DOCTYPE x [<!ENTITY e SYSTEM "{secret.as_uri()}">]>',
    )

    with pytest.raises(soap.BadReply) as error:
        soap.parse_reply("Z_LOGON", content)

    assert "top-secret" not in str(error.value)


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"<html>Bad gateway</html",
        b"<html>Bad gateway</html>",
        envelope(""),
        reply("Z_PO_LOCK")[:-20],
        reply("Z_PO_UNLOCK"),  # an answer to something else
        reply("Z_PO_LOCK", type_="W"),
        reply("Z_PO_LOCK", "<extra/>", type_="E", number="020"),  # an error carries RETURN only
        reply("Z_PO_LOCK", type_="E", number="").replace(b">ZM<", b"><"),
        reply("Z_PO_LOCK", type_="E", number="020").replace(b">ZM<", b">XX<"),
        reply("Z_PO_LOCK", type_="E", number="20"),
        reply("Z_PO_LOCK", type_="E", number="0200"),
        reply("Z_PO_LOCK", type_="E", number="abc"),
        envelope(f'<ns2:Z_PO_LOCKResponse xmlns:ns2="{NS}"/>'),
        envelope(
            f'<ns2:Z_PO_LOCKResponse xmlns:ns2="{NS}"><ns2:RETURN><ns2:TYPE>E</ns2:TYPE>'
            "</ns2:RETURN></ns2:Z_PO_LOCKResponse>"
        ),
    ],
)
def test_an_unexpected_reply_is_refused(content):
    with pytest.raises(soap.BadReply):
        soap.parse_reply("Z_PO_LOCK", content)


def test_a_soap_fault_is_a_bad_reply_that_keeps_its_text():
    content = envelope(
        "<SOAP-ENV:Fault><faultcode>SOAP-ENV:Server</faultcode>"
        "<faultstring>database is down</faultstring></SOAP-ENV:Fault>"
    )

    with pytest.raises(soap.BadReply, match="database is down"):
        soap.parse_reply("Z_PO_LOCK", content)


def test_reply_as_a_dict():
    item = "<ns2:ITEM xmlns:ns2='urn:demo-erp:po:v1'><ns2:EBELP>00010</ns2:EBELP></ns2:ITEM>"

    received = soap.parse_reply("Z_PO_READ", reply("Z_PO_READ", item + item))

    assert received.as_dict() == {
        "RETURN": {"TYPE": "S", "ID": "ZM", "NUMBER": "000", "MESSAGE": ""},
        "ITEM": [{"EBELP": "00010"}, {"EBELP": "00010"}],
    }
