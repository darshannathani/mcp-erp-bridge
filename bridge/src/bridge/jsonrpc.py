"""JSON-RPC 2.0 messages as MCP restricts them."""

import json
from dataclasses import dataclass
from decimal import Decimal

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


@dataclass
class Request:
    id: str | int
    method: str
    params: dict


class RpcError(Exception):
    def __init__(self, code: int, message: str, http_status: int, data: object = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.data = data


class Notification(Exception):
    """Raised by parse for a message without an id: accept it and do not answer."""


def _reject_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def parse(body: bytes) -> Request:
    try:
        # Fractions become Decimal so that no quantity is ever rounded; whole
        # numbers stay int, which is just as exact.
        message = json.loads(body.decode(), parse_float=Decimal, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise RpcError(PARSE_ERROR, "Parse error", 400) from None

    invalid = RpcError(INVALID_REQUEST, "Invalid request", 400)
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        raise invalid
    method = message.get("method")
    params = message.get("params", {})
    if not isinstance(method, str) or not isinstance(params, dict):
        raise invalid
    if "id" not in message:
        raise Notification
    # type() rather than isinstance(): true and false are not ids.
    if type(message["id"]) not in (str, int):
        raise invalid
    return Request(message["id"], method, params)
