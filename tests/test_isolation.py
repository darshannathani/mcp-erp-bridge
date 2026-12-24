"""What separates the containers, with compose.yaml alone.

Neither the bridge nor approval can reach the ERP. They share no network with each other, but
Docker may let either reach the other's published port, as any program on the host can. Between
those two the boundary is credentials.
"""

import json
import subprocess

import pytest
from conftest import ENV, OTHER_AGENT_TOKEN, Secret, compose, stored_state

# Prints "open", or the kind of error. A failing docker exec prints neither.
PROBE = """
import socket, sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=3).close()
    print("open")
except OSError as error:
    print("closed", type(error).__name__)
"""


@pytest.fixture
def without_test_ports():
    """The stack as a user runs it. compose.test.yaml publishes the ERP, which opens its IP."""
    compose("up", "-d", "--wait", test_ports=False)
    yield
    compose("up", "-d", "--wait")


def inspect(service: str, template: str):
    """A part of what docker inspect says about the service's container."""
    container = compose("ps", "-q", service, test_ports=False).strip()
    done = subprocess.run(
        ["docker", "inspect", "-f", "{{json " + template + "}}", container],
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(done.stdout)


def networks(service: str) -> dict[str, str]:
    """The service's networks and its IP address on each."""
    found = inspect(service, ".NetworkSettings.Networks")
    assert found
    return {name: network["IPAddress"] for name, network in found.items()}


def addresses(service: str) -> list[str]:
    """The service's name and every IP address it has."""
    return [service, *networks(service).values()]


def run_in(source: str, script: str, *args: str) -> str:
    """What a Python script prints inside a container."""
    return compose("exec", "-T", source, "python", "-c", script, *args, test_ports=False).strip()


def probe(source: str, host: str, port: int) -> str:
    result = run_in(source, PROBE, host, str(port))
    assert result == "open" or result.startswith("closed "), result
    return result.split()[0]


def reached(source: str, targets: list[tuple[str, int]]) -> list[tuple[str, int]]:
    return [
        (address, port)
        for service, port in targets
        for address in addresses(service)
        if probe(source, address, port) == "open"
    ]


def test_bridge_and_approval_cannot_reach_the_erp(without_test_ports):
    # The probe can succeed.
    assert probe("bridge", "faults", 9001) == "open"
    assert probe("approval", "store", 5432) == "open"

    erp = [("erp", 8080), ("erp-db", 1521)]
    assert reached("bridge", erp) == []
    # Nor the proxies in front of it.
    assert reached("approval", erp + [("faults", 9001), ("faults", 9002)]) == []


# Prints the HTTP status and, for a redirect, where to.
POST = """
import http.client, sys
host, port, path, headers, body = sys.argv[1:]
connection = http.client.HTTPConnection(host, int(port), timeout=5)
connection.request("POST", path, body, dict(h.split(": ", 1) for h in headers.splitlines()))
response = connection.getresponse()
print(response.status, response.headers.get("location", ""))
"""

# Python's own error if the name is unknown to the container.
RESOLVE = """
import socket, sys
try:
    socket.getaddrinfo(sys.argv[1], None)
    print("resolves")
except socket.gaierror:
    print("unknown")
"""


def published_port_of(service: str, source: str) -> list[str]:
    """The addresses under which the source can open the service's published port."""
    host_port = ENV.get(f"{service.upper()}_PORT", {"bridge": "8080", "approval": "8090"}[service])
    targets = [(ip, 8080) for ip in networks(service).values()]  # the port in the container
    targets.append(("host.docker.internal", int(host_port)))
    return [f"{host} {port}" for host, port in targets if probe(source, host, port) == "open"]


def test_approval_and_bridge_share_no_network(without_test_ports):
    assert not set(networks("approval")) & set(networks("bridge"))

    for source, other in (("approval", "bridge"), ("bridge", "approval")):
        assert run_in(source, RESOLVE, "store") == "resolves"  # the look-up can succeed
        assert run_in(source, RESOLVE, other) == "unknown"


def test_neither_holds_the_others_credentials(without_test_ports):
    # By the name in .env. Values are compared, and only names are ever shown.
    agents_and_erp = {
        name: ENV[name]
        for name in (
            "ERP_BRIDGE_PASSWORD",
            "ERP_MUELLER_PASSWORD",
            "ERP_DB_PASSWORD",
            "ORACLE_PASSWORD",
            "BRIDGE_DB_PASSWORD",
            "STORE_ADMIN_PASSWORD",
        )
    } | {"the second agent's token": OTHER_AGENT_TOKEN}
    for entry in ENV["AGENT_TOKENS"].split(","):
        agent, _, token = entry.partition(":")
        agents_and_erp[f"the token of {agent}"] = Secret(token)
    approvals = {
        name: ENV[name]
        for name in (
            "APPROVAL_USER",
            "APPROVAL_PASSWORD",
            "APPROVAL_SESSION_SECRET",
            "APPROVAL_DB_PASSWORD",
            "STORE_ADMIN_PASSWORD",  # the owner of the store can approve
        )
    }

    def held(service: str, secrets: dict[str, str]) -> list[str]:
        # Anywhere in a value: a password may be part of a URL.
        values = [entry.partition("=")[2] for entry in inspect(service, ".Config.Env")]
        return [name for name, secret in secrets.items() if any(secret in v for v in values)]

    # Names only from here on. First: the search finds what is there.
    approvals_own = held("approval", approvals)
    bridges_own = held("bridge", agents_and_erp)
    assert "APPROVAL_PASSWORD" in approvals_own
    assert "BRIDGE_DB_PASSWORD" in bridges_own

    leaked_to_approval = held("approval", agents_and_erp)
    leaked_to_bridge = held("bridge", approvals)
    assert leaked_to_approval == []
    assert leaked_to_bridge == []


def test_the_bridge_refuses_approval_without_a_token(without_test_ports):
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "find_purchase_orders",
            "arguments": {},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }
    headers = (
        "Content-Type: application/json\nMCP-Protocol-Version: 2026-07-28\n"
        "Mcp-Method: tools/call\nMcp-Name: find_purchase_orders"
    )
    reachable = published_port_of("bridge", "approval")
    if not reachable:
        pytest.skip("approval can't open the bridge's port at all on this Docker")

    for address in reachable:
        answer = run_in("approval", POST, *address.split(), "/mcp", headers, json.dumps(call))
        assert answer == "401", address


def test_a_decision_from_the_bridge_without_a_login_changes_nothing(
    agent, fresh_line, propose, without_test_ports
):
    change_id = propose(fresh_line)
    reachable = published_port_of("approval", "bridge")
    if not reachable:
        pytest.skip("the bridge can't open the approval page's port at all on this Docker")

    for address in reachable:
        # A Host the page answers to, so that it is the missing login that stops this.
        answer = run_in(
            "bridge",
            POST,
            *address.split(),
            f"/changes/{change_id}/decision",
            "Host: localhost\nContent-Type: application/x-www-form-urlencoded",
            "decision=approve&csrf=made-up",
        )
        assert answer == "303 /login", address
    assert stored_state(change_id) == "pending"


# Tries the three ways to an approved change with the credentials the bridge has.
APPROVE = """
import os, sys
import psycopg

with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as connection:
    change = sys.argv[1]
    print(connection.execute("SELECT state FROM changes WHERE id = %s", (change,)).fetchone()[0])
    for statement in (
        "SELECT decide_change(%s, 'approved', 'the bridge')",
        "UPDATE changes SET state = 'approved' WHERE id = %s",
        # A new row, on another line, that claims to be approved already.
        "INSERT INTO changes (order_number, line, kind, before, after, change_counter,"
        " reason, agent, expires_at, description, supplier_name, unit, state, decided_by,"
        " decided_at) SELECT order_number, 99999, kind, before, after, change_counter,"
        " reason, agent, expires_at, description, supplier_name, unit, 'approved',"
        " 'the bridge', now() FROM changes WHERE id = %s",
    ):
        try:
            connection.execute(statement, (change,))
            print("accepted")
        except psycopg.Error as error:
            print(error.sqlstate, error.diag.message_primary)
"""


def test_the_bridges_database_role_cannot_approve(
    agent, fresh_line, propose, without_test_ports
):
    change_id = propose(fresh_line)

    assert run_in("bridge", APPROVE, change_id).splitlines() == [
        "pending",  # the credentials work and see the change
        "42501 permission denied for function decide_change",
        "42501 Only decide_change approves or rejects",
        "23514 A change starts pending and undecided",
    ]
    assert stored_state(change_id) == "pending"
