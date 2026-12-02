"""Brute-force protection for password logins (AUTH-18).

One in-process :class:`LoginThrottle` is shared by the API's ``POST /auth/token``
and the UI's ``POST /login``. It counts failures per username (known or not)
in a fixed window, like an identity provider's per-user lockout. It does not
count client addresses: everyone behind one proxy or NAT shares an address,
so an address limit would let one person lock out all of them. It is **per
process**: with several server processes each keeps its own counters.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import timedelta

from heliopuddle.settings import Settings

MAX_USERNAMES = 100_000
"""Usernames counted at once; beyond it the oldest windows are forgotten first.

Bounds memory when a client fails logins for millions of made-up usernames.
Each failure costs the server a password hash, so pushing a real username's
count out takes this many hashes per few guesses.
"""


class LoginThrottle:
    """Counts failed logins per username.

    Args:
        max_failures: failures per username in a window before it is blocked.
        window: how long a window lasts; a block ends when its window does.
        clock: seconds from a monotonic clock; replace it in tests.
        max_usernames: usernames counted at once (oldest windows go first).
    """

    def __init__(
        self,
        max_failures: int,
        window: timedelta,
        clock: Callable[[], float] = time.monotonic,
        max_usernames: int = MAX_USERNAMES,
    ) -> None:
        self.max_failures = max_failures
        self.window = window.total_seconds()
        self.clock = clock
        self.max_usernames = max_usernames
        self._lock = threading.Lock()
        # Insertion order is window-start order: a key is (re)inserted only when
        # its window starts, so the oldest window is always first.
        self._users: dict[str, tuple[int, float]] = {}

    def __len__(self) -> int:
        """How many usernames are being counted."""
        return len(self._users)

    def retry_after(self, username: str | None) -> int | None:
        """Seconds until ``username`` may try again, or None when it may try now."""
        key = _norm(username)
        if not key:
            return None
        now = self.clock()
        with self._lock:
            entry = self._users.get(key)
            if entry is None:
                return None
            count, start = entry
            if now - start >= self.window:
                del self._users[key]
                return None
        if count < self.max_failures:
            return None
        return max(1, int(start + self.window - now + 0.999))

    def record_failure(self, username: str | None) -> None:
        """Count a failed attempt against ``username`` (nothing for an empty one)."""
        key = _norm(username)
        if not key:
            return
        now = self.clock()
        with self._lock:
            entry = self._users.get(key)
            if entry is None or now - entry[1] >= self.window:
                self._users.pop(key, None)
                entry = (0, now)
            self._users[key] = (entry[0] + 1, entry[1])
            self._trim(now)

    def record_success(self, username: str | None) -> None:
        """Forget the username's failures."""
        with self._lock:
            self._users.pop(_norm(username) or "", None)

    def _trim(self, now: float) -> None:
        users = self._users
        while users:
            oldest, (_, start) = next(iter(users.items()))
            if now - start < self.window and len(users) <= self.max_usernames:
                return
            del users[oldest]


def _norm(username: str | None) -> str | None:
    return username.strip().lower() if username else None


_throttle: LoginThrottle | None = None
_throttle_key: tuple[int, timedelta] | None = None
_throttle_lock = threading.Lock()


def get_throttle(settings: Settings) -> LoginThrottle:
    """The process-wide throttle, sized by ``settings`` (rebuilt if they change)."""
    global _throttle, _throttle_key
    key = (settings.login_max_failures, settings.login_window)
    with _throttle_lock:
        if _throttle is None or _throttle_key != key:
            _throttle = LoginThrottle(*key)
            _throttle_key = key
        return _throttle


def reset_throttle() -> None:
    """Drop all counters (tests)."""
    global _throttle, _throttle_key
    with _throttle_lock:
        _throttle = _throttle_key = None
