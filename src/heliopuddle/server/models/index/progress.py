"""The saved state of indexing a storage location: position, counts, last result (SVC-23, SVC-34).

One ``index_progress`` row per storage location holds at most one unfinished
index (:class:`IndexPass`), however many runs it takes, and what its latest
run is doing. Only the holder of the storage location's concurrency limit
writes it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from heliopuddle.server.database.orm import IndexProgress, Project, StorageLocation, utcnow
from heliopuddle.server.models.projects import row_identity
from heliopuddle.server.schemas.indexing import (
    IndexCounts,
    IndexPhase,
    IndexProblem,
    IndexResult,
    IndexScope,
    IndexState,
    open_problems,
)
from heliopuddle.storage.redact import redact_text

MAX_PROBLEMS = 100
"""Problems kept by path; ``counts.failed`` is the total."""
MAX_ERROR_LENGTH = 300
STALLED_AFTER = timedelta(minutes=5)
"""A run saves its progress every few seconds; after this long without, it is gone."""
RETRIES = 3
RETRY_DELAY = timedelta(minutes=5)
"""How often, and after how long, Prefect tries a failed run again."""
_ALIVE_FOR = {
    "running": STALLED_AFTER,
    "waiting": STALLED_AFTER,
    "retrying": RETRY_DELAY + STALLED_AFTER,
}
"""How long after its last progress an unfinished index still counts as going on."""


def short_error(error: BaseException | str) -> str:
    """The first line of an error without its secrets (STO-16), short enough for a page or a log."""
    text = redact_text(error if isinstance(error, str) else f"{type(error).__name__}: {error}")
    line = text.strip().split("\n", 1)[0]
    return line if len(line) <= MAX_ERROR_LENGTH else line[: MAX_ERROR_LENGTH - 1] + "…"


@dataclass
class IndexPass:
    """One index of a storage location, carried over all the runs it takes.

    Attributes:
        scope: everything, or only the recent folders.
        started_at: when its first run started; every copy it lists gets this
            ``last_seen_at``, so older ones are the removal candidates.
        phase: the step it is in.
        cursor: the last item handled in that step (a path, or a copy id).
        runs: runs so far.
        counts: added up over the runs.
        problems: the first :data:`MAX_PROBLEMS` problems.
    """

    scope: IndexScope
    started_at: datetime
    phase: IndexPhase = "prune"
    cursor: str = ""
    runs: int = 0
    counts: IndexCounts = field(default_factory=IndexCounts)
    problems: list[IndexProblem] = field(default_factory=list)

    @property
    def key(self) -> str:
        """Names this index and the runs it had: only the run started for it may continue it."""
        return f"{self.started_at.isoformat()}/{self.runs}"

    def add_problem(self, path: str, error: BaseException | str) -> bool:
        """Count a failure and keep its path and reason; False if it was already there."""
        if any(problem.path == path for problem in self.problems):
            return False
        self.counts.failed += 1
        if len(self.problems) < MAX_PROBLEMS:
            self.problems.append(IndexProblem(path=path, error=short_error(error)))
        return True

    def forget_problems(self, count: int) -> None:
        """Drop the last ``count`` problems: their files are tried again."""
        kept_before = self.counts.failed - count
        self.counts.failed = max(0, kept_before)
        del self.problems[max(0, kept_before) :]


@dataclass(frozen=True)
class RunMark:
    """Which run writes, and the storage location it started on.

    Progress is refused once the storage location's ``identity`` (URL,
    ``project_subfolder`` and patterns) or ``resolved_root`` differs (SVC-12, STO-19).
    """

    started_at: datetime
    flow_run_id: str | None
    identity: str
    resolved_root: str | None


def get_index_progress(
    session: Session, project: str, storage_location: str
) -> IndexProgress | None:
    """Return a storage location's progress row, or None if it was never indexed."""
    return session.scalar(
        select(IndexProgress)
        .join(StorageLocation, StorageLocation.id == IndexProgress.storage_location_id)
        .join(Project, Project.id == StorageLocation.project_id)
        .where(Project.name == project, StorageLocation.name == storage_location)
    )


def unfinished_pass(session: Session, storage_location_id: int) -> IndexPass | None:
    """Return the storage location's unfinished index, or None."""
    row = session.get(IndexProgress, storage_location_id)
    if row is None or row.pass_started_at is None:
        return None
    return IndexPass(
        scope=cast(IndexScope, row.pass_scope or "all"),
        started_at=row.pass_started_at,
        phase=cast(IndexPhase, row.phase or "prune"),
        cursor=row.cursor or "",
        runs=row.runs,
        counts=IndexCounts.model_validate(row.counts or {}),
        problems=[IndexProblem.model_validate(p) for p in row.problems or []],
    )


def index_state(progress: IndexProgress | None, now: datetime) -> IndexState:
    """What indexing a storage location is doing."""
    if progress is None:
        return "never"
    state = progress.status or ("finished" if progress.last_full_at else "never")
    if state in _ALIVE_FOR and not _is_alive(progress, now):
        return "stalled"
    return cast(IndexState, state)


def _is_alive(progress: IndexProgress, now: datetime) -> bool:
    limit = _ALIVE_FOR.get(progress.status or "")
    return (
        limit is not None and progress.updated_at is not None and now - progress.updated_at <= limit
    )


def index_problem_count(progress: IndexProgress | None) -> int:
    """How many files and folders need attention (:func:`open_problems`)."""
    if progress is None:
        return 0
    whole = progress.last_all_result
    if progress.pass_started_at is not None:
        current = {
            "scope": progress.pass_scope or "all",
            "counts": progress.counts or {},
            "problems": progress.problems or [],
        }
    else:
        current = progress.last_result or {}
    return open_problems(
        current.get("scope", "all"),
        IndexCounts.model_validate(current.get("counts", {})),
        [IndexProblem.model_validate(p) for p in current.get("problems", [])],
        IndexResult.model_validate(whole) if whole else None,
    )[0]


def is_carried_on(
    session: Session, storage_location_id: int, now: datetime, flow_run_id: str | None
) -> bool:
    """Whether a run other than ``flow_run_id`` is doing the unfinished index, or about to."""
    row = session.get(IndexProgress, storage_location_id)
    return (
        row is not None
        and row.pass_started_at is not None
        and _is_alive(row, now)
        and (row.status == "waiting" or flow_run_id is None or row.flow_run_id != flow_run_id)
    )


def may_continue(session: Session, storage_location_id: int, key: str) -> bool:
    """Whether the index ``key`` names (:attr:`IndexPass.key`) still waits for that run.

    Not if it finished or another run continued it, unless that one failed: then
    trying it again continues.
    """
    index_pass = unfinished_pass(session, storage_location_id)
    if index_pass is None:
        return False
    failed = session.get_one(IndexProgress, storage_location_id).status in ("failed", "retrying")
    return index_pass.key == key or (failed and index_pass.key.split("/")[0] == key.split("/")[0])


def last_finished(session: Session, storage_location_id: int) -> IndexResult | None:
    """Return the storage location's last finished index, or None."""
    row = session.get(IndexProgress, storage_location_id)
    return IndexResult.model_validate(row.last_result) if row and row.last_result else None


def save_index_pass(
    session: Session,
    storage_location_id: int,
    index_pass: IndexPass,
    run: RunMark,
    status: Literal["running", "waiting", "retrying", "failed"] = "running",
    error: str | None = None,
) -> None:
    """Save where an unfinished index is, so that any later run continues there.

    Raises:
        RuntimeError: the storage location changed since the run started.
    """
    row = _locked_row(session, storage_location_id, run)
    row.pass_scope = index_pass.scope
    row.pass_started_at = index_pass.started_at
    row.phase = index_pass.phase
    row.cursor = index_pass.cursor
    row.runs = index_pass.runs
    row.counts = index_pass.counts.model_dump()
    row.problems = [p.model_dump() for p in index_pass.problems]
    row.status = status
    row.run_started_at = run.started_at
    row.flow_run_id = run.flow_run_id
    row.updated_at = utcnow()
    row.error = error


def finish_index_pass(
    session: Session, storage_location_id: int, index_pass: IndexPass, run: RunMark
) -> IndexResult:
    """Record a finished index and forget its position.

    ``last_full_at`` advances only for the whole storage location.

    Raises:
        RuntimeError: the storage location changed since the run started.
    """
    row = _locked_row(session, storage_location_id, run)
    now = utcnow()
    result = IndexResult(
        scope=index_pass.scope,
        started_at=index_pass.started_at,
        finished_at=now,
        runs=index_pass.runs,
        counts=index_pass.counts,
        problems=index_pass.problems,
    )
    row.last_result = result.model_dump(mode="json")
    if index_pass.scope == "all":
        row.last_all_result = row.last_result
        row.last_full_at = index_pass.started_at
        row.expected_files = index_pass.counts.listed
    row.pass_scope = row.pass_started_at = row.phase = row.cursor = None
    row.runs = 0
    row.counts = row.problems = None
    row.status = "finished"
    row.run_started_at = run.started_at
    row.flow_run_id = run.flow_run_id
    row.updated_at = now
    row.error = None
    return result


def _locked_row(session: Session, storage_location_id: int, run: RunMark) -> IndexProgress:
    # Resets (a changed URL, subfolder, patterns or root) take this same row lock before
    # they delete the progress, so an old run can never bring it back.
    storage = session.get(
        StorageLocation,
        storage_location_id,
        with_for_update={"key_share": True},
        populate_existing=True,
    )
    if (
        storage is None
        or not storage.active
        or row_identity(storage) != run.identity
        or storage.resolved_root != run.resolved_root
    ):
        raise RuntimeError("storage location changed while indexing; progress was not advanced")
    row = session.get(IndexProgress, storage_location_id, with_for_update=True)
    if row is None:
        row = IndexProgress(storage_location_id=storage_location_id, runs=0)
        session.add(row)
    return row
