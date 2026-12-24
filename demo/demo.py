"""Plays one of the three moments against the running stack and prints what happened.

    docker compose run --rm demo normal|lost-reply|conflict [--auto-approve]

The agent's side speaks MCP to the bridge by hand. What the ERP holds is read from the ERP
itself, as its user MUELLER, so nothing has to be taken on the bridge's word.

Exit code: 0 the expected outcome, 1 another outcome, 3 something is not ready,
130 interrupted.
"""

import argparse
import contextlib
import os
import re
import signal
import sys
import textwrap
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

import httpx

BRIDGE_URL = "http://bridge:8080"
APPROVAL_URL = "http://approval:8080"
ERP_URL = "http://erp:8080/ws"
TOXIPROXY_URL = "http://faults:8474"

PROTOCOL_VERSION = "2026-07-28"
# How long to wait for a person, and then for the worker.
DECISION_WAIT_SECONDS = 300
SAVE_WAIT_SECONDS = 180

FINAL_STATES = {"saved", "rejected", "expired", "conflict", "failed", "needs_attention"}
REASON = "Supplier confirmed a one-week delay"


class NotReady(Exception):
    """The demo can't run. Nothing to do with how a change ends."""


class Unexpected(Exception):
    """The moment did not go as it should."""


# --- printing ---

_step = 0


def step(title: str) -> None:
    global _step
    _step += 1
    print(f"\n{_step}. {title}")


def say(text: str) -> None:
    for line in textwrap.wrap(text, width=72):
        print(f"   {line}")


# --- the agent: MCP over HTTP, by hand ---


class Agent:
    def __init__(self, http: httpx.Client, token: str):
        self._http = http
        self._token = token

    def call(self, tool: str, **arguments) -> dict:
        """The tool's result, as the protocol gives it. Waits out the rate limit."""
        while True:
            response = self._http.post(
                f"{BRIDGE_URL}/mcp",
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": PROTOCOL_VERSION,
                    "Mcp-Method": "tools/call",
                    "Mcp-Name": tool,
                },
                json={
                    "jsonrpc": "2.0",
                    "id": str(uuid.uuid4()),
                    "method": "tools/call",
                    "params": {
                        "name": tool,
                        "arguments": arguments,
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                            "io.modelcontextprotocol/clientCapabilities": {},
                        },
                    },
                },
            )
            if response.status_code == 401:
                raise NotReady("The bridge refused the agent token. Is .env the one in use?")
            result = response.json().get("result") if response.status_code == 200 else None
            if result is None:
                raise NotReady(f"The bridge answered {tool} with HTTP {response.status_code}.")
            if result["isError"]:
                wait = re.match(r"Too many tool calls\. Try again in (\d+)", _text(result))
                if wait:
                    say(f"(rate limit: waiting {wait[1]} seconds)")
                    time.sleep(int(wait[1]))
                    continue
            return result

    def ok(self, tool: str, **arguments) -> dict:
        result = self.call(tool, **arguments)
        if result["isError"]:
            raise Unexpected(f"{tool} was refused: {_text(result)}")
        return result["structuredContent"]


def _text(result: dict) -> str:
    return result["content"][0]["text"]


# --- the ERP, spoken to directly as its user MUELLER ---

_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
_PO = "urn:demo-erp:po:v1"


class Erp:
    """One logged-on session."""

    def __init__(self, http: httpx.Client, password: str):
        self._http = http
        self._session = None
        reply = self._call("Z_LOGON", USER="MUELLER", PASSWORD=password)
        self._session = reply.findtext(f"{{{_PO}}}SESSION_ID")

    def _call(self, operation: str, **fields: str) -> ET.Element:
        envelope = ET.Element(f"{{{_SOAP}}}Envelope")
        body = ET.SubElement(envelope, f"{{{_SOAP}}}Body")
        request = ET.SubElement(body, f"{{{_PO}}}{operation}")
        if self._session:
            fields = {"SESSION_ID": self._session, **fields}
        for name, value in fields.items():
            ET.SubElement(request, f"{{{_PO}}}{name}").text = value
        response = self._http.post(
            ERP_URL,
            content=ET.tostring(envelope, encoding="utf-8"),
            headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""'},
        )
        if response.status_code != 200:
            raise NotReady(f"The ERP answered {operation} with HTTP {response.status_code}.")
        reply = ET.fromstring(response.content).find(f"{{{_SOAP}}}Body")[0]
        outcome = _fields(reply.find(f"{{{_PO}}}RETURN"))
        if outcome["TYPE"] != "S":
            raise NotReady(f"The ERP refused {operation}: error {outcome['ID']} {outcome['NUMBER']}.")
        return reply

    def _items(self, reply: ET.Element) -> list[dict]:
        return [_fields(item) for item in reply.findall(f"{{{_PO}}}ITEM")]

    def delivery_date(self, order: str, line: int) -> str:
        for item in self._items(self._call("Z_PO_READ", EBELN=order)):
            if int(item["EBELP"]) == line:
                return _iso(item["EINDT"])
        raise Unexpected(f"The ERP has no line {line} in order {order}.")

    def history(self, order: str, reference: str) -> list[dict]:
        """The history rows of an order that carry this external reference."""
        rows = self._items(self._call("Z_PO_HISTORY", EBELN=order))
        return [row for row in rows if row["XREF"] == reference]

    def change_delivery_date(self, order: str, line: int, new: date, reference: str) -> None:
        self._call("Z_PO_LOCK", EBELN=order)
        self._call(
            "Z_PO_CHANGE",
            EBELN=order,
            EBELP=f"{line:05}",
            EINDT=f"{new:%Y%m%d}",
            XREF=reference,
        )
        self._call("Z_PO_UNLOCK", EBELN=order)

    def log_off(self) -> None:
        self._call("Z_LOGOFF")


def _fields(element: ET.Element) -> dict[str, str]:
    return {child.tag.rpartition("}")[2]: child.text or "" for child in element}


def _iso(wire_date: str) -> str:
    return datetime.strptime(wire_date, "%Y%m%d").date().isoformat()


# --- the person, for --auto-approve ---


def approve_as_the_person(change_id: str, user: str, password: str) -> None:
    """Log in to the approval page and approve, the way a browser would."""
    with httpx.Client(base_url=APPROVAL_URL, timeout=30, trust_env=False) as page:

        def token(path: str) -> str:
            found = re.search(r'name="csrf" value="([^"]+)"', page.get(path).text)
            if not found:
                raise NotReady(f"The approval page gave no form at {path}.")
            return found[1]

        form = {"username": user, "password": password, "csrf": token("/login")}
        if page.post("/login", data=form).status_code != 303:
            raise NotReady("The approval page refused the login. Is .env the one in use?")
        page.post(
            f"/changes/{change_id}/decision",
            data={"decision": "approve", "csrf": token("/")},
        )
        notice = re.search(r'<p class="notice" role="status">([^<]*)</p>', page.get("/result").text)
        if not notice or not notice[1].startswith(("Approved.", "You already approved")):
            raise Unexpected(f"The approval was not recorded: {notice[1] if notice else '?'}")


# --- the fault ---


class LostReply:
    """While on, the ERP's replies on the Z_PO_CHANGE connection never arrive."""

    _TOXICS = f"{TOXIPROXY_URL}/proxies/erp_change/toxics"
    _NAME = "demo_lost_reply"

    def __init__(self, http: httpx.Client):
        self._http = http

    def add(self) -> None:
        self.remove()  # left over if an earlier run was killed
        self._http.post(
            self._TOXICS,
            json={
                "name": self._NAME,
                "type": "timeout",
                "stream": "downstream",
                "attributes": {"timeout": 0},
            },
        ).raise_for_status()

    def remove(self) -> None:
        response = self._http.delete(f"{self._TOXICS}/{self._NAME}")
        if response.status_code != 404:
            response.raise_for_status()


# --- the moments ---


class Demo:
    def __init__(self, auto_approve: bool):
        self.auto_approve = auto_approve
        self.user = _setting("APPROVAL_USER")
        self.approval_password = _setting("APPROVAL_PASSWORD")
        self.approval_port = os.environ.get("APPROVAL_PORT") or "8090"
        self.erp_password = _setting("ERP_MUELLER_PASSWORD")
        # name:token of the first agent
        token = _setting("AGENT_TOKENS").split(",")[0].partition(":")[2].strip()
        self.http = httpx.Client(timeout=30, trust_env=False)
        self.agent = Agent(self.http, token)

    @contextlib.contextmanager
    def erp(self):
        """A short session each time: an idle one ends while a person thinks."""
        session = Erp(self.http, self.erp_password)
        try:
            yield session
        finally:
            session.log_off()

    def check_ready(self) -> None:
        for name, url in (
            ("The bridge", f"{BRIDGE_URL}/health"),
            ("The approval page", f"{APPROVAL_URL}/health"),
            ("The ERP", f"{ERP_URL}/po.wsdl"),
            ("The fault proxy", f"{TOXIPROXY_URL}/version"),
        ):
            try:
                ready = self.http.get(url, timeout=5).status_code == 200
            except httpx.HTTPError:
                ready = False
            if not ready:
                raise NotReady(f"{name} is not ready.")

    def propose(self) -> dict:
        """Pick an open line that fits and isn't busy, and propose one week later."""
        step("The agent picks an order line")
        found = self.agent.ok("find_purchase_orders", status="open", limit=50)["orders"]
        today = datetime.now(timezone.utc).date()
        for summary in sorted(found, key=lambda o: o["next_delivery_date"]):
            order = self.agent.ok("get_purchase_order", order_number=summary["order_number"])
            # The earliest line first, so that repeated runs move on to other lines.
            for line in sorted(order["lines"], key=lambda each: each["delivery_date"]):
                new = max(date.fromisoformat(line["delivery_date"]), today) + timedelta(days=7)
                fits = float(line["received_quantity"]) < float(line["quantity"])
                if not fits or new > today + timedelta(days=365):
                    continue
                result = self.agent.call(
                    "propose_delivery_date_change",
                    order_number=order["order_number"],
                    line=line["line"],
                    new_date=new.isoformat(),
                    reason=REASON,
                )
                if result["isError"]:
                    if "unfinished change" in _text(result):
                        continue  # busy with another change
                    raise Unexpected(f"The proposal was refused: {_text(result)}")
                proposal = result["structuredContent"]
                say(f"Order {order['order_number']}, line {line['line']}")
                say(f"{line['description']}, from {order['supplier_name']}")
                step("The agent proposes a new delivery date")
                say(f"Delivery date: {proposal['before']} now, {proposal['after']} proposed")
                say(f"Reason given: {REASON}")
                say(f"Change {proposal['change_id']} is pending.")
                say("Nothing has been written: there is no tool that approves.")
                return proposal
        raise NotReady(
            "No open order line is free. For fresh data: docker compose down -v, "
            "then docker compose up -d --wait."
        )

    def decide(self, proposal: dict) -> None:
        step("A person approves")
        if self.auto_approve:
            approve_as_the_person(proposal["change_id"], self.user, self.approval_password)
            say(f"{self.user} approved it on the approval page.")
            say("(--auto-approve: the demo logged in as that person.)")
            return
        print(f"   Open  http://127.0.0.1:{self.approval_port}")
        say(f"Log in as {self.user}. The password is APPROVAL_PASSWORD in .env.")
        say(f"Approve the change of order {proposal['order_number']}, line {proposal['line']}.")
        say("Waiting up to 5 minutes...")
        status = self.wait(
            proposal,
            lambda s: s["state"] != "pending",
            DECISION_WAIT_SECONDS,
            "Nobody decided in 5 minutes.",
            interval=2,
        )
        if status["state"] in ("rejected", "expired"):
            raise Unexpected(f"The change was {status['state']}. Nothing was written.")
        say(f"{self.user}, the page's only login, approved it.")

    def status(self, proposal: dict) -> dict:
        return self.agent.ok("get_change_status", change_id=proposal["change_id"])

    def wait(self, proposal, reached, seconds, problem, interval=1.5) -> dict:
        end = time.monotonic() + seconds
        while not reached(status := self.status(proposal)):
            if time.monotonic() > end:
                raise Unexpected(problem)
            time.sleep(interval)
        return status

    def finish(self, proposal: dict) -> dict:
        """Follow the change to its end, printing each state seen."""
        seen = []

        def done(status: dict) -> bool:
            if status["state"] not in seen:
                seen.append(status["state"])
                say(f"state: {status['state']}")
            return status["state"] in FINAL_STATES

        return self.wait(proposal, done, SAVE_WAIT_SECONDS, "The change did not finish in time.")

    def the_erp_afterwards(self, proposal: dict) -> tuple[str, list[dict]]:
        step("What the ERP holds now")
        order, line = proposal["order_number"], proposal["line"]
        with self.erp() as erp:
            now = erp.delivery_date(order, line)
            rows = erp.history(order, proposal["change_id"])
        say(f"Delivery date before: {proposal['before']}")
        say(f"Delivery date now:    {now}")
        say(f"ERP history rows for this change: {len(rows)}")
        for row in rows:
            say(
                f"  line {int(row['EBELP'])}: {row['FIELD']} {row['OLDVAL']} -> "
                f"{row['NEWVAL']}, by user {row['UNAME']}"
            )
        return now, rows

    def expect(self, status: dict, state: str, rows: list, count: int) -> None:
        if status["state"] != state or len(rows) != count:
            raise Unexpected(
                f"Expected {state} with {count} history rows, got {status['state']} with "
                f"{len(rows)}. {status['detail'] or ''}"
            )
        print(f"\nResult: {state}, {count} history row{'' if count == 1 else 's'}.")

    def normal(self) -> None:
        proposal = self.propose()
        self.decide(proposal)
        step("The bridge saves it")
        status = self.finish(proposal)
        now, rows = self.the_erp_afterwards(proposal)
        if rows and now != proposal["after"]:
            raise Unexpected("The ERP does not hold the approved date.")
        self.expect(status, "saved", rows, 1)

    def lost_reply(self) -> None:
        proposal = self.propose()
        fault = LostReply(self.http)
        try:
            step("The network is set to lose the ERP's reply")
            fault.add()
            say("The ERP will get the write. Its answer will never arrive.")
            self.decide(proposal)
            order = proposal["order_number"]

            def written(status: dict) -> bool:
                nonlocal rows
                with self.erp() as erp:
                    rows = erp.history(order, proposal["change_id"])
                return bool(rows) or status["state"] in FINAL_STATES

            rows = []
            status = self.wait(proposal, written, SAVE_WAIT_SECONDS, "The ERP got no write.", 1)
            if not rows:
                raise Unexpected(
                    f"The ERP got no write: the change is {status['state']}. "
                    f"{status['detail'] or ''}"
                )
            step("The ERP saves, but the bridge hears nothing")
            say("The ERP has the change already.")
            say(f"The bridge still says: {status['state']}")
            say("A simple retry would now write it a second time.")
            step("The bridge looks before it sends again")
            started = time.monotonic()
            status = self.finish(proposal)
            say(f"(finished after another {time.monotonic() - started:.0f} seconds)")
            if status["detail"]:
                say(f"The bridge reports: {status['detail']}")
            _, rows = self.the_erp_afterwards(proposal)
        finally:
            _ignore_signals()  # a second Ctrl+C must not leave the fault behind
            fault.remove()
            print("\n(The network fault is removed.)")
        if "had no record of the ERP's confirmation" not in (status["detail"] or ""):
            raise Unexpected("The reply was not lost, so this showed nothing.")
        self.expect(status, "saved", rows, 1)

    def conflict(self) -> None:
        proposal = self.propose()
        step("Meanwhile, another user changes the same line in the ERP")
        theirs = date.fromisoformat(proposal["after"]) + timedelta(days=1)
        order, line = proposal["order_number"], proposal["line"]
        with self.erp() as erp:
            erp.change_delivery_date(order, line, theirs, f"mueller-{uuid.uuid4().hex[:20]}")
        say(f"MUELLER set the delivery date to {theirs.isoformat()}.")
        say("The person approving has only seen the older preview.")
        self.decide(proposal)
        step("The bridge reads the order again before writing")
        status = self.finish(proposal)
        if status["detail"]:
            say(f"The bridge reports: {status['detail']}")
        now, rows = self.the_erp_afterwards(proposal)
        if now != theirs.isoformat():
            raise Unexpected("The other user's edit did not survive.")
        say("MUELLER's edit stands.")
        self.expect(status, "conflict", rows, 0)


MOMENTS = {
    "normal": (Demo.normal, "A normal change: propose, approve, saved once."),
    "lost-reply": (Demo.lost_reply, "The ERP saves, but its reply is lost. No double write."),
    "conflict": (Demo.conflict, "The order changes after the preview. Nothing is overwritten."),
}


def _setting(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise NotReady(f"{name} is not set. Copy .env.example to .env.")
    return value


def _interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


def _ignore_signals() -> None:
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_IGN)


def main() -> int:
    parser = argparse.ArgumentParser(prog="demo", description=__doc__.partition("\n")[0])
    parser.add_argument("moment", choices=MOMENTS)
    parser.add_argument(
        "--auto-approve",
        action="store_true",
        help="approve as the person would, by logging in to the approval page",
    )
    arguments = parser.parse_args()
    # docker stop and a closed terminal end the demo the same way as Ctrl+C.
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _interrupt)

    play, title = MOMENTS[arguments.moment]
    print(title)
    try:
        demo = Demo(arguments.auto_approve)
        demo.check_ready()
        play(demo)
    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 130
    except Unexpected as problem:
        print(f"\nNOT AS EXPECTED: {problem}")
        return 1
    except NotReady as problem:
        print(f"\nNOT READY: {problem}")
        print("Start the stack with: docker compose up -d --wait")
        return 3
    except httpx.HTTPError as error:
        # The type only: a message could repeat what was sent.
        print(f"\nNOT READY: a service stopped answering ({type(error).__name__}).")
        print("See: docker compose ps")
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
