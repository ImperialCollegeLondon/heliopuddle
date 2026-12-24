"""Index data types shared by the index modules (SVC-03)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from heliopuddle.server.schemas.indexing import IndexCounts, IndexScope

NothingToDo = Literal["busy", "in use", "done"]


class IndexSummary(IndexCounts):
    """What an index run returns and publishes as a markdown artifact (D13).

    The counts cover the whole index so far, not only this run.

    Attributes:
        project: project name.
        storage_location: storage location name.
        scope: ``all`` or ``recent``.
        started_at: when the index started (its first run).
        runs: runs so far.
        next_run: set if the time limit was reached with work left: what the
            next run gets as ``continues``.
        nothing_to_do: why the run did nothing, if so: ``busy`` (this
            index is going on), ``in use`` (something else uses the storage
            location; a run tries again later) or ``done`` (another run did it
            while this one waited).
    """

    project: str
    storage_location: str
    scope: IndexScope
    started_at: datetime | None = None
    runs: int = 0
    next_run: str | None = None
    nothing_to_do: NothingToDo | None = None

    @property
    def remaining(self) -> bool:
        """Whether there is more to do."""
        return self.next_run is not None


class StorageUnavailableError(RuntimeError):
    """The storage location itself stopped answering, so the run stopped before its files."""


class StorageEmptyError(RuntimeError):
    """The storage location is empty although hp knows files there: likely not mounted."""


class UnreadableFileError(Exception):
    """A file's content could not be read; the cause says why."""
