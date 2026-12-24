import asyncio
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from bridge.__main__ import main
from bridge.app import create_app
from bridge.config import Settings
from conftest import encode, make_request

ENVIRONMENT = {
    "AGENT_TOKENS": "demo-agent:test-token, second:other-token",
    "ALLOWED_ORIGINS": "http://localhost:6274",
    "ERP_READ_URL": "http://erp.test/read",
    "ERP_CHANGE_URL": "http://erp.test/change",
    "ERP_USER": "BRIDGE",
    "ERP_PASSWORD": "erp-secret",
    "DATABASE_URL": "postgresql://bridge_app:db-secret@store.test/bridge",
}


@pytest.fixture
def client(tools):
    with TestClient(create_app(Settings.from_env(ENVIRONMENT), tools)) as client:
        yield client


def post(client, token="test-token", method="tools/call", extra=None):
    headers, body = make_request(method)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return client.post("/mcp", headers=headers | (extra or {}), content=encode(body))


@pytest.mark.parametrize("token", ["test-token", "other-token"])
def test_tool_call(client, token):
    response = post(client, token)

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json()["result"]["structuredContent"] == {"ok": True}


@pytest.mark.parametrize("token", [None, "wrong", "", "test-token-and-more"])
def test_bad_token(client, token):
    response = post(client, token)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("authorization", [b"Basic test-token", b"test-token", b"Bearer \xe9"])
def test_bad_authorization_header(client, authorization):
    assert post(client, None, extra={"Authorization": authorization}).status_code == 401


def test_foreign_origin(client):
    assert post(client, extra={"Origin": "https://evil.example"}).status_code == 403
    assert client.get("/health", headers={"Origin": "https://evil.example"}).status_code == 403


def test_allowed_origin(client):
    assert post(client, extra={"Origin": "http://localhost:6274"}).status_code == 200


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_only_post_on_the_mcp_endpoint(client, method):
    assert client.request(method, "/mcp").status_code == 405


def test_notification_gets_an_empty_202(client):
    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        content=b'{"jsonrpc":"2.0","method":"notifications/cancelled"}',
    )

    assert (response.status_code, response.content) == (202, b"")


def test_health_needs_no_token(client):
    response = client.get("/health")

    assert (response.status_code, response.json()) == (200, {"status": "ok"})


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_no_other_endpoints(client, path):
    assert client.get(path).status_code == 404


def test_rate_limit_comes_from_the_settings(tools):
    settings = Settings.from_env(ENVIRONMENT | {"TOOL_CALLS_PER_MINUTE": "1"})

    with TestClient(create_app(settings, tools)) as client:
        assert post(client).json()["result"]["isError"] is False
        assert post(client).json()["result"]["isError"] is True


class Worker:
    """Stops when asked, as long as it is not busy."""

    def __init__(self, busy=False):
        self.events = []
        self.busy = busy
        self.stopping = asyncio.Event()

    def stop(self):
        self.events.append("stop")
        self.stopping.set()

    async def start_up(self):
        self.events.append("start_up")

    async def run_forever(self):
        self.events.append("running")
        try:
            await self.stopping.wait()
            if self.busy:
                await asyncio.Event().wait()
            self.events.append("finished")
        except asyncio.CancelledError:
            self.events.append("cancelled")
            raise


def test_worker_runs_as_long_as_the_app(tools):
    worker = Worker()

    with TestClient(create_app(Settings.from_env(ENVIRONMENT), tools, worker)) as client:
        client.get("/health")
        assert worker.events == ["start_up", "running"]

    assert worker.events == ["start_up", "running", "stop", "finished"]


def test_a_worker_that_does_not_finish_in_time_is_cancelled(tools):
    worker = Worker(busy=True)
    settings = Settings.from_env(ENVIRONMENT)
    settings = replace(settings, limits=replace(settings.limits, shutdown_grace_seconds=0.1))

    with TestClient(create_app(settings, tools, worker)):
        pass

    assert worker.events == ["start_up", "running", "stop", "cancelled"]


def test_a_crashed_worker_is_logged_without_its_message(tools, caplog):
    class Crashing(Worker):
        async def run_forever(self):
            raise RuntimeError("password=hunter2")

    with TestClient(create_app(Settings.from_env(ENVIRONMENT), tools, Crashing())) as client:
        assert client.get("/health").status_code == 503

    assert "RuntimeError at " in caplog.text
    assert "test_app.py" in caplog.text
    assert "hunter2" not in caplog.text


def test_health_fails_when_the_worker_has_ended(tools):
    class Ending(Worker):
        async def run_forever(self):
            pass

    with TestClient(create_app(Settings.from_env(ENVIRONMENT), tools, Ending())) as client:
        response = client.get("/health")

    assert (response.status_code, response.json()) == (503, {"status": "the worker has stopped"})


@pytest.mark.parametrize("value", [None, "", " "])
@pytest.mark.parametrize("name", ["ERP_PASSWORD", "DATABASE_URL", "ERP_USER", "ERP_READ_URL", "ERP_CHANGE_URL"])
def test_a_missing_setting_is_named(name, value):
    environment = ENVIRONMENT | {name: value}
    if value is None:
        del environment[name]

    with pytest.raises(ValueError, match=f"^{name} must be set$"):
        Settings.from_env(environment)


def test_the_program_does_not_start_without_its_settings(monkeypatch):
    for name in ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(SystemExit, match="AGENT_TOKENS"):
        main()


def test_the_program_wires_everything(monkeypatch):
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    served = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **options: served.update(options, app=app))

    main()

    assert served["workers"] == 1
    assert served["port"] == 8080
    assert "/mcp" in [route.path for route in served["app"].routes]


def test_settings():
    settings = Settings.from_env(ENVIRONMENT)

    assert settings.agent_tokens == {"demo-agent": "test-token", "second": "other-token"}
    assert settings.allowed_origins == frozenset({"http://localhost:6274"})
    assert settings.erp_read_url == "http://erp.test/read"
    assert settings.erp_change_url == "http://erp.test/change"
    assert str(settings.timezone) == "UTC"
    assert (settings.erp_user, settings.erp_password) == ("BRIDGE", "erp-secret")
    assert "test-token" not in repr(settings)
    assert "erp-secret" not in repr(settings)
    assert settings.database_url == "postgresql://bridge_app:db-secret@store.test/bridge"
    assert "db-secret" not in repr(settings)
    assert "BRIDGE" not in repr(settings)
    assert str(Settings.from_env(ENVIRONMENT | {"TIMEZONE": "Europe/Helsinki"}).timezone) == "Europe/Helsinki"


def test_limits():
    limits = Settings.from_env(ENVIRONMENT).limits

    assert vars(limits) == {
        "max_days_ahead": 365,
        "max_quantity_change_percent": 50,
        "reason_min_length": 10,
        "reason_max_length": 200,
        "approval_expiry_minutes": 30,
        "erp_timeout_seconds": 10,
        "erp_logoff_timeout_seconds": 30,
        "audit_timeout_seconds": 5,
        "store_statement_timeout_seconds": 5,
        "store_timeout_seconds": 8,
        "lock_retry_interval_seconds": 5,
        "lock_retry_total_seconds": 60,
        "checking_window_minutes": 10,
        "check_interval_seconds": 15,
        "max_resends": 1,
        "worker_poll_interval_seconds": 2,
        "expiry_interval_seconds": 60,
        "shutdown_grace_seconds": 20,
        "tool_calls_per_minute": 60,
    }


@pytest.mark.parametrize(
    "tokens",
    ["", "secret-value", "name:", ":secret-value", "a:secret-value,a:t", "a:secret-value,b:secret-value"],
)
def test_bad_agent_tokens_are_refused_without_echoing_them(tokens):
    with pytest.raises(ValueError) as error:
        Settings.from_env(ENVIRONMENT | {"AGENT_TOKENS": tokens})

    assert "secret-value" not in str(error.value)


@pytest.mark.parametrize("value", ["0", "-1", "many"])
def test_bad_rate_limit_is_refused(value):
    with pytest.raises(ValueError):
        Settings.from_env(ENVIRONMENT | {"TOOL_CALLS_PER_MINUTE": value})


@pytest.mark.parametrize(
    "content",
    [
        b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1.5}}',
        b'{"jsonrpc":"2.0","id":"\\ud800","method":"initialize"}',
    ],
)
def test_odd_values_that_get_echoed_still_get_an_answer(client, content):
    response = client.post("/mcp", headers={"Authorization": "Bearer test-token"}, content=content)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32022
