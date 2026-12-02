"""How long a caller waits for an rclone config (STO-20).

Services wait without limit. An API request runs inside :func:`wait_limit`:
one deadline, set when the request starts, bounds every rclone wait of the
request together (a request that deletes several copies, or registers and
then verifies a file, does not wait the limit once per call). Once its
response has started streaming it can no longer answer ``503``, so the
middleware calls :func:`wait_per_call` and each later read gets the limit
afresh.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

__all__ = ["current_deadline", "deadline_in", "remaining", "wait_limit", "wait_per_call"]


class _Budget:
    """The wait allowed by one :func:`wait_limit` block (shared by copied contexts)."""

    def __init__(self, seconds: float | None) -> None:
        self.seconds = seconds
        self.deadline = deadline_in(seconds)
        self.per_call = False


_WAIT: ContextVar[_Budget | None] = ContextVar("heliopuddle_rclone_wait", default=None)


def deadline_in(seconds: float | None) -> float | None:
    """The monotonic deadline ``seconds`` from now (None: none)."""
    return None if seconds is None else time.monotonic() + seconds


def remaining(deadline: float | None) -> float | None:
    """Seconds left until ``deadline`` (never negative); None for no deadline."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())


@contextmanager
def wait_limit(seconds: float | None) -> Iterator[None]:
    """Within this block, wait at most ``seconds`` in all for rclone configs (None: forever).

    The deadline starts when the block does and is shared by every rclone
    call in it (until :func:`wait_per_call`). API requests use a limit and
    answer ``503`` on ``RcloneBusyError``; services wait without one.
    """
    token = _WAIT.set(_Budget(seconds))
    try:
        yield
    finally:
        _WAIT.reset(token)


def wait_per_call() -> None:
    """From now on in this :func:`wait_limit` block, give each call its own ``seconds``.

    For a response that has started streaming: it can no longer answer
    ``503``, and its later reads may have to wait for the lock again.
    """
    budget = _WAIT.get()
    if budget is not None:
        budget.per_call = True


def current_deadline() -> float | None:
    """The deadline of a call made now: the :func:`wait_limit` block's, or None outside one."""
    budget = _WAIT.get()
    if budget is None:
        return None
    if budget.per_call:
        return deadline_in(budget.seconds)
    return budget.deadline
