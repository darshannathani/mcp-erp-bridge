import asyncio
import contextlib
import json
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
import pytest

from bridge.mcp import Tool, ToolError

VERSION = "2026-07-28"
STORE_SCRIPTS = Path(__file__).parents[2] / "store"
_PASSWORDS = {"postgres": "test-admin", "bridge_app": "test-bridge", "approval_app": "test-approval"}


def run(coroutine):
    """asyncio.run, on a loop psycopg can use: its async mode refuses Windows' default one."""
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    return asyncio.run(coroutine, loop_factory=factory)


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
                psycopg.connect(urls["bridge_app"], connect_timeout=2).close()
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


async def _echo(arguments, agent):
    return {"ok": True}


async def _refuse(arguments, agent):
    raise ToolError("The order is closed")


async def _crash(arguments, agent):
    raise RuntimeError("password=hunter2")


def _tool(name, handler):
    return Tool(
        name=name,
        title=name.title(),
        description=f"Dummy tool {name}",
        input_schema={
            "type": "object",
            "properties": {"line": {"type": "integer"}, "quantity": {"type": "number"}},
            "additionalProperties": False,
        },
        output_schema={"type": "object"},
        handler=handler,
    )


@pytest.fixture
def tools():
    return [_tool("echo", _echo), _tool("refuse", _refuse), _tool("crash", _crash)]


def make_request(method="tools/call", name="echo", arguments=None, version=VERSION, request_id=1):
    """Headers and body of a well-formed request, for tests to alter."""
    params = {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    }
    headers = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    if method == "tools/call":
        params["name"] = name
        params["arguments"] = arguments or {}
        headers["Mcp-Name"] = name
    body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    return headers, body


def encode(body):
    return json.dumps(body).encode()


@contextlib.contextmanager
def lossy(url, cut_on, deliver=True, hang=False):
    """A way to the database that breaks when the client sends cut_on. Yields its URL.

    With deliver, the server gets the message and only its reply is lost. With hang, the
    connection stays open, so the client is left waiting.
    """
    target = urlsplit(url)
    listener = socket.create_server(("127.0.0.1", 0))
    sockets = [listener]

    def pump(source, sink, cut, upwards):
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                if upwards and cut_on in data:
                    cut.set()
                    if not deliver:
                        if hang:
                            continue
                        break
                elif not upwards and cut.is_set():
                    # The server has answered, so it has done the work.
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
        yield f"postgresql://{target.username}:{target.password}@{relay}{target.path}?sslmode=disable"
    finally:
        for each in sockets:
            each.close()
