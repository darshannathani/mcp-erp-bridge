import contextlib
import re
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
import pytest
from fastapi.testclient import TestClient

from approval.app import create_app
from approval.config import Settings

STORE_SCRIPTS = Path(__file__).parents[2] / "store"
_PASSWORDS = {
    "postgres": "test-admin",
    "bridge_app": "test-bridge",
    "approval_app": "test-approval",
}
USER, PASSWORD = "test-approver", "test-only-password"


@pytest.fixture(scope="session")
def database():
    """PostgreSQL set up by the scripts in store/. Maps a user name to its database URL."""
    from testcontainers.core.container import DockerContainer

    container = (
        DockerContainer("postgres:17.12-alpine@sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325")
        .with_env("POSTGRES_DB", "bridge")
        .with_env("POSTGRES_PASSWORD", _PASSWORDS["postgres"])
        .with_env("BRIDGE_DB_PASSWORD", _PASSWORDS["bridge_app"])
        .with_env("APPROVAL_DB_PASSWORD", _PASSWORDS["approval_app"])
        .with_volume_mapping(str(STORE_SCRIPTS), "/docker-entrypoint-initdb.d", "ro")
        .with_exposed_ports(5432)
    )
    with container:
        address = f"{container.get_container_host_ip()}:{container.get_exposed_port(5432)}"
        urls = {
            user: f"postgresql://{user}:{password}@{address}/bridge"
            for user, password in _PASSWORDS.items()
        }
        # The server only listens on the network once the scripts have run.
        deadline = time.monotonic() + 90
        while True:
            try:
                psycopg.connect(urls["approval_app"], connect_timeout=2).close()
                break
            except psycopg.OperationalError:
                if time.monotonic() > deadline:
                    raise RuntimeError(container.get_logs()) from None
                time.sleep(0.5)
        yield urls


@pytest.fixture
def db(database):
    """The same, with empty tables."""
    with psycopg.connect(database["postgres"], autocommit=True) as admin:
        admin.execute("TRUNCATE changes, audit_log")
    return database


def query(url, sql, *params):
    """Run one statement as the given user and return its rows, if any."""
    with psycopg.connect(url, autocommit=True) as connection:
        cursor = connection.execute(sql, params or None)
        return cursor.fetchall() if cursor.description else []


def propose(db, *, minutes=30, **values):
    """Insert a pending change as the bridge does. Returns its ID as text."""
    row = {
        "order_number": "4500004711",
        "line": 10,
        "kind": "delivery_date",
        "before": "2027-01-08",
        "after": "2027-01-15",
        "change_counter": 1,
        "reason": "Supplier confirmed a one-week delay",
        "agent": "demo-agent",
        "description": "M8 steel bolts",
        "supplier_name": "Nordwind Metall",
        "unit": "PC",
        **values,
    }
    sql = (
        f"INSERT INTO changes ({', '.join(row)}, expires_at)"
        f" VALUES ({', '.join(['%s'] * len(row))}, now() + %s * interval '1 minute') RETURNING id"
    )
    return str(query(db["bridge_app"], sql, *row.values(), minutes)[0][0])


def state_of(db, change_id):
    return query(db["bridge_app"], "SELECT state FROM changes WHERE id = %s", change_id)[0][0]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def settings_env(database_url, **values):
    return {
        "APPROVAL_USER": USER,
        "APPROVAL_PASSWORD": PASSWORD,
        "APPROVAL_SESSION_SECRET": "test-only-session-secret",
        "DATABASE_URL": database_url,
        **values,
    }


def client_for(database_url, clock=None, **env):
    app = create_app(Settings.from_env(settings_env(database_url, **env)), clock=clock or Clock())
    return TestClient(app, base_url="http://127.0.0.1", follow_redirects=False)


def csrf_in(page):
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


def log_in(client, username=USER, password=PASSWORD):
    token = csrf_in(client.get("/login").text)
    return client.post("/login", data={"username": username, "password": password, "csrf": token})


def decide(client, change_id, decision="approve", csrf=None):
    """POST a decision, with the token of the list page unless another is given."""
    if csrf is None:
        csrf = csrf_in(client.get("/").text)
    return client.post(
        f"/changes/{change_id}/decision", data={"decision": decision, "csrf": csrf}
    )


@contextlib.contextmanager
def lossy(url, cut_on, hang=False):
    """A way to the database that loses the reply to the message holding cut_on.

    The server gets the message. With hang the connection stays open, otherwise it breaks.
    """
    target = urlsplit(url)
    listener = socket.create_server(("127.0.0.1", 0))
    sockets = [listener]

    def pump(source, sink, cut, upwards):
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                if upwards and cut_on in data:
                    cut.set()
                elif not upwards and cut.is_set():
                    if hang:
                        continue
                    break
                sink.sendall(data)
        for end in (source, sink):
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)

    def accept():
        with contextlib.suppress(OSError):
            while True:
                client, _ = listener.accept()
                server = socket.create_connection((target.hostname, target.port))
                sockets.extend((client, server))
                cut = threading.Event()
                for args in ((client, server, cut, True), (server, client, cut, False)):
                    threading.Thread(target=pump, args=args, daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    relay = f"127.0.0.1:{listener.getsockname()[1]}"
    try:
        login = f"{target.username}:{target.password}"
        yield f"postgresql://{login}@{relay}{target.path}?sslmode=disable"
    finally:
        for each in sockets:
            each.close()
