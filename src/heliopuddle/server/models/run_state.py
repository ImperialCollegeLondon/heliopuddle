"""When a saved run counts as going on, and how its error is kept: for indexing and analysis."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import cast

from heliopuddle.server.schemas.indexing import IndexState
from heliopuddle.storage.redact import redact_text

MAX_ERROR_LENGTH = 300
STALLED_AFTER = timedelta(minutes=5)
"""A run saves its progress every few seconds; after this long without, it is gone."""
RETRIES = 3
RETRY_DELAY = timedelta(minutes=5)
"""How often, and after how long, a failed run is tried again."""
_ALIVE_FOR = {
    "running": STALLED_AFTER,
    "waiting": STALLED_AFTER,
    "retrying": RETRY_DELAY + STALLED_AFTER,
}
"""How long after its last progress unfinished work still counts as going on."""


def short_error(error: BaseException | str) -> str:
    """The first line of an error without its secrets (STO-16), short enough for a page or a log."""
    text = redact_text(error if isinstance(error, str) else f"{type(error).__name__}: {error}")
    line = text.strip().split("\n", 1)[0]
    return line if len(line) <= MAX_ERROR_LENGTH else line[: MAX_ERROR_LENGTH - 1] + "…"


def is_alive(
    status: str | None,
    updated_at: datetime | None,
    now: datetime,
    *,
    waits: timedelta = STALLED_AFTER,
) -> bool:
    """Whether work last saved with ``status`` at ``updated_at`` still goes on.

    ``waits`` is how long the next run may have to wait for its turn.
    """
    limit = waits if status == "waiting" else _ALIVE_FOR.get(status or "")
    return limit is not None and updated_at is not None and now - updated_at <= limit


def shown_state(
    status: str | None,
    updated_at: datetime | None,
    now: datetime,
    *,
    waits: timedelta = STALLED_AFTER,
) -> IndexState:
    """What people see: ``stalled`` for work that says it goes on but does not."""
    if status in _ALIVE_FOR and not is_alive(status, updated_at, now, waits=waits):
        return "stalled"
    return cast(IndexState, status or "never")
