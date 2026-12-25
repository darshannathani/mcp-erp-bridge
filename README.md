# MCP-to-ERP bridge

AI agents that work with a company's ERP need to change records, not only read them. Wrapping an old SOAP API as tools is easy. Writing to a system of record safely is not: nobody may write without a person's approval, a lost reply must not cause a second write, and a stale preview must not overwrite someone else's edit.

This repository is a working demo of that. It is an MCP server in front of a stand-in ERP: agents propose changes to purchase orders, a person approves each one, and a worker writes it at most once.

## Three moments

| Moment | What happens | End |
|---|---|---|
| `normal` | The agent proposes a new delivery date and a person approves it. | saved, 1 history row |
| `lost-reply` | The ERP saves, but its reply is cut. The bridge reads the ERP's change history instead of sending again. | saved, 1 history row |
| `conflict` | Another user edits the order after the preview. The approval does not overwrite it. | conflict, 0 history rows |

This is what `docker compose run --rm demo lost-reply --auto-approve` printed:

```text
The ERP saves, but its reply is lost. No double write.

1. The agent picks an order line
   Order 4500004719, line 30
   Aluminium profile 40 x 40, from Kestrel Fasteners

2. The agent proposes a new delivery date
   Delivery date: 2027-01-02 now, 2027-01-09 proposed
   Reason given: Supplier confirmed a one-week delay
   Change f06b6532-5ab1-40ce-b6fa-85d2d3878ea9 is pending.
   Nothing has been written: there is no tool that approves.

3. The network is set to lose the ERP's reply
   The ERP will get the write. Its answer will never arrive.

4. A person approves
   demo-approver approved it on the approval page.
   (--auto-approve: the demo logged in as that person.)

5. The ERP saves, but the bridge hears nothing
   The ERP has the change already.
   The bridge still says: saving
   A simple retry would now write it a second time.

6. The bridge looks before it sends again
   state: saving
   state: saved
   (finished after another 11 seconds)
   The bridge reports: The bridge had no record of the ERP's confirmation,
   but the ERP's change history shows that the change was written.

7. What the ERP holds now
   Delivery date before: 2027-01-02
   Delivery date now:    2027-01-09
   ERP history rows for this change: 1
     line 30: EINDT 20270102 -> 20270109, by user BRIDGE

(The network fault is removed.)

Result: saved, 1 history row.
```

## Quick start

You need Docker with Compose, and ports 8080, 8090 and 6274 free on your machine.

```
cp .env.example .env
docker compose up -d --wait
docker compose run --rm demo normal --auto-approve
docker compose run --rm demo lost-reply --auto-approve
docker compose run --rm demo conflict --auto-approve
```

`--auto-approve` makes the demo log in to the approval page and approve, as a person would. Leave it out to decide yourself: the demo prints the address, http://127.0.0.1:8090, and waits for up to 5 minutes. The user name is `APPROVAL_USER` and the password `APPROVAL_PASSWORD` in `.env`.

The first start downloads the images and builds our own, including the demo's on its first run. The finished images take about 5 GB of disk. Measured on one Windows 11 machine with Docker (22 CPUs, 16 GB for Docker):

- Building the ERP image from nothing took about 13 minutes, nearly all of it Maven downloads. It depends on your connection. If a download fails, run the command again.
- With the images built, the stack was up and healthy in about 1 minute.
- The containers used up to 3.2 GB of memory while starting and about 2.7 GB afterwards, most of it the Oracle database.

To stop: `docker compose down`. To also delete the data: `docker compose down -v`.

If a port is taken, set `BRIDGE_PORT`, `APPROVAL_PORT` or `INSPECTOR_PORT` in `.env`.

### Call the tools by hand

The stack includes the [MCP Inspector](https://github.com/modelcontextprotocol/inspector) at http://127.0.0.1:6274.

1. **Add Servers**, then **Add manually**. Server ID: `erp-bridge`. Transport: `streamable-http`. URL: `http://bridge:8080/mcp`. **Add**.
2. On the new server, open **Settings**. Set **Protocol Era** to **Modern (2026-07-28)**.
3. Under **Custom Headers**, add `Authorization` with the value `Bearer demo-only-agent-token`. The token is the part after the colon in `AGENT_TOKENS` in `.env`. Close the settings.
4. Switch the server on and open **Tools**.

| Tool | Does |
|---|---|
| `find_purchase_orders` | Search orders by supplier, status and delivery date |
| `get_purchase_order` | Read one order, for example `4500004711` |
| `propose_delivery_date_change` | Propose a new date for an order line |
| `propose_quantity_change` | Propose a new quantity for an order line |
| `get_change_status` | Where a proposal stands |

The Inspector keeps the server only until its container is recreated.

## How it stays safe

**There is no tool that approves.** An agent has five tools: two read, two propose, one asks for a status. A proposal writes nothing to the ERP. It waits 30 minutes for a person and then expires.

**Approval happens outside the agent.** The approval page is a separate service with its own login. It holds no agent token and no ERP password. The bridge holds no approval login, and its database user cannot approve: the database itself refuses. The two services share no Docker network. Docker may still let either one reach the other's published port, as any program on your machine can, so the boundary between them is these credentials. All of this holds only if the agent cannot read `.env` or the approval password (see [Known limits](#known-limits)).

**The person sees what will be written.** The page shows the value at the preview, which can be up to 30 minutes old, and the value after. Exactly that new value is sent.

**Check before resend.** The ERP does not reject a repeated reference, so a plain retry writes twice. Every write carries the change ID. When the bridge gets no usable reply, it opens a new session, locks the order and looks for that ID in the ERP's change history. If it is there, the change is saved. Only if it is not there, the bridge sends once more, after checking the order and the rules again. It never resends without a completed check. If the second send does not get through either, or the bridge cannot find out within 10 minutes, the change ends as `needs_attention`. A restart during a save leads to the same check.

**Conflict detection.** Each order has a change counter. Under the order's lock, the bridge compares it with the counter in the preview. If the order changed after the preview, nothing is written. The counter belongs to the order, not to the line, and the bridge's own saves raise it too: of two proposals made on one order, the second one saved ends in `conflict`, even if it is for another line.

**Rules, checked twice.** The order must not be closed (open or partly received), the line not fully received, and a reason given. A new date must be today or later and at most 365 days ahead. A new quantity must be within 50% of the current one and not below what was received. The limits are in [`limits.toml`](bridge/src/bridge/limits.toml). They are checked when proposed and again before saving.

**Audit log.** Tool calls, ERP calls, decisions and the worker's steps are logged in PostgreSQL, with passwords and session IDs removed. Neither service can change or delete a row. A decision, and each later change of a proposal's state, is written together with its row. The rows of tool calls and ERP calls are written separately and can be missing, and calls the protocol layer refuses are not logged at all (see [Known limits](#known-limits)).

## Architecture

```mermaid
flowchart TB
    agent["AI agent<br/>(any MCP client)"]
    person["Person<br/>(web browser)"]
    inspector["inspector<br/>127.0.0.1:6274"]
    bridge["bridge<br/>127.0.0.1:8080<br/>MCP server + save worker"]
    approval["approval<br/>127.0.0.1:8090<br/>approval page"]
    store[("store<br/>PostgreSQL")]
    faults["faults<br/>Toxiproxy"]
    erp["erp<br/>stand-in SOAP ERP"]
    erpdb[("erp-db<br/>Oracle Database Free")]

    agent -->|"MCP over HTTP"| bridge
    inspector -->|"agents network"| bridge
    person --> approval
    bridge -->|"bridge_data network"| store
    approval -->|"approval_data network"| store
    bridge -->|"erp_front network"| faults
    faults -->|"erp_back network"| erp
    erp -->|"erp_back network"| erpdb
```

| Service | What it is |
|---|---|
| `bridge` | Python. MCP written by hand (no MCP SDK), rules, SOAP client, one save worker |
| `approval` | Python. Server-rendered page; it only records a decision in `store` |
| `store` | PostgreSQL: proposed changes and the audit log |
| `faults` | Toxiproxy, the only way from the bridge to the ERP, so that a reply can be lost |
| `erp`, `erp-db` | The stand-in ERP (Java, Spring Web Services) and its database |
| `inspector` | A ready-made MCP client for trying the tools |

The `demo` container is not in the picture and not part of the system. It runs only on request. It plays the agent, the person, another ERP user and the network fault, so it holds their passwords and joins the `agents`, `approval_front`, `erp_front` and `erp_back` networks.

The bridge and the approval page cannot reach the ERP or its database directly.

## What is fake

**The ERP is a stand-in, written for this demo. Nothing here was tested on a real SAP or Oracle ERP.** Oracle Database Free is only the stand-in's database.

The stand-in imitates how an old ERP feels: SOAP 1.1 with a WSDL, SAP-style field names such as `EBELN` and `EINDT`, order locks, business errors returned with HTTP 200, and no protection against a repeated write. Its suppliers, orders and users are invented. Delivery dates are set relative to the day of the first start.

## Known limits

- Only MCP protocol `2026-07-28`. Clients that speak only an older version are refused.
- It has been tried with the MCP Inspector and the official Python SDK only, not yet with an everyday MCP client such as a chat or coding assistant.
- One approver login. There is no user management and no second approver.
- Approval is separate from the agent only if the agent cannot read `.env` or the approval password. An agent with shell or file access on the same machine can read it (copied from `.env.example`, it is also public), log in to the approval page and approve its own proposal.
- The passwords and tokens in `.env.example` are demo values. Do not use them anywhere else.
- Plain HTTP, published on 127.0.0.1 only. Do not expose these ports.
- The images are pinned by multi-platform digest, each for both `linux/amd64` and `linux/arm64`. Everything here was run on `amd64` only.
- Anyone who can open http://127.0.0.1:6274 on your machine can use the Inspector: its page carries its own access token.
- The `erp` and `bridge` services run as single instances. A second bridge would be a second save worker.
- After the bridge is killed during a save, the change may take about 5 minutes to settle: the ERP keeps the dead session's lock until it expires.
- Changes are saved one at a time. An order locked by someone else can hold up other saves for up to a minute; then that change fails and nothing is written.
- `needs_attention` means a person must check the ERP. Nothing sends an alert. The approval page shows it in its list of recent changes, which holds only the 20 newest, so it drops off the page after 20 newer ones.
- Calls the protocol layer refuses (bad token, unknown tool, arguments that do not fit the schema, rate limit of 60 tool calls a minute per agent) are not in the audit log.
- The audit log can miss a row. If the database fails or is too slow at that moment, or the bridge is stopped or killed, an ERP call can be made without a row for it. A stored proposal can also lack the row of the tool call that made it.
- "Today" in the date rule is the date in UTC. East of UTC, yesterday's date is still accepted in the first hours of the day. West of UTC, today's date is refused in the last hours.
- While changes are waiting, the approval page does not refresh by itself. It has a link for that.
- Only delivery dates and quantities of existing lines can be changed. Nothing is created or deleted.

## Run the tests

The tests need Docker. They were run with Python 3.12; the Java tests need JDK 21 and Maven.

```
python -m venv .venv
. .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e "bridge[test]" -e "approval[test]" ./tests

pytest bridge/tests           # about 3 minutes
pytest approval/tests         # about 20 seconds
mvn -f erp/pom.xml test       # about 35 seconds, once Maven has the dependencies
```

The whole-system tests run against the stack. They need the `.env` from the quick start, and `compose.test.yaml` also publishes ports 8082 (the ERP) and 8474 (the fault proxy) on 127.0.0.1, so those must be free too:

```
docker compose -f compose.yaml -f compose.test.yaml up -d --build --wait
pytest tests                  # about 13 minutes
docker compose down -v
```

After each of them, the ERP's change history is checked: an approved change appears at most once, an unapproved one never.

The Python packages in the images are pinned in the `constraints.txt` of `bridge`, `approval` and `demo`. The first lines of each say how to refresh it.

## License

[MIT](LICENSE)
