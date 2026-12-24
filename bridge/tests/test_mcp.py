import asyncio
import base64
import json
from decimal import Decimal

import pytest

from bridge.mcp import McpServer, Tool
from conftest import VERSION, encode, make_request

META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"


@pytest.fixture
def server(tools):
    return McpServer(tools)


def send(server, headers, body, agent="demo-agent"):
    raw = body if isinstance(body, bytes) else encode(body)
    return asyncio.run(server.handle(headers, raw, agent))


def assert_error(answer, status, code):
    assert answer[0] == status
    assert answer[1]["error"]["code"] == code
    return answer[1]["error"]


def test_discover_and_tools_list(server):
    status, discover = send(server, *make_request("server/discover"))
    assert status == 200
    status, tools_list = send(server, *make_request("tools/list"))
    assert status == 200

    assert discover["result"]["supportedVersions"] == ["2026-07-28"]
    assert discover["result"]["capabilities"] == {"tools": {}}
    for r in (discover, tools_list):
        assert r["result"]["resultType"] == "complete"
        assert r["result"]["ttlMs"] == 300000
        assert r["result"]["cacheScope"] == "private"
        assert r["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "mcp-erp-bridge"

    listed = tools_list["result"]["tools"]
    assert [tool["name"] for tool in listed] == ["echo", "refuse", "crash"]
    assert set(listed[0]) == {"name", "title", "description", "inputSchema", "outputSchema"}


def test_tool_call(server):
    status, call = send(server, *make_request(request_id="abc"))

    assert status == 200
    assert call["id"] == "abc"
    assert call["result"]["resultType"] == "complete"
    assert call["result"]["isError"] is False
    assert call["result"]["structuredContent"] == {"ok": True}
    assert json.loads(call["result"]["content"][0]["text"]) == {"ok": True}


def test_handler_receives_arguments_and_agent_and_may_return_decimals():
    seen = []

    async def handler(arguments, agent):
        seen.append((arguments, agent))
        return {"quantity": arguments["quantity"], "line": Decimal("10")}

    server = McpServer([Tool("q", "Q", "Q", {"type": "object"}, {"type": "object"}, handler)])

    _, call = send(server, *make_request(name="q", arguments={"quantity": 1.5}), agent="agent-a")

    assert seen == [({"quantity": Decimal("1.5")}, "agent-a")]
    assert call["result"]["structuredContent"] == {"quantity": 1.5, "line": 10}
    assert json.loads(call["result"]["content"][0]["text"]) == {"quantity": 1.5, "line": 10}


def test_unknown_method(server):
    assert_error(send(server, *make_request("resources/list")), 404, -32601)


@pytest.mark.parametrize("header", ["MCP-Protocol-Version", "Mcp-Method", "Mcp-Name"])
def test_missing_header(server, header):
    headers, body = make_request()
    del headers[header]

    assert_error(send(server, headers, body), 400, -32020)


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("MCP-Protocol-Version", "2025-11-25"),
        ("Mcp-Method", "tools/list"),
        ("Mcp-Method", "Tools/Call"),
        ("Mcp-Name", "refuse"),
        ("Mcp-Name", "=?base64?cmVmdXNl?="),
        ("Mcp-Name", "=?base64?not base64!?="),
        ("Mcp-Name", "=?base64?/w==?="),
    ],
)
def test_header_that_differs_from_the_body(server, header, value):
    headers, body = make_request()
    headers[header] = value

    assert_error(send(server, headers, body), 400, -32020)


def test_header_names_are_case_insensitive(server):
    headers, body = make_request()

    status, _ = send(server, {k.lower(): v for k, v in headers.items()}, body)

    assert status == 200


def test_base64_encoded_name(server):
    headers, body = make_request()
    headers["Mcp-Name"] = f"=?base64?{base64.b64encode(b'echo').decode()}?="

    status, call = send(server, headers, body)

    assert status == 200
    assert call["result"]["structuredContent"] == {"ok": True}


def test_unsupported_version(server):
    error = assert_error(send(server, *make_request(version="1900-01-01")), 400, -32022)

    assert error["data"] == {"supported": ["2026-07-28"], "requested": "1900-01-01"}


@pytest.mark.parametrize("key", [META_VERSION, META_CAPABILITIES])
def test_missing_required_meta(server, key):
    headers, body = make_request()
    del body["params"]["_meta"][key]

    assert_error(send(server, headers, body), 400, -32602)


def test_missing_meta(server):
    headers, body = make_request("tools/list")
    del body["params"]["_meta"]

    assert_error(send(server, headers, body), 400, -32602)


@pytest.mark.parametrize(("key", "value"), [("name", 5), ("arguments", [1])])
def test_malformed_call_params(server, key, value):
    headers, body = make_request()
    body["params"][key] = value

    assert_error(send(server, headers, body), 400, -32602)


def test_legacy_initialize(server):
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}

    error = assert_error(send(server, {}, body), 400, -32022)

    assert VERSION in error["message"]
    assert error["data"] == {"supported": [VERSION], "requested": "2025-11-25"}


def test_unknown_tool(server):
    error = assert_error(send(server, *make_request(name="x")), 200, -32602)

    assert error["message"] == "Unknown tool: x"


@pytest.mark.parametrize(
    ("arguments", "field"),
    [({"line": "ten"}, "line"), ({"line": 1.5}, "line"), ({"surprise": 1}, "surprise")],
)
def test_arguments_that_break_the_schema(server, arguments, field):
    status, call = send(server, *make_request(arguments=arguments))

    assert status == 200
    assert call["result"]["isError"] is True
    assert field in call["result"]["content"][0]["text"]
    assert "structuredContent" not in call["result"]


def test_tool_error(server):
    status, call = send(server, *make_request(name="refuse"))

    assert status == 200
    assert call["result"]["resultType"] == "complete"
    assert call["result"]["isError"] is True
    assert call["result"]["content"] == [{"type": "text", "text": "The order is closed"}]


def test_unexpected_exception_reveals_nothing(server, caplog):
    status, answer = send(server, *make_request(name="crash"))

    assert status == 200
    assert answer["error"] == {"code": -32603, "message": "Internal error"}
    assert "RuntimeError" in caplog.text
    assert "hunter2" not in caplog.text


def test_notification(server):
    assert send(server, {}, {"jsonrpc": "2.0", "method": "notifications/cancelled"}) == (202, {})


def test_parse_error_has_no_id(server):
    status, answer = send(server, {}, b"{")

    assert_error((status, answer), 400, -32700)
    assert "id" not in answer


def test_rate_limit_per_agent(tools):
    now = [1000.0]
    server = McpServer(tools, calls_per_minute=60, clock=lambda: now[0])
    for _ in range(60):
        assert send(server, *make_request())[1]["result"]["isError"] is False
    now[0] += 15

    status, limited = send(server, *make_request())

    assert status == 200
    assert limited["result"]["isError"] is True
    assert "45 seconds" in limited["result"]["content"][0]["text"]
    assert send(server, *make_request(), agent="other")[1]["result"]["isError"] is False
    assert send(server, *make_request("tools/list"))[0] == 200
    now[0] += 45
    assert send(server, *make_request())[1]["result"]["isError"] is False


def test_rate_limit_defaults_to_the_configured_one(server):
    for _ in range(60):
        send(server, *make_request())

    assert send(server, *make_request())[1]["result"]["isError"] is True


def test_duplicate_tool_names_are_refused(tools):
    with pytest.raises(ValueError):
        McpServer(tools + tools[:1])


def _returning(value):
    async def handler(arguments, agent):
        return {"value": value}

    return McpServer([Tool("n", "N", "N", {"type": "object"}, {"type": "object"}, handler)])


@pytest.mark.parametrize(
    "value",
    [
        Decimal("1E+100000000"),  # int() of this would block for minutes
        Decimal("Infinity"),
        Decimal("NaN"),
        Decimal("0.1000000000000000000001"),  # a float would round it
        Decimal("1E-400"),  # a float would make it zero
    ],
)
def test_a_returned_number_that_cannot_be_sent_exactly_is_refused(value):
    answer = send(_returning(value), *make_request(name="n"))

    assert_error(answer, 200, -32603)


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (Decimal("100.000"), "100"),
        (Decimal("0.100"), "0.1"),
        (Decimal("123456789.125"), "123456789.125"),
        (Decimal("0E+100000000"), "0"),
    ],
)
def test_returned_decimals_are_exact(value, text):
    _, call = send(_returning(value), *make_request(name="n"))

    assert call["result"]["content"][0]["text"] == f'{{"value": {text}}}'


@pytest.mark.parametrize(
    ("schema", "value"),
    [
        ({"type": "integer"}, 0.2),
        ({"type": "number", "maximum": 0.1}, 0.2),
        ({"type": "array", "items": {"type": "integer"}}, {"a": [0.2]}),
    ],
)
def test_validation_messages_show_plain_numbers(schema, value):
    input_schema = {"type": "object", "properties": {"q": schema}}
    server = McpServer([Tool("n", "N", "N", input_schema, {"type": "object"}, None)])

    _, call = send(server, *make_request(name="n", arguments={"q": value}))

    text = call["result"]["content"][0]["text"]
    assert "0.2" in text
    assert "Decimal" not in text


def test_missing_required_argument():
    input_schema = {"type": "object", "properties": {"line": {"type": "integer"}}, "required": ["line"]}
    server = McpServer([Tool("n", "N", "N", input_schema, {"type": "object"}, None)])

    status, call = send(server, *make_request(name="n"))

    assert status == 200
    assert call["result"]["isError"] is True
    assert "'line' is a required property" in call["result"]["content"][0]["text"]


@pytest.mark.parametrize("method", ["ping", "initialize"])
def test_methods_this_version_does_not_have(server, method):
    assert_error(send(server, *make_request(method)), 404, -32601)
