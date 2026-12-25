"""Turn a project's saved analysis progress into what people see (ANA-09)."""

from __future__ import annotations

from datetime import datetime

from heliopuddle.config.models import FileAnalysisConfig
from heliopuddle.server.database.orm import AnalysisProgress, utcnow
from heliopuddle.server.models.analysis import analysis_state
from heliopuddle.server.schemas.analysis import AnalysisCounts, AnalysisRunResult, AnalysisStatus
from heliopuddle.server.services.index_status import next_time
from heliopuddle.server.services.runs import flow_run_url
from heliopuddle.settings import Settings


def analysis_status(
    progress: AnalysisProgress | None,
    config: FileAnalysisConfig,
    settings: Settings,
    *,
    show_errors: bool = True,
    now: datetime | None = None,
) -> AnalysisStatus:
    """Describe what analysing a project's files is doing and last did.

    Args:
        progress: the saved progress, or None if nothing was ever analysed.
        config: the project's ``file_analysis:`` settings.
        settings: process settings, for the link to the Prefect run.
        show_errors: False leaves out the error text, which may name the backend.
        now: the current time (for tests).
    """
    now = now or utcnow()
    status = AnalysisStatus(schedule=config.schedule, next_at=next_time(config.schedule, now))
    if progress is None:
        return status
    status.state = analysis_state(progress, now)
    status.updated_at = progress.updated_at
    if progress.error:
        status.error = progress.error if show_errors else "The last run failed."
    status.flow_run_id = progress.flow_run_id
    if progress.flow_run_id:
        status.flow_run_url = flow_run_url(progress.flow_run_id, settings)
    if progress.last_result:
        status.last = AnalysisRunResult.model_validate(progress.last_result)
    if progress.pass_started_at is not None:
        status.started_at = progress.pass_started_at
        status.runs = progress.runs
        status.total = progress.total
        status.position = progress.position
        status.counts = counts = AnalysisCounts.model_validate(progress.counts or {})
        done = counts.analysed + counts.failed + counts.skipped
        status.percent = min(99, done * 100 // progress.total) if progress.total else None
    return status
