"""Which containers can open a connection to which, with compose.yaml alone."""

import subprocess

import pytest
from conftest import compose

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


def addresses(service: str) -> list[str]:
    """The service's name and every IP address it has."""
    container = compose("ps", "-q", service, test_ports=False).strip()
    found = subprocess.run(
        ["docker", "inspect", "-f",
         "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", container],
        capture_output=True, text=True, check=True,
    ).stdout.split()  # fmt: skip
    assert found
    return [service, *found]


def probe(source: str, host: str, port: int) -> str:
    result = compose(
        "exec", "-T", source, "python", "-c", PROBE, host, str(port), test_ports=False
    ).strip()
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


def test_approval_cannot_reach_the_bridge(without_test_ports):
    assert probe("approval", "store", 5432) == "open"

    assert reached("approval", [("bridge", 8080)]) == []
