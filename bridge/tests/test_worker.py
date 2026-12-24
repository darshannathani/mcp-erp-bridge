"""The save worker, with a scripted ERP and a real store.

After every scenario: the change is in the ERP at most once, what the store says is true,
and every request to change the ERP was preceded by all it needs (see FakeErp.change).
"""

import asyncio
import contextlib
import logging
import uuid
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bridge.config import Settings
from bridge.erp import ErpLocked, ErpRefused, ErpUnavailable, OutcomeUnknown
from bridge.models import HistoryEntry, Order, OrderLine
from bridge.store import Store, StoreOutcomeUnknown, StoreUnavailable, erp_audit
from bridge.worker import Worker
from conftest import query, run
from test_app import ENVIRONMENT
from test_store import audit_rows, decide, proposal

ORDER = "4500004711"
# Longer rests than in production, so that waiting for minutes takes fewer passes.
LIMITS = replace(Settings.from_env(ENVIRONMENT).limits, worker_poll_interval_seconds=10)
ERP_TEXT = "raw words of the ERP"
IDLE = timedelta(minutes=5)


class Killed(BaseException):
    """The process is gone: nothing of it runs any more."""


class Clock:
    def __init__(self):
        self.now = datetime.now(UTC)

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)
        await asyncio.sleep(0)


class FakeErp:
    """Orders with one line each. Locks and sessions work as in the real one.

    replies says what happens to each request to change: ok, applied (but the reply is lost),
    lost (never arrives) or an exception. before[operation] is called ahead of an operation.
    """

    def __init__(self, clock, admin_url):
        self.clock = clock
        self.admin_url = admin_url
        self.counters = defaultdict(lambda: 3)
        self.status = "open"
        self.entries = []
        self.replies = []
        self.before = {}
        self.down = False
        self.locks = {}  # order to session
        self.sessions = []
        self.calls = []  # (session number, operation, order)
        self.sent = []  # (change ID, session number)
        # IDs a look-up has shown to be absent, and that were not sent again since.
        self.absent = set()

    @property
    def changes_sent(self):
        return len(self.sent)

    def written(self, change):
        return [entry.reference for entry in self.entries].count(str(change.id))

    def edit_by_someone_else(self, order=ORDER):
        self.counters[order] += 1
        self.entries.append(entry(order, "somebody"))

    def lock_by_someone_else(self, order=ORDER):
        other = FakeSession(self, None)
        other.last_used = self.clock.now + timedelta(days=1)
        self.locks[order] = other
        return other

    def step(self, session, operation, order=None):
        number = session.number if session else None
        self.calls.append((number, operation, order))
        if hook := self.before.get(operation):
            hook()
        if self.down:
            raise ErpUnavailable(f"{operation}: ConnectError")
        if session:
            if session.ended or self.clock.now - session.last_used > IDLE:
                raise ErpRefused("002", ERP_TEXT)
            session.last_used = self.clock.now

    @contextlib.asynccontextmanager
    async def session(self):
        self.step(None, "logon")
        session = FakeSession(self, len(self.sessions))
        self.sessions.append(session)
        try:
            yield session
        except Killed:
            raise
        except BaseException:
            await self.quiet_logoff(session)
            raise
        await self.quiet_logoff(session)

    async def quiet_logoff(self, session):
        with contextlib.suppress(ErpUnavailable):
            await session.logoff()


def entry(order, reference):
    return HistoryEntry(10, "MENGE", "100.000", "120.000", "X", reference, datetime.now(UTC))


class FakeSession:
    def __init__(self, erp, number):
        self.erp = erp
        self.number = number
        self.last_used = erp.clock.now
        self.ended = False

    async def lock(self, order):
        self.erp.step(self, "lock", order)
        holder = self.erp.locks.get(order)
        if holder not in (None, self) and not holder.ended:
            if self.erp.clock.now - holder.last_used <= IDLE:
                raise ErpLocked("020", ERP_TEXT)
        self.erp.locks[order] = self

    async def read(self, order):
        self.erp.step(self, "read", order)
        delivery = self.erp.clock.now.date() + timedelta(days=15)
        line = OrderLine(10, "Bolts", Decimal("100.000"), Decimal("0.000"), "PC", delivery)
        return Order(order, "1", "Nordwind", self.erp.status, self.erp.counters[order], [line])

    async def history(self, order):
        self.erp.step(self, "history", order)
        ids = query(self.erp.admin_url, "SELECT id::text FROM changes WHERE order_number = %s", order)
        self.erp.absent |= {id for (id,) in ids} - {each.reference for each in self.erp.entries}
        return list(self.erp.entries)

    async def change(self, order, line, reference, *, delivery_date=None, quantity=None):
        self.check_all_was_done_first(order, reference)
        self.erp.sent.append((reference, self.number))
        self.erp.absent.discard(reference)
        self.erp.step(self, "change", order)
        reply = self.erp.replies.pop(0) if self.erp.replies else "ok"
        if isinstance(reply, BaseException):
            raise reply
        if reply != "lost":
            assert self.erp.locks[order] is self
            self.erp.counters[order] += 1
            self.erp.entries.append(entry(order, reference))
        if reply != "ok":
            raise OutcomeUnknown("Z_PO_CHANGE: no reply within 10 s")

    def check_all_was_done_first(self, order, reference):
        """What must be true whenever a change is sent."""
        [(state, resends, counter)] = query(
            self.erp.admin_url,
            "SELECT state, resend_count, change_counter FROM changes WHERE id = %s",
            uuid.UUID(reference),
        )
        assert state == "saving"
        assert self.erp.locks[order] is self
        assert self.erp.counters[order] == counter
        done = [call for call in self.erp.calls if call[0] == self.number and call[2] == order]
        operations = [operation for _, operation, _ in done]
        assert operations[-1] == "read"
        assert "lock" in operations
        earlier = [session for sent, session in self.erp.sent if sent == reference]
        if earlier:
            assert self.number not in earlier
            assert operations.index("lock") < operations.index("history")
            assert resends == len(earlier) == 1

    async def unlock(self, order):
        self.erp.step(self, "unlock", order)
        del self.erp.locks[order]

    async def logoff(self):
        if not self.ended:
            self.erp.step(self, "logoff")
            self.ended = True


class World:
    """A store, an ERP, a clock and the worker between them."""

    def __init__(self, db):
        self.db = db
        self.clock = Clock()
        self.erp = FakeErp(self.clock, db["postgres"])
        self.store = Store(db["bridge_app"])
        self.start()

    def start(self, store=None):
        self.erp.absent.clear()  # what the worker before this one had seen is lost
        self.worker = Worker(store or self.store, self.erp, LIMITS, self.clock, self.clock.sleep)

    async def approved(self, **fields):
        change = await self.store.create_change(**proposal(**fields))
        assert decide(self.db, change.id)
        return change

    async def run_until(self, done, minutes=30):
        """Let the worker run, sleeping when it has nothing to do, until done()."""
        end = self.clock.now + timedelta(minutes=minutes)
        while not await done():
            assert self.clock.now < end, "the worker did not get there"
            if not await self.worker.run_once():
                await self.clock.sleep(LIMITS.worker_poll_interval_seconds)

    async def settle(self, change):
        """Run until the change is finished and check that the outcome is true."""

        async def finished():
            return (await self.store.get_change(change.id)).finished_at is not None

        await self.run_until(finished)
        final = await self.store.get_change(change.id)
        self.verify(final)
        return final

    def verify(self, final):
        written = self.erp.written(final)
        assert written <= 1
        assert [sent for sent, _ in self.erp.sent].count(str(final.id)) <= 2
        detail = final.detail or ""
        assert ERP_TEXT not in detail
        # The bridge can't know either of these.
        assert "did not arrive" not in detail and "someone else" not in detail
        if final.state == "saved":
            assert written == 1
        elif final.state in ("conflict", "failed"):
            assert written == 0
            assert "othing was written" in final.detail
        else:
            assert final.state == "needs_attention"
            # It says that nothing was written exactly if it has seen that.
            known = str(final.id) in self.erp.absent
            assert ("othing was written" in detail) == known
            assert ("may or may not" in detail) != known


@pytest.fixture
def world(db):
    return World(db)


def scenario(world, prepare=lambda world: None, **fields):
    async def play():
        change = await world.approved(**fields)
        prepare(world)
        return await world.settle(change)

    return run(play())


def test_a_normal_change(world):
    final = scenario(world)

    assert final.state == "saved"
    assert world.erp.written(final) == 1
    assert [operation for _, operation, _ in world.erp.calls] == [
        "logon", "lock", "read", "change", "unlock", "logoff",
    ]


def test_a_delivery_date_is_sent_as_a_date(world, monkeypatch):
    sent = {}
    send = FakeSession.change

    async def change(self, order, line, reference, **values):
        sent.update(values, line=line)
        await send(self, order, line, reference, **values)

    monkeypatch.setattr(FakeSession, "change", change)
    after = world.clock.now.date() + timedelta(days=20)

    assert scenario(world, kind="delivery_date", before="x", after=after.isoformat()).state == "saved"
    assert sent == {"delivery_date": after, "line": 10}


def test_a_moved_change_counter_is_a_conflict(world):
    final = scenario(world, lambda world: world.erp.edit_by_someone_else())

    assert (final.state, world.erp.changes_sent) == ("conflict", 0)


def test_a_date_that_has_passed_since_the_proposal(world):
    after = world.clock.now.date().isoformat()

    def next_day(world):
        world.clock.now += timedelta(days=1)

    final = scenario(world, next_day, kind="delivery_date", before="x", after=after)

    assert (final.state, world.erp.changes_sent) == ("failed", 0)
    assert "Delivery date must be between" in final.detail


def test_a_closed_order(world):
    final = scenario(world, lambda world: setattr(world.erp, "status", "closed"))

    assert (final.state, world.erp.changes_sent) == ("failed", 0)
    assert "is closed" in final.detail


def test_an_order_locked_for_a_minute(world):
    started = world.clock.now
    final = scenario(world, lambda world: world.erp.lock_by_someone_else())

    assert (final.state, world.erp.changes_sent) == ("failed", 0)
    assert "locked by another session" in final.detail
    assert world.clock.now - started == timedelta(seconds=60)
    assert len(world.erp.sessions) == 1


def test_an_order_locked_by_the_bridges_own_lost_session(world, monkeypatch):
    logoff = FakeSession.logoff

    async def first_one_fails(self):
        if self.number == 0:
            raise ErpUnavailable("Z_LOGOFF: no reply within 30 s")
        await logoff(self)

    monkeypatch.setattr(FakeSession, "logoff", first_one_fails)

    async def play():
        world.erp.replies.append("applied")
        lost = await world.approved()
        await world.worker.run_once()
        assert (await world.store.get_change(lost.id)).state == "checking"
        return await world.settle(await world.approved(line=20))

    final = run(play())

    assert final.state == "failed"
    assert "locked by another session" in final.detail


def test_an_order_locked_for_ten_seconds(world):
    def lock(world):
        other = world.erp.lock_by_someone_else()
        free_at = world.clock.now + timedelta(seconds=10)

        def free():
            other.ended = world.clock.now >= free_at

        world.erp.before["lock"] = free

    assert scenario(world, lock).state == "saved"
    assert world.erp.changes_sent == 1


def test_a_lost_reply_to_a_change_that_was_applied(world):
    started = world.clock.now
    final = scenario(world, lambda world: world.erp.replies.append("applied"))

    assert (final.state, final.resend_count, world.erp.changes_sent) == ("saved", 0, 1)
    assert world.clock.now == started  # the first check follows at once


def test_a_change_that_got_lost_is_sent_again(world):
    final = scenario(world, lambda world: world.erp.replies.append("lost"))

    assert (final.state, final.resend_count, world.erp.changes_sent) == ("saved", 1, 2)


def test_an_edit_by_someone_else_before_the_resend(world):
    def prepare(world):
        world.erp.replies.append("lost")
        world.erp.before["history"] = world.erp.edit_by_someone_else

    final = scenario(world, prepare)

    assert (final.state, world.erp.changes_sent) == ("conflict", 1)


def test_a_rule_that_breaks_before_the_resend(world):
    def prepare(world):
        world.erp.replies.append("lost")
        world.erp.before["history"] = lambda: setattr(world.erp, "status", "closed")

    final = scenario(world, prepare)

    assert (final.state, world.erp.changes_sent) == ("failed", 1)


def test_a_change_that_gets_lost_twice(world):
    final = scenario(world, lambda world: world.erp.replies.extend(["lost", "lost"]))

    assert (final.state, world.erp.changes_sent) == ("needs_attention", 2)
    # Two confirmed checks found nothing, so this is known.
    assert "othing was written" in final.detail


def test_a_lost_reply_and_then_no_erp(world):
    def prepare(world):
        world.erp.replies.append("applied")
        world.erp.before["logoff"] = lambda: setattr(world.erp, "down", True)

    started = world.clock.now
    final = scenario(world, prepare)

    assert (final.state, world.erp.written(final)) == ("needs_attention", 1)
    assert "may or may not" in final.detail
    assert timedelta(minutes=10) <= world.clock.now - started < timedelta(minutes=11)
    # Spaced, not one after the other.
    assert len([c for c in world.erp.calls if c[1] == "logon"]) <= 42


def after_ten_minutes(world, prepare):
    """The outcome for a change that got lost, with an ERP that then fails as prepared."""

    def lose(world):
        world.erp.replies.append("lost")
        prepare(world)

    final = scenario(world, lose)
    assert (final.state, world.erp.written(final)) == ("needs_attention", 0)
    return final.detail


def fail_read_after(world, sends):
    def fail():
        if world.erp.changes_sent >= sends:
            raise ErpUnavailable("Z_PO_READ: no reply within 10 s")

    world.erp.before["read"] = fail


def test_an_empty_history_is_remembered_when_the_order_can_not_be_read(world):
    detail = after_ten_minutes(world, lambda world: fail_read_after(world, 1))

    assert world.erp.changes_sent == 1
    assert "Nothing was written" in detail


def test_an_empty_history_is_still_known_when_the_erp_goes_down_later(world):
    down_from = world.clock.now + timedelta(minutes=5)

    def prepare(world):
        fail_read_after(world, 1)
        world.erp.before["logon"] = lambda: setattr(
            world.erp, "down", world.clock.now >= down_from
        )

    assert "Nothing was written" in after_ten_minutes(world, prepare)


def test_an_empty_history_says_nothing_about_a_later_send(world):
    def prepare(world):
        world.erp.replies.append("lost")

        def down_after_resend():
            world.erp.down = world.erp.changes_sent == 2

        world.erp.before["logon"] = down_after_resend

    detail = after_ten_minutes(world, prepare)

    assert world.erp.changes_sent == 2
    assert "may or may not" in detail


def test_a_lost_reply_and_the_erp_back_after_some_minutes(world):
    down_until = world.clock.now + timedelta(minutes=6)

    def prepare(world):
        world.erp.replies.append("applied")

        def outage():
            world.erp.down = world.clock.now < down_until

        world.erp.before |= {"logoff": outage, "logon": outage}
        world.erp.before["logon"] = lambda: world.erp.changes_sent and outage()

    assert scenario(world, prepare).state == "saved"


def test_a_failed_logoff_is_tried_again_so_the_lock_does_not_have_to_lapse(world):
    failures = [True, False]

    def prepare(world):
        world.erp.replies.append("applied")
        world.erp.before["logoff"] = lambda: setattr(
            world.erp, "down", bool(failures and failures.pop(0))
        )
        world.erp.before["logon"] = lambda: setattr(world.erp, "down", False)

    started = world.clock.now

    assert scenario(world, prepare).state == "saved"
    assert world.clock.now - started < timedelta(minutes=1)


@pytest.mark.parametrize("operation", ["logon", "lock", "read"])
@pytest.mark.parametrize(
    "error", [ErpUnavailable("x: ConnectError"), ErpRefused("001", ERP_TEXT), RuntimeError("password=hunter2")]
)
def test_a_failure_before_the_change_is_sent(world, caplog, operation, error):
    def prepare(world):
        def fail():
            raise error

        world.erp.before[operation] = fail

    final = scenario(world, prepare)

    assert (final.state, world.erp.changes_sent) == ("failed", 0)
    assert "hunter2" not in caplog.text + final.detail
    if isinstance(error, RuntimeError):
        assert "RuntimeError at " in caplog.text and "test_worker.py" in caplog.text


def test_the_erp_refuses_the_change(world):
    final = scenario(world, lambda world: world.erp.replies.append(ErpRefused("042", ERP_TEXT)))

    assert (final.state, world.erp.changes_sent) == ("failed", 1)
    assert "042" in final.detail


def test_the_erp_refuses_the_resend(world):
    replies = ["lost", ErpRefused("042", ERP_TEXT)]
    final = scenario(world, lambda world: world.erp.replies.extend(replies))

    assert (final.state, world.erp.changes_sent) == ("failed", 2)


@pytest.mark.parametrize("error", [ErpUnavailable("x"), ErpRefused("021", ERP_TEXT), RuntimeError("x")])
@pytest.mark.parametrize("operation", ["unlock", "logoff"])
def test_a_failure_after_the_change_was_acknowledged(world, operation, error):
    def prepare(world):
        def fail():
            raise error

        world.erp.before[operation] = fail

    final = scenario(world, prepare)

    assert (final.state, world.erp.changes_sent) == ("saved", 1)


def test_an_unexpected_exception_while_sending_counts_as_an_unknown_outcome(world, caplog):
    final = scenario(world, lambda world: world.erp.replies.append(RuntimeError("password=hunter2")))

    assert (final.state, world.erp.changes_sent) == ("saved", 2)
    assert "RuntimeError at " in caplog.text
    assert "hunter2" not in caplog.text


# Restarts


def interrupted(world, applied):
    """A change that a bridge now gone was saving. Its session still holds the lock."""

    async def play():
        change = await world.approved()
        await world.store.claim_approved()
        world.erp.lock_by_someone_else().last_used = world.clock.now
        if applied:
            world.erp.counters[ORDER] += 1
            world.erp.entries.append(entry(ORDER, str(change.id)))
        await world.worker.start_up()
        assert (await world.store.get_change(change.id)).state == "checking"
        return await world.settle(change)

    return run(play())


@pytest.mark.parametrize("applied", [True, False])
def test_a_restart_while_saving(world, applied):
    started = world.clock.now
    final = interrupted(world, applied)

    assert final.state == "saved"
    assert world.erp.changes_sent == (0 if applied else 1)
    assert timedelta(minutes=5) < world.clock.now - started < timedelta(minutes=6)


def test_a_check_is_made_even_if_the_bridge_was_away_longer_than_the_window(world):
    async def play():
        change = await world.approved()
        world.erp.replies.append("applied")
        world.erp.before["logoff"] = lambda: world.worker.stop()
        await world.worker.run_once()
        assert (await world.store.get_change(change.id)).state == "checking"
        world.erp.before.clear()
        world.clock.now += timedelta(hours=2)
        world.start()
        return await world.settle(change)

    assert run(play()).state == "saved"


def test_a_store_that_is_down_does_not_keep_the_worker_from_starting(world, caplog):
    world.start(Store("postgresql://bridge_app:db-secret@127.0.0.1:1/bridge"))

    async def play():
        await world.worker.start_up()
        return await world.worker.run_once()

    assert run(play()) is False
    assert "store" in caplog.text


# Failures of the store, and a process that dies, at every step


class ShakyStore:
    """Passes everything to a store, but its nth write goes wrong in the given way."""

    def __init__(self, store, nth, way):
        self._store = store
        self._countdown = nth
        self._way = way
        self._late = []
        self.held = None  # with "held", the write that arrives when the test calls this

    def __getattr__(self, name):
        method = getattr(self._store, name)
        if name in ("get_change", "list_checking"):
            return method

        async def write(*args, **kwargs):
            # What was on its way too long arrives just before the next write.
            while self._late:
                await self._late.pop()()
            self._countdown -= 1
            if self._countdown != 0:
                return await method(*args, **kwargs)
            if self._way == "not written":
                raise StoreUnavailable("down")
            if self._way == "killed before":
                raise Killed
            if self._way == "late":
                self._late.append(lambda: method(*args, **kwargs))
            elif self._way == "held":
                self.held = lambda: method(*args, **kwargs)
            else:
                await method(*args, **kwargs)
            if self._way == "killed after":
                raise Killed
            raise StoreOutcomeUnknown("no answer")

        return write


# How many writes to the store it takes at most until such a change is finished.
WRITES = {"ok": 4, "applied": 5, "lost": 6, "lost twice": 9}
REPLIES = {"ok": [], "applied": ["applied"], "lost": ["lost"], "lost twice": ["lost", "lost"]}


@pytest.mark.parametrize("way", ["not written", "written", "late", "killed before", "killed after"])
@pytest.mark.parametrize(
    ("replies", "nth"), [(name, nth) for name in REPLIES for nth in range(1, WRITES[name] + 1)]
)
def test_one_store_write_goes_wrong(world, replies, nth, way):
    world.erp.replies = list(REPLIES[replies])
    world.start(ShakyStore(world.store, nth, way))

    async def play():
        change = await world.approved()
        try:
            return await world.settle(change)
        except Killed:
            world.start()
            await world.worker.start_up()
            return await world.settle(change)

    final = run(play())

    if replies in ("ok", "applied"):
        assert (final.state, world.erp.changes_sent) == ("saved", 1)
    elif replies == "lost":
        # At worst the raised count was stored, the resend was not made, and that is known.
        assert final.state == "saved" or "othing was written" in final.detail


@pytest.mark.parametrize("way", ["not written", "killed before"])
def test_a_confirmation_that_arrived_but_was_not_stored(world, way):
    """The third write is the move to saved."""
    world.start(ShakyStore(world.store, 3, way))

    async def play():
        change = await world.approved()
        try:
            return await world.settle(change)
        except Killed:
            world.start()
            return await world.settle(change)

    final = run(play())

    assert (final.state, world.erp.changes_sent) == ("saved", 1)
    assert "no record of the ERP's confirmation" in final.detail


def deliver_while_sending(world, monkeypatch, store):
    """Let the held write reach the store between a request and what the worker makes of it.

    Returns the list that gets the state of the change right after that.
    """
    states = []
    send = FakeSession.change

    async def change(self, order, line, reference, **values):
        try:
            await send(self, order, line, reference, **values)
        finally:
            if store.held:
                held, store.held = store.held, None
                await held()
                states.append((await world.store.get_change(uuid.UUID(reference))).state)

    monkeypatch.setattr(FakeSession, "change", change)
    return states


def test_a_late_move_to_failed_arrives_during_the_resend(world, monkeypatch):
    # The first attempt can't read the order, and its move to failed, the third write, hangs.
    store = ShakyStore(world.store, 3, "held")
    world.start(store)
    failures = [ErpUnavailable("Z_PO_READ: ConnectError")]

    def fail_once():
        if failures:
            raise failures.pop()

    world.erp.before["read"] = fail_once
    states = deliver_while_sending(world, monkeypatch, store)

    final = scenario(world)

    assert states == ["saving"]
    assert (final.state, final.resend_count, world.erp.changes_sent) == ("saved", 1, 1)


@pytest.mark.parametrize(("reply", "sends"), [("ok", 1), ("applied", 1), ("lost", 2)])
def test_a_late_recovery_arrives_during_a_save(world, monkeypatch, reply, sends):
    store = ShakyStore(world.store, 1, "held")
    world.start(store)
    world.erp.replies.append(reply)
    states = deliver_while_sending(world, monkeypatch, store)

    final = scenario(world)

    assert states == ["checking"]
    assert (final.state, world.erp.changes_sent) == ("saved", sends)


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("operation", ["logon", "lock", "read", "change", "history", "unlock", "logoff"])
@pytest.mark.parametrize("reply", ["ok", "lost", "applied"])
def test_the_process_dies_during_an_erp_call(world, monkeypatch, reply, operation, after):
    world.erp.replies = [reply]
    alive = [True]
    if operation == "logon" or not after:

        def die():
            if alive:
                alive.clear()
                raise Killed

        world.erp.before[operation] = die
    else:
        method = getattr(FakeSession, operation)

        async def do_it_and_die(self, *args, **kwargs):
            try:
                return await method(self, *args, **kwargs)
            finally:
                if alive:
                    alive.clear()
                    raise Killed

        monkeypatch.setattr(FakeSession, operation, do_it_and_die)

    async def play():
        change = await world.approved()
        try:
            return await world.settle(change)
        except Killed:
            world.start()
            await world.worker.start_up()
            return await world.settle(change)

    final = run(play())

    # If it died before the ERP took the request, only a second attempt is left, and here
    # that one gets lost. It is then known that nothing was written.
    died_before = operation in ("logon", "lock", "read") or (operation == "change" and not after)
    if reply == "lost" and died_before:
        assert final.state == "needs_attention"
        assert "othing was written" in final.detail
    else:
        assert final.state == "saved"


def test_a_resend_waits_until_the_raised_count_is_stored(world):
    world.erp.replies.append("lost")

    async def play():
        change = await world.approved()
        await world.worker.run_once()  # sends, loses the reply, sends again and saves
        return await world.store.get_change(change.id)

    assert run(play()).resend_count == 1
    # That it was stored before sending is checked in FakeSession.check_all_was_done_first.
    assert world.erp.changes_sent == 2


# Several changes


def test_a_stuck_check_does_not_hold_up_other_changes(world):
    async def play():
        world.erp.replies.append("applied")
        stuck = await world.approved()

        async def is_checking():
            return (await world.store.get_change(stuck.id)).state == "checking"

        world.erp.before["logoff"] = lambda: world.erp.lock_by_someone_else()
        await world.run_until(is_checking)
        world.erp.before.clear()
        started = world.clock.now
        for number in range(3):
            other = await world.approved(order_number=f"450000480{number}")
            assert (await world.settle(other)).state == "saved"
        assert world.clock.now == started
        assert await is_checking()
        final = await world.settle(stuck)
        assert final.state == "needs_attention"
        assert "may or may not" in final.detail

    run(play())


def test_changes_in_checking_take_turns(world):
    async def play():
        world.erp.replies = ["applied", "applied"]
        stuck = await world.approved(order_number="4500004801")
        second = await world.approved(order_number="4500004802")
        world.erp.before["logoff"] = lambda: world.erp.lock_by_someone_else("4500004801")
        started = world.clock.now
        assert (await world.settle(second)).state == "saved"
        assert world.clock.now - started < timedelta(minutes=1)
        assert (await world.store.get_change(stuck.id)).state == "checking"

    run(play())


def test_nothing_to_do(world):
    assert run(world.worker.run_once()) is False
    assert world.erp.calls == []


def test_old_pending_changes_expire(world):
    async def play():
        change = await world.store.create_change(**proposal(lifetime=timedelta(0)))
        await world.worker.run_once()
        assert (await world.store.get_change(change.id)).state == "expired"
        later = await world.store.create_change(**proposal(lifetime=timedelta(0)))
        await world.worker.run_once()
        assert (await world.store.get_change(later.id)).state == "pending"
        await world.clock.sleep(LIMITS.expiry_interval_seconds)
        await world.worker.run_once()
        assert (await world.store.get_change(later.id)).state == "expired"

    run(play())


def test_the_worker_audits_its_moves_and_acts_under_its_own_name(db, world, monkeypatch):
    on_call = erp_audit(world.store)
    send = FakeSession.change

    async def change(self, order, line, reference, **values):
        await on_call("Z_PO_CHANGE", {"XREF": reference}, None, None)
        await send(self, order, line, reference, **values)

    monkeypatch.setattr(FakeSession, "change", change)

    final = scenario(world)

    rows = [row for row in audit_rows(db) if row[0] == "worker"]
    assert {row[:2] for row in rows} == {("worker", "bridge")}
    assert {row[3] for row in rows} == {final.id}
    assert [row[2] for row in rows] == ["change_state", "Z_PO_CHANGE", "change_state"]


# run_forever and stopping


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


def test_stop_ends_an_idle_worker_at_once(world):
    async def play():
        worker = Worker(world.store, world.erp, LIMITS, world.clock, asyncio.sleep)
        task = asyncio.create_task(worker.run_forever())
        await asyncio.sleep(0.2)
        assert not task.done()
        worker.stop()
        await asyncio.wait_for(task, 1)

    run(play())


def test_stop_lets_a_save_finish(world, monkeypatch):
    reached, go_on = asyncio.Event(), asyncio.Event()
    read = FakeSession.read

    async def slow_read(self, order):
        reached.set()
        await go_on.wait()
        return await read(self, order)

    monkeypatch.setattr(FakeSession, "read", slow_read)

    async def play():
        change = await world.approved()
        task = asyncio.create_task(world.worker.run_forever())
        await reached.wait()
        world.worker.stop()
        go_on.set()
        await asyncio.wait_for(task, 10)
        return await world.store.get_change(change.id)

    assert run(play()).state == "saved"


def test_stop_while_waiting_for_a_lock_leaves_the_change_for_recovery(world):
    world.erp.lock_by_someone_else()

    async def play():
        change = await world.approved()
        worker = Worker(world.store, world.erp, LIMITS, world.clock, asyncio.sleep)
        task = asyncio.create_task(worker.run_forever())
        await until(lambda: any(call[1] == "lock" for call in world.erp.calls))
        worker.stop()
        await asyncio.wait_for(task, 5)
        assert (await world.store.get_change(change.id)).state == "saving"
        world.erp.locks.clear()
        world.start()
        await world.worker.start_up()
        return await world.settle(change)

    assert run(play()).state == "saved"


def test_cancelling_while_sending_leaves_the_change_for_recovery(world, monkeypatch):
    send = FakeSession.change
    waiting = asyncio.Event()

    async def slow_change(self, *args, **values):
        await send(self, *args, **values)
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(FakeSession, "change", slow_change)

    async def play():
        change = await world.approved()
        task = asyncio.create_task(world.worker.run_forever())
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await world.store.get_change(change.id)).state == "saving"
        world.start()
        await world.worker.start_up()
        return await world.settle(change)

    assert run(play()).state == "saved"
    assert world.erp.changes_sent == 1


def test_an_unexpected_exception_outside_a_change_does_not_stop_the_worker(world, caplog):
    class Broken:
        async def recover_interrupted(self):
            raise RuntimeError("password=hunter2")

    async def play():
        worker = Worker(Broken(), world.erp, LIMITS, world.clock, world.clock.sleep)
        task = asyncio.create_task(worker.run_forever())
        await until(lambda: caplog.text.count("RuntimeError at ") > 1)
        assert not task.done()
        worker.stop()
        await asyncio.wait_for(task, 5)

    with caplog.at_level(logging.WARNING):
        run(play())

    assert "hunter2" not in caplog.text
