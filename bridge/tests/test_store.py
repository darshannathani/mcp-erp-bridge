"""The store against a real PostgreSQL, set up by the scripts in store/."""

import asyncio
import time
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import psycopg
import pytest

from bridge.config import Settings, load_limits
from bridge.erp import ErpClient, ErpUnavailable
from bridge.store import (
    LineBusy,
    Store,
    StoreOutcomeUnknown,
    StoreUnavailable,
    acting_as,
    erp_audit,
)
from conftest import lossy, query, run
from test_app import ENVIRONMENT

HALF_HOUR = timedelta(minutes=30)


@pytest.fixture
def store(db):
    return Store(db["bridge_app"], secrets=["agent-token", "erp-secret"])


def proposal(**changes):
    return {
        "order_number": "4500004711",
        "line": 10,
        "kind": "quantity",
        "before": "100",
        "after": "120",
        "change_counter": 3,
        "reason": "Supplier can deliver more",
        "agent": "demo-agent",
        "description": "M8 steel bolts",
        "supplier_name": "Nordwind Metall",
        "unit": "PC",
        "lifetime": HALF_HOUR,
    } | changes


def create(store, **changes):
    return run(store.create_change(**proposal(**changes)))


def decide(db, change_id, decision="approved", who="maria"):
    return query(db["approval_app"], "SELECT decide_change(%s, %s, %s)", change_id, decision, who)[0][0]


def audit_rows(db):
    return query(
        db["postgres"],
        "SELECT actor_kind, actor, action, change_id, request, result FROM audit_log ORDER BY id",
    )


def test_a_new_change_is_pending_and_can_be_read_back(store):
    change = create(store)

    assert change.state == "pending"
    assert (change.order_number, change.line, change.kind) == ("4500004711", 10, "quantity")
    assert (change.before, change.after, change.change_counter) == ("100", "120", 3)
    assert (change.description, change.supplier_name, change.unit) == ("M8 steel bolts", "Nordwind Metall", "PC")
    assert change.expires_at - change.created_at == HALF_HOUR
    assert change.expires_at.tzinfo is not None
    assert change.decided_by is change.decided_at is change.finished_at is change.detail is None
    assert (change.resend_count, change.checking_since) == (0, None)
    assert run(store.get_change(change.id)) == change
    assert run(store.get_change(uuid.uuid4())) is None


def test_two_proposals_for_one_line_at_once(store):
    async def both():
        return await asyncio.gather(
            store.create_change(**proposal()),
            store.create_change(**proposal(after="130", agent="second")),
            return_exceptions=True,
        )

    for _ in range(5):
        results = run(both())
        [busy] = [r for r in results if isinstance(r, LineBusy)]
        [created] = [r for r in results if not isinstance(r, Exception)]
        assert busy.change_id == created.id
        run(store.move(created.id, "pending", "expired"))


def test_another_line_is_not_busy(store):
    create(store)

    assert create(store, line=20).line == 20
    assert create(store, order_number="4500004712").line == 10


@pytest.mark.parametrize("state", ["pending", "approved", "saving", "checking"])
def test_an_unfinished_change_blocks_its_line(db, store, state):
    change = create(store)
    reach(db, store, change.id, state)

    with pytest.raises(LineBusy) as busy:
        create(store, kind="delivery_date", before="2027-01-08", after="2027-01-15")

    assert busy.value.change_id == change.id


def test_an_expired_pending_change_no_longer_blocks_its_line(db, store):
    old = create(store, lifetime=timedelta(0))

    new = create(store)

    assert new.state == "pending"
    old = run(store.get_change(old.id))
    assert old.state == "expired"
    assert old.finished_at is not None
    [(kind, actor, action, change_id, request, result)] = audit_rows(db)
    assert (kind, actor, action, change_id) == ("worker", "bridge", "change_state", old.id)
    assert (request, result["state"]) == ({"from": "pending"}, "expired")


def test_expire_old(store):
    old = create(store, lifetime=timedelta(0))
    fresh = create(store, line=20)

    assert run(store.expire_old()) == 1
    assert run(store.expire_old()) == 0
    assert run(store.get_change(old.id)).state == "expired"
    assert run(store.get_change(fresh.id)).state == "pending"


def reach(db, store, change_id, state):
    """Bring a pending change to a state by the allowed moves."""
    if state == "pending":
        return
    if state == "expired":
        assert run(store.move(change_id, "pending", "expired"))
        return
    assert decide(db, change_id, "rejected" if state == "rejected" else "approved")
    path = {
        "saving": ["saving"],
        "checking": ["saving", "checking"],
        "saved": ["saving", "saved"],
        "conflict": ["saving", "conflict"],
        "failed": ["saving", "failed"],
        "needs_attention": ["saving", "checking", "needs_attention"],
    }.get(state, [])
    current = "approved"
    for step in path:
        assert run(store.move(change_id, current, step))
        current = step


@pytest.mark.parametrize(("decision", "finished"), [("approved", False), ("rejected", True)])
def test_decide_change(db, store, decision, finished):
    change = create(store)

    assert decide(db, change.id, decision) is True

    decided = run(store.get_change(change.id))
    assert (decided.state, decided.decided_by) == (decision, "maria")
    assert decided.decided_at is not None
    assert (decided.finished_at is not None) == finished
    assert audit_rows(db) == [
        ("person", "maria", "decide_change", change.id, {"decision": decision}, {"state": decision})
    ]


def test_decide_change_refuses_an_expired_change(db, store):
    change = create(store, lifetime=timedelta(0))

    assert decide(db, change.id) is False

    assert run(store.get_change(change.id)).state == "pending"
    assert audit_rows(db) == []


@pytest.mark.parametrize("first", ["approved", "rejected"])
def test_decide_change_refuses_a_second_decision(db, store, first):
    change = create(store)
    decide(db, change.id, first)

    assert decide(db, change.id, "approved") is False
    assert decide(db, change.id, "rejected") is False
    assert decide(db, uuid.uuid4()) is False
    assert run(store.get_change(change.id)).state == first
    assert len(audit_rows(db)) == 1


@pytest.mark.parametrize(("decision", "who"), [("saved", "maria"), (None, "maria"), ("approved", " "), ("approved", None)])
def test_decide_change_wants_a_decision_and_a_name(db, store, decision, who):
    change = create(store)

    with pytest.raises(psycopg.Error):
        decide(db, change.id, decision, who)

    assert run(store.get_change(change.id)).state == "pending"


def test_move_wants_the_expected_state(db, store):
    change = create(store)
    decide(db, change.id)

    assert run(store.move(change.id, "saving", "saved")) is False
    assert run(store.move(uuid.uuid4(), "approved", "saving")) is False
    assert run(store.get_change(change.id)).state == "approved"


def test_move_sets_progress_fields_and_finishing_time(db, store):
    change = create(store)
    reach(db, store, change.id, "saving")
    since = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)

    assert run(store.move(change.id, "saving", "checking", checking_since=since, detail="Reply lost"))
    checking = run(store.get_change(change.id))
    assert (checking.checking_since, checking.detail, checking.finished_at) == (since, "Reply lost", None)
    assert run(store.move(change.id, "checking", "saving", resend_count=1, detail=None))
    again = run(store.get_change(change.id))
    assert (again.resend_count, again.detail) == (1, None)
    assert run(store.move(change.id, "saving", "saved"))
    assert run(store.get_change(change.id)).finished_at is not None


@pytest.mark.parametrize("field", ["after", "decided_by", "expires_at", "state", "finished_at"])
def test_move_changes_progress_fields_only(store, field):
    change = create(store)

    with pytest.raises(ValueError):
        run(store.move(change.id, "pending", "expired", **{field: "x"}))


def test_a_late_move_of_an_earlier_attempt_does_nothing(db, store):
    change = create(store)
    reach(db, store, change.id, "checking")
    assert run(store.move(change.id, "checking", "saving", if_resend_count=0, resend_count=1))

    # Sent before the resend, but the store only gets to it now.
    assert run(store.move(change.id, "saving", "failed", if_resend_count=0)) is False

    assert run(store.get_change(change.id)).state == "saving"
    assert run(store.move(change.id, "saving", "saved", if_resend_count=1))


def test_the_workers_moves_are_audited_with_the_move_itself(db, store):
    old, change = create(store, line=20, lifetime=timedelta(0)), create(store)
    decide(db, change.id)
    run(store.expire_old())
    run(store.claim_approved())
    run(store.recover_interrupted())
    run(store.move(change.id, "checking", "saving", resend_count=1))
    assert run(store.move(change.id, "checking", "saved")) is False
    run(store.move(change.id, "saving", "failed", detail="Nothing was written."))

    rows = [row for row in audit_rows(db) if row[0] == "worker"]
    assert {row[:3] for row in rows} == {("worker", "bridge", "change_state")}
    assert [(row[3], row[4]["from"], row[5]["state"]) for row in rows] == [
        (old.id, "pending", "expired"),
        (change.id, "approved", "saving"),
        (change.id, "saving", "checking"),
        (change.id, "checking", "saving"),
        (change.id, "saving", "failed"),
    ]
    assert rows[-1][5] == {"state": "failed", "detail": "Nothing was written.", "resend_count": 1}


@pytest.mark.parametrize("to_state", ["saved", "conflict", "failed", "needs_attention"])
def test_checking_can_end_in(db, store, to_state):
    change = create(store)
    reach(db, store, change.id, "checking")

    assert run(store.move(change.id, "checking", to_state))


def test_claim_approved_takes_the_oldest_decision(db, store):
    assert run(store.claim_approved()) is None
    first, second = create(store), create(store, line=20)
    create(store, line=30)
    decide(db, second.id)
    decide(db, first.id)

    claimed = run(store.claim_approved())

    assert (claimed.id, claimed.state) == (second.id, "saving")
    assert run(store.claim_approved()).id == first.id
    assert run(store.claim_approved()) is None


def test_recover_interrupted_and_list_checking(db, store):
    saving, pending = create(store), create(store, line=20)
    reach(db, store, saving.id, "saving")

    assert run(store.recover_interrupted()) == 1
    assert run(store.recover_interrupted()) == 0

    [checking] = run(store.list_checking())
    assert (checking.id, checking.state) == (saving.id, "checking")
    assert checking.checking_since is not None
    assert run(store.get_change(pending.id)).state == "pending"


# What the database itself refuses, whatever the bridge's code does.


def refused(url, sql, *params):
    with pytest.raises(psycopg.Error) as error:
        query(url, sql, *params)
    return error.value


@pytest.mark.parametrize("state", ["approved", "rejected", "saving", "saved", "expired"])
def test_the_bridge_cannot_insert_a_change_that_is_not_pending(db, state):
    refused(
        db["bridge_app"],
        "INSERT INTO changes (order_number, line, kind, before, after, change_counter, reason,"
        " agent, description, supplier_name, unit, expires_at, state)"
        " VALUES ('4500004711', 10, 'quantity', '100', '120', 3, 'r', 'a', 'd', 's', 'PC', now(), %s)",
        state,
    )

    assert query(db["postgres"], "SELECT count(*) FROM changes") == [(0,)]


@pytest.mark.parametrize("column", ["decided_by", "decided_at", "finished_at"])
def test_the_bridge_cannot_insert_a_decided_change(db, column):
    value = "maria" if column == "decided_by" else datetime.now(UTC)
    refused(
        db["bridge_app"],
        "INSERT INTO changes (order_number, line, kind, before, after, change_counter, reason,"
        f" agent, description, supplier_name, unit, expires_at, {column})"
        " VALUES ('4500004711', 10, 'quantity', '100', '120', 3, 'r', 'a', 'd', 's', 'PC', now(), %s)",
        value,
    )


@pytest.mark.parametrize(
    ("state", "target"),
    [
        (state, target)
        for state in ("pending", "approved", "saving", "checking")
        for target in ("approved", "rejected")
        if state != target
    ],
)
def test_the_bridge_can_never_approve_or_reject(db, store, state, target):
    change = create(store)
    reach(db, store, change.id, state)

    refused(db["bridge_app"], "UPDATE changes SET state = %s WHERE id = %s", target, change.id)

    assert run(store.get_change(change.id)).state == state


@pytest.mark.parametrize(
    "state", ["saved", "rejected", "expired", "conflict", "failed", "needs_attention"]
)
def test_the_bridge_cannot_touch_a_finished_change(db, store, state):
    change = create(store)
    reach(db, store, change.id, state)
    before = run(store.get_change(change.id))

    for target in ("pending", "approved", "saving", "checking"):
        refused(db["bridge_app"], "UPDATE changes SET state = %s WHERE id = %s", target, change.id)
    refused(db["bridge_app"], "UPDATE changes SET detail = 'x' WHERE id = %s", change.id)

    assert run(store.get_change(change.id)) == before


@pytest.mark.parametrize(
    ("state", "target"),
    [
        ("pending", "saving"),
        ("pending", "saved"),
        ("approved", "pending"),
        ("approved", "saved"),
        ("saving", "approved"),
        ("saving", "needs_attention"),
        ("checking", "expired"),
    ],
)
def test_only_the_moves_of_a_changes_life_are_possible(db, store, state, target):
    change = create(store)
    reach(db, store, change.id, state)

    refused(db["bridge_app"], "UPDATE changes SET state = %s WHERE id = %s", target, change.id)


@pytest.mark.parametrize(
    "column",
    [
        "id", "order_number", "line", "kind", "before", "after", "change_counter", "reason", "agent",
        "description", "supplier_name", "unit", "created_at", "expires_at", "decided_by", "decided_at",
    ],
)
def test_the_bridge_can_update_progress_columns_only(db, store, column):
    create(store)

    error = refused(db["bridge_app"], f"UPDATE changes SET {column} = {column}")

    assert isinstance(error, psycopg.errors.InsufficientPrivilege)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT decide_change(gen_random_uuid(), 'approved', 'agent')",
        "DELETE FROM changes",
        "TRUNCATE changes",
        "ALTER TABLE changes DISABLE TRIGGER ALL",
        "SET session_replication_role = replica",
    ],
)
def test_the_bridge_has_no_way_around(db, sql):
    error = refused(db["bridge_app"], sql)

    assert isinstance(error, psycopg.errors.InsufficientPrivilege)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE changes SET state = 'approved'",
        "DELETE FROM changes",
        "INSERT INTO changes DEFAULT VALUES",
        "INSERT INTO audit_log (actor_kind, actor, action) VALUES ('person', 'x', 'y')",
        "SELECT * FROM audit_log",
    ],
)
def test_the_approval_page_can_only_read_changes_and_decide(db, sql):
    error = refused(db["approval_app"], sql)

    assert isinstance(error, psycopg.errors.InsufficientPrivilege)


@pytest.mark.parametrize("user", ["bridge_app", "approval_app"])
@pytest.mark.parametrize(
    "sql", ["UPDATE audit_log SET actor = 'x'", "DELETE FROM audit_log", "TRUNCATE audit_log"]
)
def test_nobody_can_alter_the_audit_log(db, user, sql):
    error = refused(db[user], sql)

    assert isinstance(error, psycopg.errors.InsufficientPrivilege)


def test_the_bridge_cannot_date_its_audit_rows(db):
    refused(
        db["bridge_app"],
        "INSERT INTO audit_log (at, actor_kind, actor, action) VALUES (now(), 'agent', 'x', 'y')",
    )


# Audit


def test_audit_removes_secrets(db, store):
    run(
        store.audit(
            "agent",
            "demo-agent",
            "some_tool",
            request={
                "PASSWORD": "hunter2",
                "nested": [{"SESSION_ID": "s-1", "Authorization": "Bearer x", "authorization": "y"}],
                "reason": "the token is agent-token and erp-secret\x00",
                "agent-token": Decimal("1.50"),
                "date": date(2027, 1, 15),
            },
            result={"error": "bridge_app used test-bridge"},
        )
    )

    [(kind, actor, action, change_id, request, result)] = audit_rows(db)
    assert (kind, actor, action, change_id) == ("agent", "demo-agent", "some_tool", None)
    assert request == {
        "PASSWORD": "[removed]",
        "nested": [{"SESSION_ID": "[removed]", "Authorization": "[removed]", "authorization": "[removed]"}],
        "reason": "the token is [removed] and [removed]\ufffd",
        "[removed]": "1.50",
        "date": "2027-01-15",
    }
    assert result == {"error": "bridge_app used [removed]"}


def test_secrets_come_from_the_settings(db):
    environment = ENVIRONMENT | {"DATABASE_URL": db["bridge_app"]}
    store = Store.from_settings(Settings.from_env(environment))

    run(store.audit("agent", "demo-agent", "t", request={"x": "test-token other-token erp-secret"}))

    assert audit_rows(db)[0][4] == {"x": "[removed] [removed] [removed]"}


def test_erp_calls_are_audited_for_whoever_acts(db, store):
    change_id = uuid.uuid4()
    on_call = erp_audit(store)

    async def scenario():
        with acting_as("worker", "bridge", change_id):
            await on_call("Z_PO_LOCK", {"EBELN": "4500004711"}, None, "E ZM 020: locked")
        # Through the client, whose callback runs in a task of its own.
        erp = ErpClient(
            Settings.from_env(ENVIRONMENT),
            on_call=on_call,
            transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        )
        with acting_as("agent", "demo-agent"), pytest.raises(ErpUnavailable):
            await erp.get_order("4500004711")

    run(scenario())

    rows = audit_rows(db)
    assert rows[0] == (
        "worker", "bridge", "Z_PO_LOCK", change_id,
        {"EBELN": "4500004711"}, {"reply": None, "error": "E ZM 020: locked"},
    )
    assert {row[:4] for row in rows[1:]} == {("agent", "demo-agent", "Z_LOGON", None)}


def test_acting_as_ends_with_its_block(db, store):
    async def scenario():
        with acting_as("agent", "demo-agent"):
            pass
        await erp_audit(store)("Z_PO_READ", {}, {}, None)

    run(scenario())

    assert audit_rows(db)[0][:2] == ("worker", "bridge")


def test_an_unreachable_store(caplog):
    store = Store("postgresql://bridge_app:db-secret@127.0.0.1:1/bridge")

    with pytest.raises(StoreUnavailable) as error:
        run(store.get_change(uuid.uuid4()))

    assert "db-secret" not in str(error.value)
    assert error.value.__cause__ is None and error.value.__suppress_context__


# Whether a failed write may have happened


def states(db):
    return [state for (state,) in query(db["postgres"], "SELECT state FROM changes")]


def test_a_change_whose_commit_is_not_confirmed(db):
    with lossy(db["bridge_app"], b"COMMIT") as url, pytest.raises(StoreOutcomeUnknown) as error:
        create(Store(url))

    assert states(db) == ["pending"]
    assert "test-bridge" not in str(error.value)


@pytest.mark.parametrize("cut_on", [b"BEGIN", b"INSERT INTO changes"])
def test_a_change_that_fails_before_the_commit_is_not_stored(db, cut_on):
    with lossy(db["bridge_app"], cut_on) as url, pytest.raises(StoreUnavailable):
        create(Store(url))

    assert states(db) == []


def writes(change_id):
    """Every other write: how to call it, the state before and what it leaves behind."""
    return {
        "claim_approved": ("approved", lambda store: store.claim_approved(), "saving"),
        "move": ("approved", lambda store: store.move(change_id, "approved", "saving"), "saving"),
        "recover_interrupted": ("saving", lambda store: store.recover_interrupted(), "checking"),
        "expire_old": ("pending", lambda store: store.expire_old(), "expired"),
    }


@pytest.mark.parametrize("name", list(writes(None)))
def test_a_write_whose_reply_is_lost(db, store, name):
    change = create(store, lifetime=timedelta(0) if name == "expire_old" else HALF_HOUR)
    before, call, after = writes(change.id)[name]
    reach(db, store, change.id, before)

    with lossy(db["bridge_app"], b"UPDATE changes") as url, pytest.raises(StoreOutcomeUnknown):
        run(call(Store(url)))

    assert states(db) == [after]


def test_an_audit_row_whose_reply_is_lost(db):
    with lossy(db["bridge_app"], b"INSERT INTO audit_log") as url, pytest.raises(StoreOutcomeUnknown):
        run(Store(url).audit("agent", "demo-agent", "t"))

    assert len(audit_rows(db)) == 1


@pytest.mark.parametrize("name", [*writes(None), "audit", "create_change"])
def test_a_write_that_never_reaches_the_store(name):
    store = Store("postgresql://bridge_app:db-secret@127.0.0.1:1/bridge")
    calls = {key: call for key, (_, call, _) in writes(uuid.uuid4()).items()} | {
        "audit": lambda store: store.audit("agent", "demo-agent", "t"),
        "create_change": lambda store: store.create_change(**proposal()),
    }

    with pytest.raises(StoreUnavailable):
        run(calls[name](store))


# Time limits, and errors that are not about the connection


def impatient(url, **limits):
    return Store(url, limits=replace(load_limits(), **limits))


def test_a_statement_that_takes_too_long_is_given_up(db, store):
    change = create(store)
    store = impatient(db["bridge_app"], store_statement_timeout_seconds=1)

    with psycopg.connect(db["postgres"]) as other:
        other.execute("SELECT * FROM changes FOR UPDATE")
        # The server says that it gave up, so this is not in doubt.
        with pytest.raises(StoreUnavailable, match="QueryCanceled"):
            run(store.move(change.id, "pending", "expired"))

    assert states(db) == ["pending"]


@pytest.mark.parametrize(
    ("cut_on", "deliver", "failure", "after"),
    [
        (b"BEGIN", False, StoreUnavailable, []),
        (b"COMMIT", False, StoreOutcomeUnknown, []),
        (b"COMMIT", True, StoreOutcomeUnknown, ["pending"]),
    ],
)
def test_a_store_that_stops_answering(db, cut_on, deliver, failure, after):
    with lossy(db["bridge_app"], cut_on, deliver, hang=True) as url:
        started = time.monotonic()
        with pytest.raises(failure, match="no answer within 1 s"):
            create(impatient(url, store_timeout_seconds=1))
        assert time.monotonic() - started < 3

    assert states(db) == after


def test_a_statement_the_database_refuses_was_not_written(db, store):
    change = create(store)

    with pytest.raises(StoreUnavailable) as error:
        run(store.move(change.id, "pending", "saved"))

    assert str(error.value) == "CheckViolation 23514"
    assert states(db) == ["pending"]
