"""What the page reads from the store, and the one thing it writes: a person's decision.

A decision that fails raises StoreUnavailable if it was certainly not recorded, and
StoreOutcomeUnknown if it may have been.
"""

import contextlib
import logging
import socket
import threading
import uuid

import psycopg
from psycopg.rows import dict_row

_log = logging.getLogger(__name__)

_COLUMNS = "id, order_number, line, kind, before, after, unit"
_EXPIRED = "state = 'pending' AND expires_at <= clock_timestamp()"
# Oldest first: a new change is added below, so no button moves under the pointer.
_PENDING = (
    f"SELECT {_COLUMNS}, agent, reason, description, supplier_name,"
    " ceil(extract(epoch FROM expires_at - clock_timestamp()) / 60)::int AS minutes_left"
    " FROM changes WHERE state = 'pending' AND expires_at > clock_timestamp()"
    " ORDER BY created_at, id"
)
# A pending change whose time is up is expired, also before the worker has marked it.
_RECENT = (
    f"SELECT {_COLUMNS}, detail,"
    f" CASE WHEN {_EXPIRED} THEN 'expired' ELSE state END AS state"
    f" FROM changes WHERE state <> 'pending' OR {_EXPIRED}"
    " ORDER BY coalesce(finished_at, decided_at, expires_at) DESC LIMIT 20"
)


class StoreUnavailable(Exception):
    """The database did not do the work: nothing was written."""


class StoreOutcomeUnknown(Exception):
    """A decision that was not confirmed. It may have been recorded.

    Deliberately not a StoreUnavailable, so that it is never taken to mean "not recorded".
    """


class Store:
    timeout = 8  # seconds one operation may take in all, even if the store hangs
    statement_timeout = 5  # seconds the database may work on one statement

    def __init__(self, database_url: str):
        self._url = database_url

    def ping(self) -> None:
        with self._connect() as (connection, _):
            connection.execute("SELECT 1 FROM changes LIMIT 1")

    def lists(self) -> tuple[list[dict], list[dict]]:
        """The changes waiting for a decision, and the latest of the others."""
        with self._connect() as (connection, _):
            cursor = connection.cursor(row_factory=dict_row)
            return cursor.execute(_PENDING).fetchall(), cursor.execute(_RECENT).fetchall()

    def find(self, change_id: uuid.UUID) -> dict | None:
        """What a change would write. None of it can be altered later."""
        with self._connect() as (connection, _):
            cursor = connection.cursor(row_factory=dict_row)
            return cursor.execute(
                "SELECT order_number, line, kind, before, after, unit FROM changes WHERE id = %s",
                (change_id,),
            ).fetchone()

    def decide(self, change_id: uuid.UUID, decision: str, who: str) -> str:
        """Record 'approved' or 'rejected'.

        Returns 'recorded', or 'repeated' if this person had made this decision before (a
        second click), or 'refused' if there was nothing to decide.
        """
        with self._connect() as (connection, committing):
            committing()  # the statement commits by itself
            cursor = connection.execute(
                "SELECT decide_change(%s, %s, %s)", (change_id, decision, who)
            )
            if cursor.fetchone()[0]:
                return "recorded"
            # An earlier decision may have moved on since: approved, saving, saved, ...
            cursor = connection.execute(
                "SELECT state, decided_by FROM changes WHERE id = %s", (change_id,)
            )
            state, decided_by = cursor.fetchone() or (None, None)
            same_one = decided_by == who and (state == "rejected") == (decision == "rejected")
            return "repeated" if same_one else "refused"

    @contextlib.contextmanager
    def _connect(self):
        """A connection for one operation, so a restarted database needs no care.

        Yields the connection and committing(), to be called before sending a write.
        """
        failure = StoreUnavailable
        hung_up = threading.Event()

        def committing() -> None:
            nonlocal failure
            failure = StoreOutcomeUnknown

        def hang_up(connection: psycopg.Connection) -> None:
            # Cancelling would wait for the server once more. This ends every wait at once.
            hung_up.set()
            with contextlib.suppress(OSError, psycopg.Error):
                family = socket.AF_INET  # not looked at when shutting down
                with socket.fromfd(connection.fileno(), family, socket.SOCK_STREAM) as end:
                    end.shutdown(socket.SHUT_RDWR)

        try:
            connection = psycopg.connect(
                self._url,
                autocommit=True,
                connect_timeout=5,
                options=f"-c statement_timeout={self.statement_timeout}s",
            )
            timer = threading.Timer(self.timeout, hang_up, [connection])
            timer.daemon = True
            timer.start()
            try:
                with connection:
                    yield connection, committing
            finally:
                timer.cancel()
        except psycopg.Error as error:
            # Type and code only: the message may quote a row or the connection string.
            _log.warning("Store: %s %s", type(error).__name__, error.sqlstate or "")
            # With severity ERROR the server answered that it did not do it, and rolled back.
            if not hung_up.is_set() and error.diag.severity_nonlocalized == "ERROR":
                failure = StoreUnavailable
            raise failure() from None
