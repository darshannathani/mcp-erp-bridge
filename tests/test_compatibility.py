"""The official SDK as a client, and what an agent can and cannot do over the real stack."""

import html

import httpx
from conftest import BRIDGE_URL, history_rows

TOOLS = {
    "find_purchase_orders",
    "get_purchase_order",
    "propose_delivery_date_change",
    "propose_quantity_change",
    "get_change_status",
}


def test_the_official_client_lists_and_calls_all_five_tools(agent, take_line):
    assert agent.client.protocol_version == "2026-07-28"
    assert {tool.name for tool in agent.list_tools()} == TOOLS

    # The client checks every result against the tool's output schema.
    dated, counted = take_line(), take_line()
    found = agent.ok("find_purchase_orders", status="open", limit=50)
    assert dated.order in [order["order_number"] for order in found["orders"]]
    order = agent.ok("get_purchase_order", order_number=dated.order)
    assert dated.line in [line["line"] for line in order["lines"]]
    by_date = agent.ok(
        "propose_delivery_date_change",
        order_number=dated.order,
        line=dated.line,
        new_date=dated.new_date,
        reason="Supplier confirmed a one-week delay",
    )
    by_quantity = agent.ok(
        "propose_quantity_change",
        order_number=counted.order,
        line=counted.line,
        new_quantity=float(counted.quantity) + 1,
        reason="The project needs one more",
    )
    for proposal in (by_date, by_quantity):
        assert agent.status(proposal["change_id"])["state"] == "pending"


def test_a_request_without_a_valid_token_is_refused():
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    for headers in ({}, {"Authorization": "Bearer not-a-token"}):
        response = httpx.post(f"{BRIDGE_URL}/mcp", json=request, headers=headers)
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"


def test_repeating_a_proposal_names_the_existing_change(agent, fresh_line, propose):
    change_id = propose(fresh_line)

    message = agent.refused(
        "propose_delivery_date_change",
        order_number=fresh_line.order,
        line=fresh_line.line,
        new_date=fresh_line.new_date,
        reason="Supplier confirmed a one-week delay",
    )

    assert change_id in message


def test_an_agent_cannot_see_another_agents_change(other_agent, fresh_line, propose):
    change_id = propose(fresh_line)

    assert other_agent.refused("get_change_status", change_id=change_id) == (
        "There is no change with this ID."
    )
    message = other_agent.refused(
        "propose_delivery_date_change",
        order_number=fresh_line.order,
        line=fresh_line.line,
        new_date=fresh_line.new_date,
        reason="Supplier confirmed a one-week delay",
    )
    assert "by another agent" in message and change_id not in message


def test_a_supplier_name_with_umlaut_and_ampersand_arrives_intact(
    agent, approver, take_line, propose
):
    name = "Müller & Söhne Metallbau"
    line = take_line(NAME1=name)
    assert line.supplier_name == name  # as the ERP sends it

    found = agent.ok("find_purchase_orders", supplier="Müller & Söhne")
    assert {order["supplier_name"] for order in found["orders"]} == {name}
    assert agent.ok("get_purchase_order", order_number=line.order)["supplier_name"] == name
    change_id = propose(line)

    assert name in html.unescape(approver.page())
    assert history_rows(line.order, change_id) == []
