"""Turn a storage location's saved index progress into what people see (SVC-34)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast

from cronsim import CronSim

from heliopuddle.config.models import IndexConfig
from heliopuddle.server.database.orm import IndexProgress, utcnow
from heliopuddle.server.schemas.indexing import (
    IndexCounts,
    IndexPhase,
    IndexProblem,
    IndexResult,
    IndexScope,
    IndexState,
    IndexStatus,
)
from heliopuddle.server.services.runs import flow_run_url
from heliopuddle.settings import Settings

STALLED_AFTER = timedelta(minutes=5)
"""A run saves its progress every few seconds; after this long without, it is gone."""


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
            status.recent_folders = config.recent.folders
    if progress is None:
        return status
    status.state = _state(progress, now)
    status.last_full_at = progress.last_full_at
    status.run_started_at = progress.run_started_at
    status.updated_at = progress.updated_at
    status.error = progress.error
    status.flow_run_id = progress.flow_run_id
    if progress.flow_run_id:
        status.flow_run_url = flow_run_url(progress.flow_run_id, settings)
    if progress.last_result:
        status.last = IndexResult.model_validate(progress.last_result)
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
        for problem in [*status.problems, *(status.last.problems if status.last else [])]:
            problem.error = ""
    return status


def _state(progress: IndexProgress, now: datetime) -> IndexState:
    state = progress.status or ("finished" if progress.last_full_at else "never")
    if state in ("running", "waiting") and (
        progress.updated_at is None or now - progress.updated_at > STALLED_AFTER
    ):
        return "stalled"
    return cast(IndexState, state)


def _percent(status: IndexStatus, expected: int | None) -> int | None:
    """The share of the files looked at, while nothing says it is a whole or a first index."""
    if status.phase == "prune":
        return 0 if expected else None
    if status.phase != "files":
        return 99
    if not expected or status.scope != "all":
        return None
    return min(99, status.counts.listed * 100 // expected)


def next_time(cron: str | None, now: datetime) -> datetime | None:
    """When a cron schedule (UTC) is next due, or None without one."""
    if cron is None:
        return None
    try:
        return next(CronSim(cron, now.astimezone(UTC)))
    except Exception:  # Prefect accepts a few forms that this parser does not
        return None
