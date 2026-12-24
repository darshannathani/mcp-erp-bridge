"""Fixtures for tests of the whole system, run from the host.

Start the stack first:  docker compose -f compose.yaml -f compose.test.yaml up -d --build --wait

What happened to a change is read with get_change_status through the official SDK. What was
written is read from the ERP's change history, not through the bridge. After every test, every
change in the store and every history row are checked: see check_every_write.
"""

import contextlib
import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from anyio.from_thread import start_blocking_portal
from mcp import Client
from mcp.client.oauth import BearerAuth

ROOT = Path(__file__).resolve().parents[1]


class Secret(str):
    """A str that tracebacks and assertion messages don't show."""

    def __repr__(self) -> str:
        return "<secret>"


@contextlib.contextmanager
def secrets_withheld(what: str):
    """Around a request that carries a secret: a traceback through the HTTP library shows it."""
    try:
        yield
    except Exception as error:
        raise AssertionError(f"{what} failed: {type(error).__name__}") from None


ENV = {
    name: Secret(value)
    for name, value in (
        line.split("=", 1)
        for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    )
}
BRIDGE_URL = f"http://127.0.0.1:{ENV.get('BRIDGE_PORT', '8080')}"
APPROVAL_URL = f"http://127.0.0.1:{ENV.get('APPROVAL_PORT', '8090')}"
# Published by compose.test.yaml only.
ERP_URL = "http://127.0.0.1:8082/ws"
TOXIPROXY_URL = "http://127.0.0.1:8474"
AGENT_TOKEN = Secret(ENV["AGENT_TOKENS"].split(",")[0].split(":", 1)[1])
# The second agent is added by compose.test.yaml.
OTHER_AGENT_TOKEN = Secret("test-only-other-agent-token")

FINAL_STATES = {"saved", "rejected", "expired", "conflict", "failed", "needs_attention"}
UNFINISHED_IN_WORKER = ("approved", "saving", "checking")


def wait_until(condition, timeout: float, what: str, interval: float = 0.5):
    """What the condition returns, as soon as that is true. Fails after timeout seconds."""
    end = time.monotonic() + timeout
    while True:
        if result := condition():
            return result
        if time.monotonic() > end:
            pytest.fail(f"Waited {timeout} s for {what}")
        time.sleep(interval)


def answers(url: str) -> bool:
    try:
        return httpx.get(url, timeout=3).status_code == 200
    except httpx.TransportError:
        return False


# --- Docker Compose and the store ---


def compose(*args: str, test_ports: bool = True) -> str:
    files = ["-f", "compose.yaml"] + (["-f", "compose.test.yaml"] if test_ports else [])
    done = subprocess.run(
        ["docker", "compose", *files, *args],
        cwd=ROOT,
        capture_output=True,
        encoding="utf-8",
        timeout=600,
    )
    assert done.returncode == 0, f"docker compose {' '.join(args)} failed:\n{done.stderr}"
    return done.stdout


def psql(sql: str) -> str:
    """Run SQL as the owner of the store. Its port is not published."""
    return compose(
        "exec", "-T", "store",
        "psql", "-U", "postgres", "-d", "bridge", "-At", "-v", "ON_ERROR_STOP=1", "-c", sql,
    ).strip()  # fmt: skip


def all_changes() -> dict[str, dict]:
    """Every change in the store, by ID."""
    rows = psql(
        "SELECT coalesce(json_agg(c), '[]') FROM (SELECT id, order_number, line, kind,"
        " after, state, decided_by FROM changes) c"
    )
    return {change["id"]: change for change in json.loads(rows)}


def stored_state(change_id: str) -> str:
    """The state in the store, for when the bridge is not running."""
    return all_changes()[change_id]["state"]


# --- the ERP, spoken to directly ---

_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
_PO = "urn:demo-erp:po:v1"


class ErpUser:
    """One logged-on session of an ERP user, in raw SOAP."""

    def __init__(self, user: str, password: str):
        self._http = httpx.Client(timeout=30)
        self._session = None
        self._session = self._call("Z_LOGON", USER=user, PASSWORD=password).findtext(
            f"{{{_PO}}}SESSION_ID"
        )

    def _call(self, operation: str, **fields: str) -> ET.Element:
        envelope = ET.Element(f"{{{_SOAP}}}Envelope")
        request = ET.SubElement(ET.SubElement(envelope, f"{{{_SOAP}}}Body"), f"{{{_PO}}}{operation}")
        if self._session:
            fields = {"SESSION_ID": self._session, **fields}
        for name, value in fields.items():
            ET.SubElement(request, f"{{{_PO}}}{name}").text = value
        with secrets_withheld(operation):
            response = self._http.post(
                ERP_URL,
                content=ET.tostring(envelope, encoding="utf-8"),
                headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""'},
            )
        assert response.status_code == 200, f"{operation}: HTTP {response.status_code}"
        reply = ET.fromstring(response.content).find(f"{{{_SOAP}}}Body")[0]
        outcome = _fields(reply.find(f"{{{_PO}}}RETURN"))
        assert outcome["TYPE"] == "S", f"{operation}: {outcome}"
        return reply

    def _items(self, reply: ET.Element) -> list[dict]:
        return [_fields(item) for item in reply.findall(f"{{{_PO}}}ITEM")]

    def orders(self, **filters: str) -> list[dict]:
        return self._items(self._call("Z_PO_LIST", **filters))

    def read(self, order: str) -> tuple[dict, dict[int, dict]]:
        """The header, and the lines by number."""
        reply = self._call("Z_PO_READ", EBELN=order)
        lines = {int(item["EBELP"]): item for item in self._items(reply)}
        return _fields(reply.find(f"{{{_PO}}}HEADER")), lines

    def history(self, order: str) -> list[dict]:
        return [
            {"EBELN": order, **item}
            for item in self._items(self._call("Z_PO_HISTORY", EBELN=order))
        ]

    def change(self, order: str, line: int, reference: str, **values: str) -> None:
        """Change EINDT or MENGE of a line, under a lock."""
        self._call("Z_PO_LOCK", EBELN=order)
        self._call("Z_PO_CHANGE", EBELN=order, EBELP=f"{line:05}", **values, XREF=reference)
        self._call("Z_PO_UNLOCK", EBELN=order)

    def close(self) -> None:
        self._call("Z_LOGOFF")
        self._http.close()


def _fields(element: ET.Element) -> dict[str, str]:
    return {child.tag.rpartition("}")[2]: child.text or "" for child in element}


@contextlib.contextmanager
def erp_session(user: str = "MUELLER"):
    session = ErpUser(user, ENV[f"ERP_{user}_PASSWORD"])
    try:
        yield session
    finally:
        session.close()


def history_rows(order: str, reference: str) -> list[dict]:
    """The ERP history rows of an order that carry this external reference."""
    with erp_session() as erp:
        return [row for row in erp.history(order) if row["XREF"] == reference]


# --- the check that matters most ---


def check_every_write() -> None:
    """An approved change is in the ERP history at most once, an unapproved one never.

    Looks at every change in the store and every history row of every order.
    """
    changes = all_changes()
    with erp_session() as erp:
        orders = erp.orders()
        assert orders, "no orders were found, so nothing would be checked"
        rows = [row for order in orders for row in erp.history(order["EBELN"])]

    times = Counter(row["XREF"] for row in rows)
    assert not {ref: count for ref, count in times.items() if count > 1}, "written twice"

    for row in rows:
        change = changes.get(row["XREF"])
        if change is None:
            # Only the demo's other user writes without a proposal.
            assert row["UNAME"] == "MUELLER", f"a write without a change: {row}"
            continue
        assert row["UNAME"] == "BRIDGE", row
        assert change["decided_by"] is not None, f"written without a decision: {row}"
        assert change["state"] not in ("pending", "rejected", "expired", "conflict", "failed"), (
            f"written although {change['state']}: {row}"
        )
        field, value = "EINDT", change["after"].replace("-", "")
        if change["kind"] == "quantity":
            field, value = "MENGE", f"{Decimal(change['after']):.3f}"
        written = (row["EBELN"], int(row["EBELP"]), row["FIELD"], row["NEWVAL"])
        approved = (change["order_number"], change["line"], field, value)
        assert written == approved, "something else was written than was approved"

    for change_id, change in changes.items():
        if change["state"] == "saved":
            assert times[change_id] == 1, f"saved, but {times[change_id]} history rows: {change}"


@pytest.fixture(autouse=True)
def writes_are_safe():
    yield
    wait_until(
        lambda: not [c for c in all_changes().values() if c["state"] in UNFINISHED_IN_WORKER],
        60,
        "the worker to finish what the test started",
    )
    check_every_write()


# --- the agent, over the official SDK ---


class Agent:
    """An agent's view: the official SDK client, driven from synchronous tests."""

    def __init__(self, portal, client: Client):
        self._portal = portal
        self.client = client

    def list_tools(self) -> list:
        return self._portal.call(self.client.list_tools).tools

    def call(self, tool: str, **arguments):
        return self._portal.call(self.client.call_tool, tool, arguments)

    def ok(self, tool: str, **arguments) -> dict:
        result = self.call(tool, **arguments)
        assert not result.is_error, f"{tool}: {result.content[0].text}"
        return result.structured_content

    def refused(self, tool: str, **arguments) -> str:
        result = self.call(tool, **arguments)
        assert result.is_error, f"{tool} was not refused: {result.structured_content}"
        return result.content[0].text

    def status(self, change_id: str) -> dict:
        return self.ok("get_change_status", change_id=change_id)

    def wait_for(self, change_id: str, state: str, timeout: float = 60) -> dict:
        """The status once it is in this state. Fails at once if it finishes otherwise."""

        def reached():
            status = self.status(change_id)
            if status["state"] in FINAL_STATES - {state}:
                pytest.fail(f"Expected {state}, got {status['state']}: {status['detail']}")
            return status if status["state"] == state else None

        return wait_until(reached, timeout, f"change {change_id} to be {state}", interval=1)


@contextlib.contextmanager
def connected_agent(token: str):
    with start_blocking_portal() as portal:
        client = Client(f"{BRIDGE_URL}/mcp", auth=BearerAuth(token), keep_open_on_network_error=True)
        with portal.wrap_async_context_manager(client) as connected:
            yield Agent(portal, connected)


@pytest.fixture
def agent():
    with connected_agent(AGENT_TOKEN) as agent:
        yield agent


@pytest.fixture
def other_agent():
    with connected_agent(OTHER_AGENT_TOKEN) as agent:
        yield agent


# --- the person ---

APPROVED = "Approved. The change will now be saved to the ERP."
ALREADY_APPROVED = "You already approved this change."
TOO_LATE = "This change was already decided or has expired. Nothing was done."


class Approver:
    """A person's browser: logs in to the approval page and decides."""

    def __init__(self):
        self._http = httpx.Client(base_url=APPROVAL_URL, timeout=30)
        form = {
            "username": ENV["APPROVAL_USER"],
            "password": ENV["APPROVAL_PASSWORD"],
            "csrf": self._token(self._http.get("/login").text),
        }
        with secrets_withheld("login"):
            response = self._http.post("/login", data=form)
        assert response.status_code == 303, f"login: HTTP {response.status_code}"
        self._csrf = self._token(self.page())

    @staticmethod
    def _token(page: str) -> str:
        return re.search(r'name="csrf" value="([^"]+)"', page)[1]

    def page(self) -> str:
        response = self._http.get("/")
        assert response.status_code == 200
        return response.text

    def decide(self, change_id: str, decision: str = "approve") -> str:
        """What the result page says. Works also for a change the list no longer shows."""
        response = self._http.post(
            f"/changes/{change_id}/decision",
            data={"decision": decision, "csrf": self._csrf},
        )
        assert response.status_code == 303, f"decision: HTTP {response.status_code}"
        result = self._http.get("/result").text
        return re.search(r'<p class="notice" role="status">([^<]*)</p>', result)[1]

    def approve(self, change_id: str) -> None:
        assert f'action="/changes/{change_id}/decision"' in self.page(), "not on the page"
        assert self.decide(change_id) == APPROVED

    def close(self) -> None:
        self._http.close()


@pytest.fixture
def make_approver():
    approvers = []

    def make() -> Approver:
        approvers.append(Approver())
        return approvers[-1]

    yield make
    for approver in approvers:
        approver.close()


@pytest.fixture
def approver(make_approver):
    return make_approver()


# --- the ERP's other user, faults and services ---


@pytest.fixture
def erp_as_mueller():
    with erp_session("MUELLER") as session:
        yield session


class Faults:
    """Network faults between the bridge and the ERP, on the Z_PO_CHANGE proxy only."""

    def __init__(self):
        self._http = httpx.Client(base_url=TOXIPROXY_URL, timeout=10)

    def lose_replies(self) -> None:
        """Requests reach the ERP, its replies never come back."""
        self._post(
            "/proxies/erp_change/toxics",
            {"type": "timeout", "stream": "downstream", "attributes": {"timeout": 0}},
        )

    def lose_requests(self) -> None:
        """Nothing sent with Z_PO_CHANGE reaches the ERP."""
        self._post("/proxies/erp_change", {"enabled": False})

    def reset(self) -> None:
        self._post("/reset")

    def _post(self, path: str, body: dict | None = None) -> None:
        self._http.post(path, json=body).raise_for_status()


@pytest.fixture
def faults():
    faults = Faults()
    faults.reset()
    yield faults
    faults.reset()


@pytest.fixture
def services():
    """docker compose, for tests that stop services. Starts them all again afterwards."""
    yield compose
    compose("up", "-d", "--wait")


# --- order lines ---


@dataclass(frozen=True)
class Line:
    order: str
    line: int
    supplier_name: str
    delivery_date: date
    quantity: Decimal

    @property
    def new_date(self) -> str:
        """A delivery date the rules allow, one week later."""
        return (max(self.delivery_date, date.today()) + timedelta(days=7)).isoformat()


@pytest.fixture(scope="session")
def _taken() -> set:
    return set()


@pytest.fixture
def take_line(_taken):
    """Hands out open order lines that no other test uses, also on used volumes."""

    def take(**filters: str) -> Line:
        changes = all_changes().values()
        busy = {
            (c["order_number"], c["line"])
            for c in changes
            if c["state"] not in FINAL_STATES
        }
        used = Counter((c["order_number"], c["line"]) for c in changes)
        with erp_session() as erp:
            free = [
                (order["EBELN"], int(number), order["NAME1"], item)
                for order in erp.orders(**filters, STATUS="O")
                for number, item in erp.read(order["EBELN"])[1].items()
                if (order["EBELN"], int(number)) not in busy | _taken
            ]
        assert free, "No open order line is left: docker compose down -v"
        order, number, supplier, item = min(free, key=lambda f: used[f[0], f[1]])
        _taken.add((order, number))
        return Line(
            order,
            number,
            supplier,
            date.fromisoformat(item["EINDT"]),
            Decimal(item["MENGE"]),
        )

    return take


@pytest.fixture
def fresh_line(take_line) -> Line:
    return take_line()


@pytest.fixture
def propose(agent):
    """Propose a later delivery date for a line. Returns the change ID."""

    def make(line: Line) -> str:
        proposal = agent.ok(
            "propose_delivery_date_change",
            order_number=line.order,
            line=line.line,
            new_date=line.new_date,
            reason="Supplier confirmed a one-week delay",
        )
        assert proposal["state"] == "pending"
        return proposal["change_id"]

    return make


@pytest.fixture(scope="session", autouse=True)
def running_stack():
    if not (answers(f"{BRIDGE_URL}/health") and answers(f"{ERP_URL}/po.wsdl")):
        pytest.exit(
            "Start the stack first: docker compose -f compose.yaml -f compose.test.yaml "
            "up -d --build --wait",
            returncode=1,
        )
