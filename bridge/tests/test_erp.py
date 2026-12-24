import asyncio
import dataclasses
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest
from lxml import etree

from bridge.config import Settings, load_limits
from bridge.erp import ErpClient, ErpLocked, ErpRefused, ErpUnavailable, OutcomeUnknown
from bridge.models import HistoryEntry, Order, OrderLine, OrderSummary
from test_soap import NS, SOAP, envelope, reply

PASSWORD = "erp-secret"
SESSION_ID = "0b0c7a2e-session"

SETTINGS = Settings(
    agent_tokens={},
    allowed_origins=frozenset(),
    erp_read_url="http://erp.test/read",
    erp_change_url="http://erp.test/change",
    erp_user="BRIDGE",
    erp_password=PASSWORD,
    database_url="postgresql://bridge_app@store.test/bridge",
    timezone=ZoneInfo("UTC"),
    limits=load_limits({}),
)


def fields(**values) -> str:
    return "".join(f"<ns2:{k} xmlns:ns2='{NS}'>{v}</ns2:{k}>" for k, v in values.items())


def block(name, **values) -> str:
    return f"<ns2:{name} xmlns:ns2='{NS}'>{fields(**values)}</ns2:{name}>"


ORDER = block(
    "HEADER", EBELN="4500004711", LIFNR="100006", NAME1="Nordwind Metall", STATUS="P", CHGCNT="3"
) + block(
    "ITEM",
    EBELP="00010",
    TXZ01="M8 steel bolts",
    MENGE="100.000",
    WEMNG="40.000",
    MEINS="PC",
    EINDT="20270108",
)

HISTORY = block(
    "ITEM",
    EBELP="00010",
    FIELD="EINDT",
    OLDVAL="20270108",
    NEWVAL="20270115",
    UNAME="BRIDGE",
    XREF="change-1",
    CHANGED_AT="20261224153005",
)

CONTENT = {
    "Z_LOGON": fields(SESSION_ID=SESSION_ID),
    "Z_PO_READ": ORDER,
    "Z_PO_HISTORY": HISTORY,
    "Z_PO_CHANGE": fields(CHGCNT="4"),
    "Z_PO_LIST": block(
        "ITEM", EBELN="4500004711", LIFNR="100006", NAME1="Nordwind Metall", STATUS="O", EINDT="20270108"
    )
    + fields(MORE="X"),
}


def ok(operation):
    return httpx.Response(200, content=reply(operation, CONTENT.get(operation, "")))


def refused(operation, number, message="Refused"):
    return httpx.Response(200, content=reply(operation, type_="E", number=number, message=message))


FAULT = envelope(
    "<SOAP-ENV:Fault><faultcode>SOAP-ENV:Server</faultcode>"
    f"<faultstring>bad value {PASSWORD} {SESSION_ID}</faultstring></SOAP-ENV:Fault>"
)


class FakeErp:
    """Answers every operation well, unless told otherwise. Records what arrived."""

    def __init__(self):
        self.answers = {}  # operation -> response, exception, or async function
        self.calls = []  # (operation, url, fields)

    async def __call__(self, request):
        operation = etree.fromstring(request.content).find(f"{{{SOAP}}}Body")[0]
        name = etree.QName(operation).localname
        sent = {etree.QName(child).localname: child.text for child in operation}
        self.calls.append((name, str(request.url), sent))
        answer = self.answers.get(name)
        if answer is None:
            return ok(name)
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            return await answer(request)
        return answer

    def names(self):
        return [name for name, _, _ in self.calls]

    def sent(self, operation):
        return next(sent for name, _, sent in self.calls if name == operation)


@pytest.fixture
def erp():
    return FakeErp()


def client_for(erp, on_call=None, settings=SETTINGS):
    return ErpClient(settings, on_call=on_call, transport=httpx.MockTransport(erp))


def in_session(erp, body, **kwargs):
    async def run():
        async with client_for(erp, **kwargs).session() as session:
            return await body(session)

    return asyncio.run(run())


def change(session):
    return session.change("4500004711", 10, "change-1", delivery_date=date(2027, 1, 15))


# --- results ---


def test_find_orders(erp):
    orders, more = asyncio.run(client_for(erp).find_orders(None, "open", date(2027, 1, 1), date(2027, 2, 1), 20))

    assert orders == [OrderSummary("4500004711", "100006", "Nordwind Metall", "open", date(2027, 1, 8))]
    assert more is True
    assert erp.sent("Z_PO_LIST") == {
        "SESSION_ID": SESSION_ID,
        "STATUS": "O",
        "EINDT_FROM": "20270101",
        "EINDT_TO": "20270201",
        "MAXROWS": "20",
    }
    assert erp.names() == ["Z_LOGON", "Z_PO_LIST", "Z_LOGOFF"]
    assert erp.sent("Z_LOGON") == {"USER": "BRIDGE", "PASSWORD": PASSWORD}


@pytest.mark.parametrize(
    "supplier, expected",
    [
        ("100006", {"LIFNR": "100006"}),
        ("Müller & Söhne <Nord>", {"NAME1": "Müller & Söhne <Nord>"}),
        ("100006a", {"NAME1": "100006a"}),
        ("²", {"NAME1": "²"}),
        (None, {}),
    ],
)
def test_supplier_is_sent_as_number_or_name(erp, supplier, expected):
    asyncio.run(client_for(erp).find_orders(supplier, None, None, None, 5))

    assert erp.sent("Z_PO_LIST") == {"SESSION_ID": SESSION_ID, **expected, "MAXROWS": "5"}


def test_get_order(erp):
    order = asyncio.run(client_for(erp).get_order("4500004711"))

    assert order == Order(
        "4500004711",
        "100006",
        "Nordwind Metall",
        "partly_received",
        3,
        [OrderLine(10, "M8 steel bolts", Decimal("100.000"), Decimal("40.000"), "PC", date(2027, 1, 8))],
    )
    assert erp.names() == ["Z_LOGON", "Z_PO_READ", "Z_LOGOFF"]
    with pytest.raises(dataclasses.FrozenInstanceError):
        order.change_counter = 4


def test_history(erp):
    entries = in_session(erp, lambda s: s.history("4500004711"))

    changed_at = datetime(2026, 12, 24, 15, 30, 5, tzinfo=UTC)
    assert entries == [HistoryEntry(10, "EINDT", "20270108", "20270115", "BRIDGE", "change-1", changed_at)]


def test_change_sends_the_fields_in_schema_order(erp):
    in_session(
        erp,
        lambda s: s.change("4500004711", 10, "change-1", delivery_date=date(2027, 1, 15), quantity=Decimal("120")),
    )

    assert list(erp.sent("Z_PO_CHANGE").items()) == [
        ("SESSION_ID", SESSION_ID),
        ("EBELN", "4500004711"),
        ("EBELP", "00010"),
        ("EINDT", "20270115"),
        ("MENGE", "120.000"),
        ("XREF", "change-1"),
    ]


@pytest.mark.parametrize("kwargs", [{}, {"quantity": Decimal("1.0005")}])
def test_a_change_that_cannot_be_sent_as_asked_is_not_sent(erp, kwargs):
    with pytest.raises(ValueError):
        in_session(erp, lambda s: s.change("4500004711", 10, "change-1", **kwargs))

    assert "Z_PO_CHANGE" not in erp.names()


def test_only_the_change_goes_to_the_change_url(erp):
    async def everything(session):
        await session.lock("4500004711")
        await session.read("4500004711")
        await change(session)
        await session.history("4500004711")
        await session.unlock("4500004711")

    in_session(erp, everything)
    asyncio.run(client_for(erp).find_orders(None, None, None, None, 5))

    assert len(erp.calls) == 10
    for name, url, _ in erp.calls:
        assert url == ("http://erp.test/change" if name == "Z_PO_CHANGE" else "http://erp.test/read"), name


# --- refusals ---


def test_a_locked_order_raises_erp_locked(erp):
    erp.answers["Z_PO_LOCK"] = refused("Z_PO_LOCK", "020", "Order is locked by another session")

    with pytest.raises(ErpLocked) as error:
        in_session(erp, lambda s: s.lock("4500004711"))

    assert (error.value.code, error.value.message) == ("020", "Order is locked by another session")
    assert erp.names() == ["Z_LOGON", "Z_PO_LOCK", "Z_LOGOFF"]  # not retried


@pytest.mark.parametrize("number", ["002", "021", "030", "042"])
def test_a_refused_change_raises_erp_refused(erp, number):
    erp.answers["Z_PO_CHANGE"] = refused("Z_PO_CHANGE", number)

    with pytest.raises(ErpRefused) as error:
        in_session(erp, change)

    assert type(error.value) is ErpRefused
    assert error.value.code == number
    assert erp.names().count("Z_PO_CHANGE") == 1


def test_a_refused_logon(erp):
    erp.answers["Z_LOGON"] = refused("Z_LOGON", "001", "User or password is wrong")

    with pytest.raises(ErpRefused) as error:
        asyncio.run(client_for(erp).get_order("4500004711"))

    assert error.value.code == "001"
    assert PASSWORD not in str(error.value)
    assert erp.names() == ["Z_LOGON"]


# --- failures ---

FAILURES = {
    "read timeout": httpx.ReadTimeout("timed out"),
    "connect timeout": httpx.ConnectTimeout("timed out"),
    "connection refused": httpx.ConnectError("refused"),
    "connection cut": httpx.RemoteProtocolError("Server disconnected"),
    "unforeseen error": RuntimeError("boom"),
    "soap fault": httpx.Response(500, content=FAULT),
    "server error": httpx.Response(503, content=b"unavailable"),
    "redirect": httpx.Response(307, headers={"Location": "http://erp.test/change"}),
    "good reply, bad status": httpx.Response(500, content=reply("Z_PO_CHANGE", fields(CHGCNT="4"))),
    "refusal, bad status": httpx.Response(
        502, content=reply("Z_PO_CHANGE", type_="E", number="042")
    ),
    "empty": httpx.Response(200, content=b""),
    "not xml": httpx.Response(200, content=b"<html>"),
    "cut off": httpx.Response(200, content=reply("Z_PO_CHANGE", fields(CHGCNT="4"))[:-30]),
    "other operation": httpx.Response(200, content=reply("Z_PO_LOCK")),
    "no counter": httpx.Response(200, content=reply("Z_PO_CHANGE")),
    "bad counter": httpx.Response(200, content=reply("Z_PO_CHANGE", fields(CHGCNT="x"))),
    "refusal without id and number": httpx.Response(
        200, content=reply("Z_PO_CHANGE", type_="E", number="").replace(b">ZM<", b"><")
    ),
    "refusal of another kind": httpx.Response(
        200, content=reply("Z_PO_CHANGE", type_="E", number="042").replace(b">ZM<", b">XX<")
    ),
    "refusal with a short number": httpx.Response(200, content=reply("Z_PO_CHANGE", type_="E", number="42")),
}


@pytest.mark.parametrize("failure", FAILURES.values(), ids=FAILURES)
def test_a_failed_change_is_sent_once_and_its_outcome_is_unknown(erp, failure):
    erp.answers["Z_PO_CHANGE"] = failure

    with pytest.raises(OutcomeUnknown) as error:
        in_session(erp, change)

    assert erp.names() == ["Z_LOGON", "Z_PO_CHANGE", "Z_LOGOFF"]
    assert not isinstance(error.value, (ErpRefused, ErpUnavailable))
    assert PASSWORD not in str(error.value)
    assert SESSION_ID not in str(error.value)


def short_timeouts(**limits):
    return dataclasses.replace(SETTINGS, limits=dataclasses.replace(SETTINGS.limits, **limits))


async def hang(request):
    await asyncio.sleep(5)


def test_a_reply_that_takes_longer_than_the_limit_is_unknown(erp):
    erp.answers["Z_PO_CHANGE"] = hang

    with pytest.raises(OutcomeUnknown, match="no reply within"):
        in_session(erp, change, settings=short_timeouts(erp_timeout_seconds=0.05))

    assert erp.names().count("Z_PO_CHANGE") == 1


def test_logoff_may_wait_longer_than_a_read(erp):
    async def slow(request):
        await asyncio.sleep(0.2)
        return ok("Z_LOGOFF")

    erp.answers["Z_LOGOFF"] = slow
    done = []

    async def on_call(operation, request, result, error):
        done.append((operation, error))

    in_session(
        erp,
        lambda s: s.logoff(),
        on_call=on_call,
        settings=short_timeouts(erp_timeout_seconds=0.05, erp_logoff_timeout_seconds=2),
    )

    assert done[-1] == ("Z_LOGOFF", None)


@pytest.mark.parametrize("failure", FAILURES.values(), ids=FAILURES)
def test_a_failed_read_is_tried_three_times(erp, failure):
    erp.answers["Z_PO_READ"] = failure

    with pytest.raises(ErpUnavailable):
        in_session(erp, lambda s: s.read("4500004711"))

    assert erp.names().count("Z_PO_READ") == 3


@pytest.mark.parametrize(
    "operation, call",
    [
        ("Z_LOGON", lambda s: s.read("4500004711")),
        ("Z_PO_LOCK", lambda s: s.lock("4500004711")),
        ("Z_PO_HISTORY", lambda s: s.history("4500004711")),
    ],
)
def test_repeatable_operations_are_tried_three_times(erp, operation, call):
    erp.answers[operation] = httpx.ReadTimeout("timed out")

    with pytest.raises(ErpUnavailable):
        in_session(erp, call)

    assert erp.names().count(operation) == 3


@pytest.mark.parametrize(
    "operation, call",
    [("Z_PO_UNLOCK", lambda s: s.unlock("4500004711")), ("Z_LOGOFF", lambda s: s.logoff())],
)
def test_unlock_and_logoff_are_not_retried(erp, operation, call):
    erp.answers[operation] = httpx.ReadTimeout("timed out")

    async def once(session):
        with pytest.raises(ErpUnavailable):
            await call(session)
        erp.answers.clear()

    in_session(erp, once)

    assert erp.names().count(operation) == (2 if operation == "Z_LOGOFF" else 1)


def test_a_read_that_recovers(erp):
    attempts = []

    async def second_time_lucky(request):
        attempts.append(request)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("timed out")
        return ok("Z_PO_READ")

    erp.answers["Z_PO_READ"] = second_time_lucky

    assert asyncio.run(client_for(erp).get_order("4500004711")).change_counter == 3


def test_over_a_real_socket_a_cut_change_is_sent_once_on_its_own_connection():
    """The mock transport cannot show what httpx itself does with connections."""
    received = []  # (connection, operation)

    async def serve(reader, writer):
        connection = object()
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                length = int(head.lower().split(b"content-length:")[1].split(b"\r\n")[0])
                envelope_ = etree.fromstring(await reader.readexactly(length))
                operation = etree.QName(envelope_.find(f"{{{SOAP}}}Body")[0]).localname
                received.append((connection, operation))
                if operation == "Z_PO_CHANGE":
                    break
                content = reply(operation, CONTENT.get(operation, ""))
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(content), content))
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    async def run():
        async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
            url = "http://127.0.0.1:%d/ws" % server.sockets[0].getsockname()[1]
            client = ErpClient(dataclasses.replace(SETTINGS, erp_read_url=url, erp_change_url=url))
            async with client.session() as session:
                await session.lock("4500004711")
                with pytest.raises(OutcomeUnknown):
                    await change(session)

    asyncio.run(run())

    assert [operation for _, operation in received] == ["Z_LOGON", "Z_PO_LOCK", "Z_PO_CHANGE", "Z_LOGOFF"]
    changed_on = received[2][0]
    assert [operation for connection, operation in received if connection is changed_on] == ["Z_PO_CHANGE"]


# --- leaving a session ---


def test_logoff_twice_is_harmless(erp):
    async def twice(session):
        await session.logoff()
        await session.logoff()

    in_session(erp, twice)

    assert erp.names() == ["Z_LOGON", "Z_LOGOFF"]


def test_a_session_the_erp_already_ended_counts_as_logged_off(erp):
    erp.answers["Z_LOGOFF"] = refused("Z_LOGOFF", "002")

    in_session(erp, lambda s: s.logoff())

    assert erp.names() == ["Z_LOGON", "Z_LOGOFF"]


def test_a_failed_logoff_does_not_hide_the_result(erp, caplog):
    erp.answers["Z_LOGOFF"] = httpx.ReadTimeout("timed out")

    assert in_session(erp, lambda s: s.read("4500004711")).number == "4500004711"
    assert "Z_LOGOFF" in caplog.text
    assert SESSION_ID not in caplog.text


def test_a_failed_logoff_does_not_hide_the_error(erp):
    erp.answers["Z_PO_CHANGE"] = httpx.ReadTimeout("timed out")
    erp.answers["Z_LOGOFF"] = httpx.ConnectError("refused")

    with pytest.raises(OutcomeUnknown):
        in_session(erp, change)


def test_the_session_can_still_log_off_after_an_unknown_outcome(erp):
    erp.answers["Z_PO_CHANGE"] = httpx.ReadTimeout("timed out")

    async def body(session):
        with pytest.raises(OutcomeUnknown):
            await change(session)
        await session.logoff()
        assert erp.names()[-1] == "Z_LOGOFF"

    in_session(erp, body)

    assert erp.names().count("Z_LOGOFF") == 1


# --- audit callback ---


def recorder():
    calls = []

    async def on_call(*args):
        calls.append(args)

    return calls, on_call


def test_on_call_sees_every_call_without_password_or_session_id(erp):
    calls, on_call = recorder()

    in_session(erp, change, on_call=on_call)

    logon, changed, logoff = calls
    success = {"TYPE": "S", "ID": "ZM", "NUMBER": "000", "MESSAGE": ""}
    assert logon == ("Z_LOGON", {"USER": "BRIDGE"}, {"RETURN": success, "SESSION_ID": "[removed]"}, None)
    assert changed == (
        "Z_PO_CHANGE",
        {
            "SESSION_ID": "[removed]",
            "EBELN": "4500004711",
            "EBELP": "00010",
            "EINDT": "20270115",
            "XREF": "change-1",
        },
        {"RETURN": success, "CHGCNT": "4"},
        None,
    )
    assert logoff[:2] == ("Z_LOGOFF", {"SESSION_ID": "[removed]"})


def test_on_call_sees_each_attempt_and_its_error(erp):
    erp.answers["Z_PO_READ"] = httpx.Response(500, content=FAULT)
    calls, on_call = recorder()

    with pytest.raises(ErpUnavailable):
        in_session(erp, lambda s: s.read("4500004711"), on_call=on_call)

    reads = [call for call in calls if call[0] == "Z_PO_READ"]
    assert len(reads) == 3
    for _, _, result, error in reads:
        assert result is None
        assert "bad value [removed] [removed]" in error


def test_on_call_sees_a_refusal(erp):
    erp.answers["Z_PO_CHANGE"] = refused("Z_PO_CHANGE", "042", "Below received")
    calls, on_call = recorder()

    with pytest.raises(ErpRefused):
        in_session(erp, change, on_call=on_call)

    _, _, result, error = calls[1]
    assert result["RETURN"]["NUMBER"] == "042"
    assert error == "E ZM 042: Below received"


async def raises(*args):
    raise RuntimeError(f"cannot store {PASSWORD}")


async def raises_cancelled(*args):
    raise asyncio.CancelledError


async def hangs(*args):
    await asyncio.sleep(1)


@pytest.mark.parametrize(
    "broken, logged", [(raises, "RuntimeError"), (raises_cancelled, "CancelledError"), (hangs, "TimeoutError")]
)
@pytest.mark.parametrize(
    "answer, expected",
    [
        (None, None),
        (httpx.ReadTimeout("x"), OutcomeUnknown),
        (refused("Z_PO_CHANGE", "042"), ErpRefused),
    ],
    ids=["success", "unknown", "refused"],
)
def test_a_failing_callback_changes_nothing(erp, broken, logged, answer, expected, caplog):
    if answer is not None:
        erp.answers["Z_PO_CHANGE"] = answer
    settings = short_timeouts(audit_timeout_seconds=0.05)

    if expected is None:
        in_session(erp, change, on_call=broken, settings=settings)
    else:
        with pytest.raises(expected):
            in_session(erp, change, on_call=broken, settings=settings)

    assert erp.names() == ["Z_LOGON", "Z_PO_CHANGE", "Z_LOGOFF"]
    assert logged in caplog.text
    assert PASSWORD not in caplog.text


# --- cancellation ---


def cancel_a_change(erp, cancel_during):
    """Cancel change() once the named thing is running, and again during the audit record."""
    records = []

    async def run():
        running = {"request": asyncio.Event(), "record": asyncio.Event()}

        async def answer(request):
            running["request"].set()
            if cancel_during == "request":
                await asyncio.sleep(30)
            return ok("Z_PO_CHANGE")

        async def on_call(operation, request, result, error):
            if operation == "Z_PO_CHANGE":
                running["record"].set()
                await asyncio.sleep(0.05)
                records.append((request["XREF"], result, error))

        async def body():
            async with client_for(erp, on_call=on_call).session() as session:
                await change(session)

        erp.answers["Z_PO_CHANGE"] = answer
        task = asyncio.create_task(body())
        await asyncio.wait_for(running[cancel_during].wait(), 2)
        task.cancel()
        await asyncio.wait_for(running["record"].wait(), 2)
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    return records


def test_a_change_cancelled_in_flight_is_recorded_as_unknown(erp):
    records = cancel_a_change(erp, "request")

    assert records == [("change-1", None, "cancelled, outcome unknown")]
    assert erp.names() == ["Z_LOGON", "Z_PO_CHANGE", "Z_LOGOFF"]


def test_a_cancellation_during_the_record_still_cancels_and_keeps_the_record(erp):
    [(_, result, error)] = cancel_a_change(erp, "record")

    assert (result["CHGCNT"], error) == ("4", None)


# --- secrets ---

# The password holds the user name, so removing the name first would leave the rest.
QUOTING_SETTINGS = dataclasses.replace(SETTINGS, erp_password="BRIDGE-pw")
QUOTING = f"user BRIDGE, password BRIDGE-pw, session {SESSION_ID}"
REDACTED = "user [removed], password [removed], session [removed]"


def test_a_refusal_that_quotes_secrets_is_redacted(erp):
    erp.answers["Z_PO_CHANGE"] = refused("Z_PO_CHANGE", "042", QUOTING)
    calls, on_call = recorder()

    with pytest.raises(ErpRefused) as raised:
        in_session(erp, change, on_call=on_call, settings=QUOTING_SETTINGS)

    _, _, result, error = calls[1]
    assert raised.value.message == result["RETURN"]["MESSAGE"] == REDACTED
    assert str(raised.value) == f"042 {REDACTED}"
    assert error == f"E ZM 042: {REDACTED}"


def test_a_result_is_redacted_but_what_the_caller_gets_is_not(erp):
    calls, on_call = recorder()

    entries = in_session(erp, lambda s: s.history("4500004711"), on_call=on_call)

    assert calls[1][2]["ITEM"][0]["UNAME"] == "[removed]"
    assert entries[0].user == "BRIDGE"


def test_a_fault_that_quotes_secrets_is_redacted(erp):
    erp.answers["Z_PO_CHANGE"] = httpx.Response(
        500,
        content=envelope(
            "<SOAP-ENV:Fault><faultcode>SOAP-ENV:Client</faultcode>"
            f"<faultstring>{QUOTING}</faultstring></SOAP-ENV:Fault>"
        ),
    )
    calls, on_call = recorder()

    with pytest.raises(OutcomeUnknown) as raised:
        in_session(erp, change, on_call=on_call, settings=QUOTING_SETTINGS)

    assert str(raised.value) == f"Z_PO_CHANGE: HTTP 500: SOAP fault: {REDACTED}"
    assert calls[1][3] == f"HTTP 500: SOAP fault: {REDACTED}"


def test_a_reply_about_another_order_is_refused(erp):
    with pytest.raises(ErpUnavailable) as error:
        in_session(erp, lambda session: session.read("4500009999"))

    assert "another order" in str(error.value)
    assert "4500004711" not in str(error.value)
