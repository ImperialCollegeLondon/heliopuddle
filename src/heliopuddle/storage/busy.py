"""A storage backend that is busy, in generic terms (STO-20).

Some backends serialise access to a shared resource (an rclone config is
used by one rcd at a time across the cluster). A caller that cannot get it
within its allowed wait gets :class:`StorageBusyError`; the API answers
``503`` with ``Retry-After``. The wait itself is bounded per request with
:func:`wait_limit`. See docs/design/storage.md.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

__all__ = ["StorageBusyError", "wait_limit", "wait_per_call"]


class StorageBusyError(TimeoutError):
    """A backend resource was not free within the allowed wait; retry later.

    A ``TimeoutError`` (so an ``OSError``): callers that turn store errors
    into a generic failure must re-raise it first.
    """


@contextlib.contextmanager
def wait_limit(seconds: float | None) -> Iterator[None]:
    """Within this block, wait at most ``seconds`` for a busy backend (None: no limit).

    Only hp's rclone backend waits (for an rclone config's cluster-wide lock,
    STO-20); past the limit it raises
    :class:`~heliopuddle.storage.busy.StorageBusyError`. API requests use a
    limit; services wait without one.

    Args:
        seconds: the longest wait.
    """
    from heliopuddle.storage.rclone import wait_limit as rclone_wait_limit

    with rclone_wait_limit(seconds):
        yield


def wait_per_call() -> None:
    """From now on in this request, give each later wait the full limit again.

    Called once a response has started streaming: a 503 is no longer
    possible, and a long download must be able to re-acquire a busy backend
    between reads instead of failing on the request's spent deadline.
    """
    from heliopuddle.storage.rclone import wait_per_call as rclone_wait_per_call

    rclone_wait_per_call()
