"""A storage backend that is busy, in generic terms (STO-20).

Some backends serialise access to a shared resource (an rclone config is
used by one rcd at a time across the cluster). A caller that cannot get it
within its allowed wait gets :class:`StorageBusyError`; the API answers
``503`` with ``Retry-After``. The wait itself is bounded per request with
:func:`heliopuddle.storage.backends.wait_limit`. See docs/design/storage.md.
"""

from __future__ import annotations

__all__ = ["StorageBusyError"]


class StorageBusyError(TimeoutError):
    """A backend resource was not free within the allowed wait; retry later.

    A ``TimeoutError`` (so an ``OSError``): callers that turn store errors
    into a generic failure must re-raise it first.
    """
