import json

import pytest

from bridge.mcp import Tool, ToolError

VERSION = "2026-07-28"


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
