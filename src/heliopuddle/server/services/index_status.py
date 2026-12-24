"""Turn a storage location's saved index progress into what people see (SVC-34)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import cast

from cronsim import CronSim

from heliopuddle.config.models import IndexConfig
from heliopuddle.server.database.orm import IndexProgress, utcnow
from heliopuddle.server.models.index import index_state
from heliopuddle.server.schemas.indexing import (
    IndexCounts,
    IndexPhase,
    IndexProblem,
    IndexResult,
    IndexScope,
    IndexStatus,
)
from heliopuddle.server.services.runs import flow_run_url
from heliopuddle.settings import Settings


def index_status(
    progress: IndexProgress | None,
    config: IndexConfig | None,
    settings: Settings,
    *,
    show_errors: bool = True,
    now: datetime | None = None,
) -> IndexStatus:
    """Describe what indexing a storage location is doing and last did.

    Args:
        progress: the saved progress, or None if it was never indexed.
        config: the project's ``index:`` settings, or None if inactive.
        settings: process settings, for the link to the Prefect run.
        show_errors: False leaves out error texts, which may name the backend.
        now: the current time (for tests).
    """
    now = now or utcnow()
    status = IndexStatus()
    if config is not None:
        status.schedule = config.schedule
        status.next_at = next_time(config.schedule, now)
        if config.recent is not None:
            status.recent_schedule = config.recent.schedule
            status.recent_next_at = next_time(config.recent.schedule, now)
            status.recent_folders = config.recent.folders
    if progress is None:
        return status
    status.state = index_state(progress, now)
    status.last_full_at = progress.last_full_at
    status.run_started_at = progress.run_started_at
    status.updated_at = progress.updated_at
    status.error = progress.error
    status.flow_run_id = progress.flow_run_id
    if progress.flow_run_id:
        status.flow_run_url = flow_run_url(progress.flow_run_id, settings)
    if progress.last_result:
        status.last = IndexResult.model_validate(progress.last_result)
    if progress.last_all_result:
        status.last_all = IndexResult.model_validate(progress.last_all_result)
    if progress.pass_started_at is not None:
        status.scope = cast(IndexScope, progress.pass_scope or "all")
        status.phase = cast(IndexPhase, progress.phase or "prune")
        status.position = progress.cursor if progress.phase == "files" else None
        status.started_at = progress.pass_started_at
        status.runs = progress.runs
        status.counts = IndexCounts.model_validate(progress.counts or {})
        status.problems = [IndexProblem.model_validate(p) for p in progress.problems or []]
        status.percent = _percent(status, progress.expected_files)
    if not show_errors:
        if status.error is not None:
            status.error = "The last run failed."
        results = [result for result in (status.last, status.last_all) if result]
        for problem in [*status.problems, *(p for result in results for p in result.problems)]:
            problem.error = ""
    return status


def _percent(status: IndexStatus, expected: int | None) -> int | None:
    """The share of the files looked at, while nothing says it is a whole or a first index."""
    if not expected or status.scope != "all":
        return None
    if status.phase == "prune":
        return 0
    if status.phase != "files":
        return 99
    return min(99, status.counts.listed * 100 // expected)


def next_time(cron: str | None, now: datetime) -> datetime | None:
    """When a cron schedule (UTC) is next due, or None without one."""
    if cron is None:
        return None
    fields = cron.split()
    if len(fields) != 5 or ("*/" in fields[2] and fields[4] != "*"):
        return None  # Prefect reads these differently
    try:
        return next(CronSim(cron, now.astimezone(UTC)))
    except Exception:  # Prefect accepts a few forms that this parser does not
        return None
