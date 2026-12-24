"""Index data types shared by the index modules (SVC-03)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from heliopuddle.server.schemas.indexing import IndexCounts, IndexScope


class IndexSummary(IndexCounts):
    """What an index run returns and publishes as a markdown artifact (D13).

    The counts cover the whole index so far, not only this run.

    Attributes:
        project: project name.
        storage_location: storage location name.
        scope: ``all`` or ``recent``.
        started_at: when the index started (its first run).
        runs: runs so far.
        remaining: True if the time limit was reached with work left; the
            next run continues.
        nothing_to_do: why the run did nothing, if so: ``busy`` (another run
            holds the storage location) or ``done`` (one finished the same
            work while this run waited).
    """

    project: str
    storage_location: str
    scope: IndexScope
    started_at: datetime | None = None
    runs: int = 0
    remaining: bool = False
    nothing_to_do: Literal["busy", "done"] | None = None


class StorageUnavailableError(RuntimeError):
    """The storage location itself stopped answering, so the run stopped before its files."""
