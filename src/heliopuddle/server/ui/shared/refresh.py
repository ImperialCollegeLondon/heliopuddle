"""Limit the fragments that open pages ask for by themselves.

Every such request waits for an API request that this process may serve too.
So only a few run at once; the others are told to come back.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import BoundedSemaphore

MAX_REFRESHES = 4
_refreshes = BoundedSemaphore(MAX_REFRESHES)


@contextmanager
def refreshing() -> Iterator[bool]:
    """Take a place for the length of the block; False if there is none free."""
    if not _refreshes.acquire(blocking=False):
        yield False
        return
    try:
        yield True
    finally:
        _refreshes.release()
