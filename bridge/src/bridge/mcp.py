"""The MCP methods of protocol version 2026-07-28, tools only.

The protocol is stateless: every request is checked and answered on its own.
"""

import base64
import json
import logging
import math
import re
import time
import traceback
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match

from bridge import jsonrpc
from bridge.config import load_limits
from bridge.jsonrpc import RpcError

PROTOCOL_VERSION = "2026-07-28"
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022

_SERVER_INFO = {"name": "mcp-erp-bridge", "version": "0.1.0"}
_CACHE_HINTS = {"ttlMs": 300_000, "cacheScope": "private"}
_META_VERSION = "io.modelcontextprotocol/protocolVersion"
_META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
# How a Decimal shows up in a jsonschema message.
_DECIMAL_REPR = re.compile(r"Decimal\('([^']*)'\)")
# A tool result never needs a longer number, and int() of a huge one takes minutes.
_MAX_INTEGER_DIGITS = 100

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    input_schema: dict
    output_schema: dict
    handler: Callable[[dict, str], Awaitable[dict]]  # (arguments, agent name)


class ToolError(Exception):
    """A failure the agent should read and can act on."""


class McpServer:
    def __init__(
        self,
        tools: list[Tool],
        calls_per_minute: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._tools = {tool.name: tool for tool in tools}
        if len(self._tools) != len(tools):
            raise ValueError("Tool names must be unique")
        self._validators = {}
        for tool in tools:
            Draft202012Validator.check_schema(tool.input_schema)
            self._validators[tool.name] = Draft202012Validator(tool.input_schema)
        self._calls_per_minute = calls_per_minute or load_limits().tool_calls_per_minute
        self._clock = clock
        self._calls: defaultdict[str, deque[float]] = defaultdict(deque)

    async def handle(self, headers: Mapping[str, str], body: bytes, agent: str) -> tuple[int, dict]:
        """Answer one POSTed message with an HTTP status and a JSON object."""
        request = None
        try:
            request = jsonrpc.parse(body)
            result = await self._dispatch({k.lower(): v for k, v in headers.items()}, request, agent)
        except jsonrpc.Notification:
            return 202, {}
        except RpcError as error:
            return _error(request, error)
        except Exception as exception:
            # The message and the source lines of a traceback may hold a secret,
            # so only the type and the code locations are logged.
            frames = traceback.extract_tb(exception.__traceback__)
            log.error(
                "Request %s failed with %s at %s",
                request.method if request else "?",
                type(exception).__name__,
                " > ".join(f"{f.filename}:{f.lineno} {f.name}" for f in frames),
            )
            return _error(request, RpcError(jsonrpc.INTERNAL_ERROR, "Internal error", 200))
        result = {
            "resultType": "complete",
            **result,
            "_meta": {"io.modelcontextprotocol/serverInfo": _SERVER_INFO},
        }
        return 200, {"jsonrpc": "2.0", "id": request.id, "result": result}

    async def _dispatch(self, headers: dict, request: jsonrpc.Request, agent: str) -> dict:
        _check_envelope(headers, request)
        match request.method:
            case "server/discover":
                return {
                    "supportedVersions": [PROTOCOL_VERSION],
                    "capabilities": {"tools": {}},
                    **_CACHE_HINTS,
                }
            case "tools/list":
                return {"tools": [_describe(t) for t in self._tools.values()], **_CACHE_HINTS}
            case "tools/call":
                return await self._call(request.params, agent)
        raise RpcError(jsonrpc.METHOD_NOT_FOUND, "Method not found", 404)

    async def _call(self, params: dict, agent: str) -> dict:
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise RpcError(jsonrpc.INVALID_PARAMS, "arguments must be an object", 400)
        wait = self._seconds_until_allowed(agent)
        if wait:
            return _failed(f"Too many tool calls. Try again in {wait} seconds.")
        tool = self._tools.get(params["name"])
        if tool is None:
            raise RpcError(jsonrpc.INVALID_PARAMS, f"Unknown tool: {params['name']}", 200)
        problem = best_match(self._validators[tool.name].iter_errors(arguments))
        if problem:
            where = ".".join(["arguments", *map(str, problem.absolute_path)])
            return _failed(f"Invalid {where}: {_DECIMAL_REPR.sub(r'\1', problem.message)}")
        try:
            content = await tool.handler(arguments, agent)
        except ToolError as error:
            return _failed(str(error))
        text = json.dumps(content, default=_plain_number, allow_nan=False)
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": json.loads(text),
            "isError": False,
        }

    def _seconds_until_allowed(self, agent: str) -> int:
        """Count a call in the last minute's window, or say how long to wait."""
        now = self._clock()
        calls = self._calls[agent]
        while calls and calls[0] <= now - 60:
            calls.popleft()
        if len(calls) >= self._calls_per_minute:
            return math.ceil(calls[0] + 60 - now)
        calls.append(now)
        return 0


def _check_envelope(headers: dict, request: jsonrpc.Request) -> None:
    """Check the headers and _meta that every request must carry."""
    method, params = request.method, request.params
    version = headers.get("mcp-protocol-version")

    # A client from before 2026-07-28 opens with initialize and can only show
    # its user the message, so name the version there.
    if method == "initialize" and version != PROTOCOL_VERSION:
        raise _unsupported_version(params.get("protocolVersion"))

    required = ["MCP-Protocol-Version", "Mcp-Method"]
    if method == "tools/call":
        required.append("Mcp-Name")
    for header in required:
        if header.lower() not in headers:
            raise _mismatch(f"the {header} header is missing")

    meta = params.get("_meta")
    if (
        not isinstance(meta, dict)
        or not isinstance(meta.get(_META_VERSION), str)
        or not isinstance(meta.get(_META_CAPABILITIES), dict)
    ):
        raise RpcError(
            jsonrpc.INVALID_PARAMS,
            f"_meta must hold {_META_VERSION} and {_META_CAPABILITIES}",
            400,
        )

    if version != meta[_META_VERSION]:
        raise _mismatch("MCP-Protocol-Version differs from the body")
    if headers["mcp-method"] != method:
        raise _mismatch("Mcp-Method differs from the body")
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str):
            raise RpcError(jsonrpc.INVALID_PARAMS, "name must be a string", 400)
        if _decode_header(headers["mcp-name"]) != name:
            raise _mismatch("Mcp-Name differs from the body")

    if version != PROTOCOL_VERSION:
        raise _unsupported_version(version)


def _decode_header(value: str) -> str | None:
    """Undo the =?base64?...?= wrapping. None means the value is malformed."""
    if not value.isascii():
        return None
    if not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    try:
        return base64.b64decode(value[len("=?base64?") : -len("?=")], validate=True).decode()
    except ValueError:
        return None


def _mismatch(reason: str) -> RpcError:
    return RpcError(HEADER_MISMATCH, f"Header mismatch: {reason}", 400)


def _unsupported_version(requested: object) -> RpcError:
    requested = requested if isinstance(requested, str) else None
    return RpcError(
        UNSUPPORTED_PROTOCOL_VERSION,
        f"Unsupported protocol version. This server speaks {PROTOCOL_VERSION}",
        400,
        {"supported": [PROTOCOL_VERSION], "requested": requested},
    )


def _describe(tool: Tool) -> dict:
    return {
        "name": tool.name,
        "title": tool.title,
        "description": tool.description,
        "inputSchema": tool.input_schema,
        "outputSchema": tool.output_schema,
    }


def _failed(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _plain_number(value: object) -> int | float:
    """A Decimal as the JSON number with exactly its value. Refused if there is none."""
    if not isinstance(value, Decimal):
        raise TypeError(f"{type(value).__name__} is not JSON serializable")
    # The size is checked before anything is computed with the value.
    if value.is_finite() and not (value and value.adjusted() >= _MAX_INTEGER_DIGITS):
        if value == value.to_integral_value():
            return int(value)
        # A float is written as its shortest repr, so this tests what will be sent.
        number = float(value)
        if Decimal(repr(number)) == value:
            return number
    raise ValueError("A tool returned a number that can't be sent exactly")


def _error(request: jsonrpc.Request | None, error: RpcError) -> tuple[int, dict]:
    response: dict = {"jsonrpc": "2.0"}
    if request:
        response["id"] = request.id
    response["error"] = {"code": error.code, "message": error.message}
    if error.data is not None:
        response["error"]["data"] = error.data
    return error.http_status, response
