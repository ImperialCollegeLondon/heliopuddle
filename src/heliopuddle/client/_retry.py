"""Retrying a call whose path is busy (CLI-17), shared by the client and the fake."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from numbers import Real
from typing import TypeVar

from heliopuddle.client.errors import BusyError

T = TypeVar("T")

logger = logging.getLogger("heliopuddle.client")

DEFAULT_BUSY_WAIT = 1.0
"""Seconds to wait before retrying a busy path when the server gave no usable ``Retry-After``."""

DEFAULT_MAX_BUSY_WAIT = 60.0
"""Longest single wait before a busy retry, in seconds; a longer ``Retry-After`` is not waited."""

MAX_RETRY_AFTER = 7 * 24 * 3600.0
"""Upper bound of a parsed ``Retry-After`` (a week), so huge values never overflow a wait."""


def check_busy_retries(busy_retries: int) -> int:
    """Return ``busy_retries`` if it is valid.

    Raises:
        TypeError: it is not an integer (a ``bool`` is refused too).
        ValueError: it is negative.
    """
    if isinstance(busy_retries, bool) or not isinstance(busy_retries, int):
        raise TypeError(f"busy_retries must be an integer, not {busy_retries!r}")
    if busy_retries < 0:
        raise ValueError(f"busy_retries must be 0 or more, not {busy_retries}")
    return busy_retries


def check_max_busy_wait(max_busy_wait: float) -> float:
    """Return ``max_busy_wait`` as a float if it is valid.

    Raises:
        TypeError: it is not a real number (a ``bool`` is refused too).
        ValueError: it is negative, infinite or NaN.
    """
    if isinstance(max_busy_wait, bool) or not isinstance(max_busy_wait, Real):
        raise TypeError(f"max_busy_wait must be a number of seconds, not {max_busy_wait!r}")
    value = float(max_busy_wait)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"max_busy_wait must be 0 or more seconds, not {max_busy_wait!r}")
    return value


def clamp_retry_after(seconds: float) -> float | None:
    """A parsed ``Retry-After`` within 0 and :data:`MAX_RETRY_AFTER`; None for NaN."""
    if math.isnan(seconds):
        return None
    return min(max(0.0, seconds), MAX_RETRY_AFTER)


def sleep(seconds: float) -> None:
    """Wait ``seconds`` (a seam for tests)."""
    time.sleep(seconds)


def call_with_busy_retries(
    call: Callable[[], T],
    busy_retries: int,
    max_busy_wait: float = DEFAULT_MAX_BUSY_WAIT,
    wait: Callable[[float], None] | None = None,
) -> T:
    """Run ``call``, retrying it while it raises :class:`BusyError`.

    A busy path means another operation owns it and nothing was changed, so
    the same call is safe to send again. Each retry waits the ``Retry-After``
    the server sent (:data:`DEFAULT_BUSY_WAIT` when it sent none). A wait
    longer than ``max_busy_wait`` is not taken: the ``BusyError`` is raised at
    once, since the owner will hold the path for that long.

    Args:
        call: the call to make.
        busy_retries: how many times to retry; 0 raises the first ``BusyError``.
        max_busy_wait: the longest wait, in seconds, before one retry.
        wait: waits the given seconds; :func:`sleep` when None.

    Returns:
        What ``call`` returned.

    Raises:
        BusyError: the path was still busy after ``busy_retries`` retries, or
            the server asked to wait longer than ``max_busy_wait``.
    """
    attempt = 0
    while True:
        try:
            return call()
        except BusyError as error:
            seconds = error.retry_after if error.retry_after is not None else DEFAULT_BUSY_WAIT
            if attempt >= busy_retries:
                raise
            if seconds > max_busy_wait:
                logger.info(
                    "path busy for %.1fs, longer than max_busy_wait %.1fs; not retrying",
                    seconds,
                    max_busy_wait,
                )
                raise
            attempt += 1
            logger.info("path busy; retrying in %.1fs (%d/%d)", seconds, attempt, busy_retries)
            (wait or sleep)(seconds)
