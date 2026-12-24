"""Writes approved changes to the ERP, each at most once.

A change is sent only while its row says saving, in a session that holds the order's lock and
has just read the order, found the change counter of the preview and passed the rules.

After a request that was not confirmed, the change is checking. It is sent again only if, under
a new lock, the ERP's history does not hold its ID. The lock is the proof that the first
request can't write any more: the session it belongs to keeps the lock until it ends, and the
ERP refuses requests of an ended session.

The store may fail as well. Then the row stays as it is and is settled later: a saving row that
nobody works on goes to checking, and what the ERP's history says decides.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal

from bridge.config import Limits
from bridge.erp import ErpClient, ErpLocked, ErpRefused, ErpSession, ErpUnavailable, OutcomeUnknown
from bridge.logs import describe
from bridge.models import Order
from bridge.rules import RuleBroken, check_delivery_date, check_quantity
from bridge.store import Change, Store, StoreOutcomeUnknown, StoreUnavailable, acting_as

log = logging.getLogger(__name__)

_NOT_WRITTEN = "Nothing was written to the ERP."


class _LeftAsItIs(Exception):
    """The attempt ended before anything was sent, and the row is to stay as it is."""


@dataclass(frozen=True)
class _Outcome:
    state: str
    # Shown to agents: the bridge's own words, never the ERP's.
    detail: str | None = None


@dataclass
class _Attempt:
    """What is known so far, kept where an exception can't lose it."""

    change: Change  # as last stored
    session: ErpSession | None = None
    sent: bool = False  # from just before the request leaves
    outcome: _Outcome | None = None


class Worker:
    """Handles one change at a time. There must be only one worker."""

    def __init__(
        self,
        store: Store,
        erp: ErpClient,
        limits: Limits,
        clock: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        """clock returns the time in the time zone that decides which day today is."""
        self._store = store
        self._erp = erp
        self._limits = limits
        self._clock = clock
        self._sleep = sleep
        self._stopping = asyncio.Event()
        self._next_expiry = clock()
        # Losing these in a restart does no harm: checks take longer, or say less.
        self._next_check: dict[uuid.UUID, datetime] = {}
        self._old_sessions: dict[uuid.UUID, ErpSession] = {}
        # Changes a look-up under the lock did not find. That proves that nothing sent before
        # it was or will be written, and says nothing about a later send, which removes the ID.
        self._known_absent: set[uuid.UUID] = set()

    async def start_up(self) -> None:
        """Take over what an earlier process left unfinished."""
        try:
            await self._store.recover_interrupted()
        except (StoreUnavailable, StoreOutcomeUnknown) as error:
            # Every pass does this again, before anything else.
            log.warning("The store is not available at the start: %s", error)

    def stop(self) -> None:
        """Make run_forever end, after the change it is working on."""
        self._stopping.set()

    async def run_forever(self) -> None:
        while not self._stopping.is_set():
            if not await self.run_once():
                await self._pause(self._limits.worker_poll_interval_seconds)

    async def run_once(self) -> bool:
        """Save one approved change and check one lost one. True if there was any."""
        busy = False
        try:
            # Nothing is in flight here, so any saving row is an orphan. Not only after a
            # restart: a claim that was not confirmed can arrive in the store later.
            busy = await self._store.recover_interrupted() > 0
            if change := await self._store.claim_approved():
                busy = True
                await self._work_on(change)
            if change := await self._next_to_check():
                busy = True
                try:
                    await self._work_on(change)
                finally:
                    interval = timedelta(seconds=self._limits.check_interval_seconds)
                    self._next_check[change.id] = self._clock() + interval
            await self._expire()
        except _LeftAsItIs as reason:
            log.info("%s", reason)
        except (StoreUnavailable, StoreOutcomeUnknown) as error:
            log.warning("The store did not confirm: %s", error)
        except Exception as exception:
            log.error("The worker met %s", describe(exception))
        return busy

    async def _next_to_check(self) -> Change | None:
        """The change that has been checking longest and is due, if any."""
        if self._stopping.is_set():
            return None
        checking = await self._store.list_checking()
        ids = {change.id for change in checking}
        self._next_check = {id: due for id, due in self._next_check.items() if id in ids}
        self._old_sessions = {id: old for id, old in self._old_sessions.items() if id in ids}
        self._known_absent &= ids
        now = self._clock()
        return next((c for c in checking if self._next_check.get(c.id, now) <= now), None)

    async def _expire(self) -> None:
        if self._clock() >= self._next_expiry:
            await self._store.expire_old()
            interval = timedelta(seconds=self._limits.expiry_interval_seconds)
            self._next_expiry = self._clock() + interval

    async def _work_on(self, change: Change) -> None:
        """One attempt to finish a change that is saving (new) or checking."""
        with acting_as("worker", "bridge", change.id):
            attempt = _Attempt(change)
            try:
                await self._attempt(attempt)
            except (_LeftAsItIs, StoreUnavailable, StoreOutcomeUnknown):
                raise  # the store is used only before sending, so nothing was sent
            except Exception as exception:
                if not isinstance(exception, ErpRefused | ErpUnavailable | OutcomeUnknown):
                    log.error("Change %s met %s", change.id, describe(exception))
                # Once the outcome is known, only the clearing up can have failed.
                if attempt.outcome is None:
                    attempt.outcome = self._judge(attempt, exception)
            if attempt.outcome:
                await self._record(attempt.change, attempt.outcome)

    async def _attempt(self, attempt: _Attempt) -> None:
        change = attempt.change
        number = change.order_number
        if old := self._old_sessions.get(change.id):
            # The ERP answers this only after the lost request has ended.
            await _quietly(old.logoff())
        async with self._erp.session() as session:
            attempt.session = session
            if change.state == "saving":
                await self._wait_for_lock(session, number)
            else:
                # If it is still locked, the lost request may still be running.
                await session.lock(number)
                attempt.outcome = await self._look_up(session, change)
            if attempt.outcome is None:
                attempt.outcome = await self._write(session, attempt)
            await _quietly(session.unlock(number))

    async def _wait_for_lock(self, session: ErpSession, number: str) -> None:
        interval = self._limits.lock_retry_interval_seconds
        for _ in range(self._limits.lock_retry_total_seconds // interval):
            try:
                return await session.lock(number)
            except ErpLocked:
                await self._pause(interval)
            if self._stopping.is_set():
                raise _LeftAsItIs("Stopped while waiting for a locked order")
        await session.lock(number)

    async def _look_up(self, session: ErpSession, change: Change) -> _Outcome | None:
        """What the ERP's history says. None if the change is not there and may be sent."""
        entries = await session.history(change.order_number)
        if any(entry.reference == str(change.id) for entry in entries):
            return _Outcome(
                "saved",
                "The bridge had no record of the ERP's confirmation, but the ERP's change history "
                "shows that the change was written.",
            )
        self._known_absent.add(change.id)
        if change.resend_count >= self._limits.max_resends:
            # The count was raised after an earlier look that found nothing either.
            return _Outcome(
                "needs_attention",
                "The bridge could not get the change through. It has checked the ERP's change "
                f"history more than once, and the change is not there. {_NOT_WRITTEN}",
            )
        return None

    async def _write(self, session: ErpSession, attempt: _Attempt) -> _Outcome:
        """Send the change, if it still may be. The session holds the lock."""
        change = attempt.change
        order = await session.read(change.order_number)
        if order.change_counter != change.change_counter:
            return _Outcome("conflict", f"The order changed after the preview. {_NOT_WRITTEN}")
        try:
            value = self._check_rules(order, change)
        except RuleBroken as broken:
            return _Outcome("failed", f"{broken.message} {_NOT_WRITTEN}")
        if change.state == "checking":
            attempt.change = await self._start_resend(change)
        self._known_absent.discard(change.id)
        attempt.sent = True
        try:
            await session.change(change.order_number, change.line, str(change.id), **value)
        except ErpRefused as refusal:
            return _Outcome(
                "failed", f"The ERP refused the change (error ZM {refusal.code}). {_NOT_WRITTEN}"
            )
        return _Outcome("saved")

    def _check_rules(self, order: Order, change: Change) -> dict[str, date | Decimal]:
        """The new value as change() takes it. Raises RuleBroken."""
        if change.kind == "delivery_date":
            day = date.fromisoformat(change.after)
            check_delivery_date(order, change.line, day, self._clock().date(), self._limits)
            return {"delivery_date": day}
        quantity = Decimal(change.after)
        check_quantity(order, change.line, quantity, self._limits)
        return {"quantity": quantity}

    async def _start_resend(self, change: Change) -> Change:
        """Store that the change is sent again. If that is not confirmed, it must not be."""
        count = change.resend_count + 1
        if not await self._store.move(
            change.id,
            "checking",
            "saving",
            if_resend_count=change.resend_count,
            resend_count=count,
            detail=None,
        ):
            raise _LeftAsItIs(f"Change {change.id} was no longer checking")
        return replace(change, state="saving", resend_count=count)

    def _judge(self, attempt: _Attempt, exception: Exception) -> _Outcome | None:
        """What an attempt that broke off means. None: still checking, try again later."""
        change = attempt.change
        if attempt.sent:
            log.warning("The outcome of change %s is unknown", change.id)
            # Its logoff may have failed. Then trying again beats waiting for its lock to lapse.
            self._old_sessions[change.id] = attempt.session
            return _Outcome("checking", "The bridge has no usable confirmation from the ERP.")
        if change.state == "saving":
            match exception:
                case ErpLocked():
                    seconds = self._limits.lock_retry_total_seconds
                    reason = f"The order stayed locked by another session for {seconds} seconds."
                case ErpRefused():
                    reason = f"The ERP refused the request (error ZM {exception.code})."
                case ErpUnavailable():
                    reason = "The ERP gave no usable answer, so the change was not sent."
                case _:
                    reason = "The bridge had an internal error, so the change was not sent."
            return _Outcome("failed", f"{reason} {_NOT_WRITTEN}")
        window = timedelta(minutes=self._limits.checking_window_minutes)
        if self._clock() - change.checking_since < window:
            return None
        if change.id in self._known_absent:
            return _Outcome(
                "needs_attention",
                "The bridge could not get the change through. It has checked the ERP's change "
                f"history, and the change is not there. {_NOT_WRITTEN}",
            )
        return _Outcome(
            "needs_attention",
            "The bridge could not find out whether the ERP saved the change. It may or may not "
            "have been written.",
        )

    async def _record(self, change: Change, outcome: _Outcome) -> None:
        fields = {"detail": outcome.detail}
        if outcome.state == "checking":
            fields["checking_since"] = self._clock()
        if not await self._store.move(
            change.id, change.state, outcome.state, if_resend_count=change.resend_count, **fields
        ):
            # An unconfirmed write to the store arrived late. The next passes settle the row.
            log.warning("Change %s was no longer %s", change.id, change.state)

    async def _pause(self, seconds: float) -> None:
        """Sleep, but not on after stop()."""
        waits = {
            asyncio.ensure_future(self._sleep(seconds)),
            asyncio.ensure_future(self._stopping.wait()),
        }
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for each in waits:
                each.cancel()


async def _quietly(call: Awaitable[None]) -> None:
    """Clearing up. The ERP ends an idle session, and with it its locks, by itself."""
    try:
        await call
    except Exception as exception:
        log.warning("Clearing up in the ERP failed with %s", describe(exception))
