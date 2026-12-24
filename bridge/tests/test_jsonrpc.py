from decimal import Decimal

import pytest

from bridge import jsonrpc


def test_parses_a_request():
    request = jsonrpc.parse(b'{"jsonrpc":"2.0","id":"a","method":"m","params":{"n":1.10,"i":3}}')

    assert request == jsonrpc.Request(id="a", method="m", params={"n": Decimal("1.10"), "i": 3})
    assert isinstance(request.params["n"], Decimal)


def test_params_default_to_empty():
    assert jsonrpc.parse(b'{"jsonrpc":"2.0","id":7,"method":"m"}').params == {}


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"",
        b"\xff\xfe",
        b'{"jsonrpc":"2.0","id":1,"method":"m","params":{"n":NaN}}',
        b'{"jsonrpc":"2.0","id":1,"method":"m","params":{"n":Infinity}}',
        b'{"jsonrpc":"2.0","id":1,"method":"m","params":{"n":-Infinity}}',
        b"[" * 100_000,
        b"9" * 10_000,
    ],
)
def test_rejects_what_is_not_json(body):
    with pytest.raises(jsonrpc.RpcError) as error:
        jsonrpc.parse(body)

    assert (error.value.code, error.value.http_status) == (-32700, 400)


@pytest.mark.parametrize(
    "body",
    [
        b'[{"jsonrpc":"2.0","id":1,"method":"m"}]',
        b'"text"',
        b'{"id":1,"method":"m"}',
        b'{"jsonrpc":"1.0","id":1,"method":"m"}',
        b'{"jsonrpc":"2.0","id":null,"method":"m"}',
        b'{"jsonrpc":"2.0","id":true,"method":"m"}',
        b'{"jsonrpc":"2.0","id":1.5,"method":"m"}',
        b'{"jsonrpc":"2.0","id":1}',
        b'{"jsonrpc":"2.0","id":1,"method":5}',
        b'{"jsonrpc":"2.0","id":1,"method":"m","params":[1]}',
    ],
)
def test_rejects_an_invalid_request(body):
    with pytest.raises(jsonrpc.RpcError) as error:
        jsonrpc.parse(body)

    assert (error.value.code, error.value.http_status) == (-32600, 400)


def test_a_message_without_id_is_a_notification():
    with pytest.raises(jsonrpc.Notification):
        jsonrpc.parse(b'{"jsonrpc":"2.0","method":"notifications/cancelled"}')
