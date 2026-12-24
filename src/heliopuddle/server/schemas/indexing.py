"""What an index did and is doing, as the API and the UI show it (SVC-34).

This module must not import SQLAlchemy or anything from ``heliopuddle.server``
other than the schema modules: the client imports it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

IndexScope = Literal["all", "recent"]
"""``all``: the whole storage location. ``recent``: only the ``index.recent`` folders."""

IndexPhase = Literal["prune", "files", "expired", "removals", "pending", "deleting"]
"""The steps of an index, in order (docs/design/indexing.md)."""

IndexState = Literal["never", "running", "waiting", "stalled", "retrying", "failed", "finished"]


class IndexCounts(BaseModel):
    """What an index did, added up over all its runs.

    Attributes:
        listed: files found in the store that the storage location holds.
        added: new files, and new copies of known files.
        changed: files whose accepted content (hash) changed.
        removed: copies found gone and marked ``deleted``.
        missing: copies found gone and marked ``missing``.
        unknown: copies newly recorded as ``unknown``.
        failed: files and repairs that failed (see :class:`IndexProblem`).
        skipped: files left for the next index (still being written, owned by
            an operation, changed while being read, an invalid path).
        excluded: files in the store that ``paths`` does not select (SVC-31).
        pruned: copies dropped because the patterns no longer select them (SVC-32).
        swept: orphaned staging and backup files (``*.hp-tmp``) settled.
        reverified: ``pending`` copies re-checked and ``deleting`` copies deleted.
        repaired: expired operations repaired.
        hashed_bytes: content bytes read to compute hashes.
    """

    listed: int = 0
    added: int = 0
    changed: int = 0
    removed: int = 0
    missing: int = 0
    unknown: int = 0
    failed: int = 0
    skipped: int = 0
    excluded: int = 0
    pruned: int = 0
    swept: int = 0
    reverified: int = 0
    repaired: int = 0
    hashed_bytes: int = 0


class IndexProblem(BaseModel):
    """A file or folder an index could not handle; the next index tries it again."""

    path: str
    error: str = Field(default="", description="Empty for callers who may not see the backend")


class IndexResult(BaseModel):
    """A finished index of a storage location."""

    scope: IndexScope = "all"
    started_at: datetime
    finished_at: datetime
    runs: int = Field(default=1, description="How many runs it took")
    counts: IndexCounts = Field(default_factory=IndexCounts)
    problems: list[IndexProblem] = Field(
        default_factory=list, description="The first problems; counts.failed is the total"
    )


def open_problems(
    scope: IndexScope,
    counts: IndexCounts,
    problems: list[IndexProblem],
    whole: IndexResult | None,
) -> tuple[int, list[IndexProblem]]:
    """How many problems are open, and the first of them.

    An index of the recent folders does not look at the rest, so what the last
    index of everything (``whole``) could not handle stays open after it.

    Args:
        scope: what the latest index looks at.
        counts: its counts.
        problems: its problems.
        whole: the last finished index of everything.
    """
    if scope == "all" or whole is None:
        return counts.failed, problems
    seen = {problem.path for problem in problems}
    others = [problem for problem in whole.problems if problem.path not in seen]
    again = len(whole.problems) - len(others)
    return counts.failed + whole.counts.failed - again, problems + others


class IndexStatus(BaseModel):
    """What indexing a storage location is doing now, and what it last did."""

    state: IndexState = Field(
        default="never",
        description="never: not indexed yet; running; waiting: the last run reached its time "
        "limit and the next one continues; stalled: a run stopped without saying so; "
        "retrying: the last run failed and is tried again within 5 minutes; "
        "failed: the last run failed; finished",
    )
    scope: IndexScope = "all"
    phase: IndexPhase | None = None
    position: str | None = Field(default=None, description="The last file handled")
    started_at: datetime | None = Field(default=None, description="Start of the unfinished index")
    run_started_at: datetime | None = None
    updated_at: datetime | None = Field(default=None, description="When progress was last saved")
    runs: int = Field(default=0, description="Runs of the unfinished index so far")
    counts: IndexCounts = Field(default_factory=IndexCounts)
    problems: list[IndexProblem] = Field(default_factory=list)
    percent: int | None = Field(
        default=None,
        description="Estimated share of the files done, from the size of the last whole index; "
        "null when there is nothing to compare with",
    )
    error: str | None = Field(default=None, description="Why the last run failed")
    flow_run_id: str | None = None
    flow_run_url: str | None = None
    last: IndexResult | None = Field(default=None, description="The last finished index")
    last_all: IndexResult | None = Field(
        default=None, description="The last finished index of the whole storage location"
    )
    last_full_at: datetime | None = Field(
        default=None, description="Start of the last finished index of the whole storage location"
    )
    schedule: str | None = Field(default=None, description="Cron (UTC) of index.schedule")
    next_at: datetime | None = Field(
        default=None, description="When the schedule is next due (unless paused in Prefect)"
    )
    recent_schedule: str | None = None
    recent_next_at: datetime | None = None
    recent_folders: list[str] = Field(
        default_factory=list, description="index.recent.folders; empty: no recent index"
    )
