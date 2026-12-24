"""The one user's login: sessions, tokens against forged forms and blocking of guesses.

Sessions and the count of wrong passwords are held in memory: run one process.
"""

import hashlib
import hmac
import secrets
from collections.abc import Callable

SESSION_SECONDS = 8 * 3600
MAX_WRONG_PASSWORDS = 5
BLOCK_SECONDS = 60


def same(given: str, expected: str) -> bool:
    """Compare in constant time. The digests hide the length too."""
    return hmac.compare_digest(_digest(given), _digest(expected))


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8", "replace")).digest()


class Sessions:
    """Which session cookies still count. Logging out ends one, also for copies of its cookie."""

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._ends: dict[str, float] = {}

    def start(self) -> dict[str, str]:
        """A new session: what goes into the signed cookie."""
        now = self._clock()
        self._ends = {sid: end for sid, end in self._ends.items() if end > now}
        sid = secrets.token_urlsafe(32)
        self._ends[sid] = now + SESSION_SECONDS
        return {"sid": sid, "csrf": secrets.token_urlsafe(32)}

    def alive(self, sid: str | None) -> bool:
        return sid in self._ends and self._clock() < self._ends[sid]

    def end(self, sid: str | None) -> None:
        self._ends.pop(sid, None)


class LoginGuard:
    """Five wrong passwords in a row block logging in for a minute."""

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._wrong = 0
        self._blocked_until = 0.0

    def blocked(self) -> bool:
        return self._clock() < self._blocked_until

    def record(self, right: bool) -> None:
        """Note an attempt made while not blocked."""
        self._wrong = 0 if right else self._wrong + 1
        if self._wrong >= MAX_WRONG_PASSWORDS:
            self._wrong = 0
            self._blocked_until = self._clock() + BLOCK_SECONDS
