"""The unfinished analysis of a project, carried over its runs, and the last result (ANA-08)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from sqlalchemy.orm import Session

from heliopuddle.server.database.orm import AnalysisProgress, utcnow
from heliopuddle.server.models.run_state import shown_state
from heliopuddle.server.schemas.analysis import AnalysisCounts, AnalysisRunResult
from heliopuddle.server.schemas.indexing import IndexState


@dataclass
class AnalysisPass:
    """One analysis of a project's new and changed files, over all the runs it takes."""

    started_at: datetime
    runs: int = 0
    total: int = 0
    position: str | None = None
    counts: AnalysisCounts = field(default_factory=AnalysisCounts)


def get_progress(session: Session, project_id: int) -> AnalysisProgress | None:
    """A project's progress row, or None if nothing was ever analysed."""
    return session.get(AnalysisProgress, project_id)


def analysis_state(progress: AnalysisProgress | None, now: datetime) -> IndexState:
    """What analysing the project's files is doing."""
    return shown_state(progress.status, progress.updated_at, now) if progress else "never"


def unfinished_pass(session: Session, project_id: int) -> AnalysisPass | None:
    """The project's unfinished analysis, or None."""
    row = get_progress(session, project_id)
    if row is None or row.pass_started_at is None:
        return None
    return AnalysisPass(
        started_at=row.pass_started_at,
        runs=row.runs,
        total=row.total,
        position=row.position,
        counts=AnalysisCounts.model_validate(row.counts or {}),
    )


def save_pass(
    session: Session,
    project_id: int,
    analysis: AnalysisPass,
    flow_run_id: str | None,
    status: Literal["running", "waiting", "retrying", "failed"] = "running",
    error: str | None = None,
) -> None:
    """Save how far the unfinished analysis is."""
    row = _row(session, project_id)
    row.pass_started_at = analysis.started_at
    row.runs = analysis.runs
    row.total = analysis.total
    row.position = analysis.position
    row.counts = analysis.counts.model_dump()
    row.status = status
    row.flow_run_id = flow_run_id
    row.updated_at = utcnow()
    row.error = error


def finish_pass(
    session: Session, project_id: int, analysis: AnalysisPass, flow_run_id: str | None
) -> None:
    """Record a finished analysis and forget its progress."""
    row = _row(session, project_id)
    now = utcnow()
    result = AnalysisRunResult(
        started_at=analysis.started_at,
        finished_at=now,
        runs=analysis.runs,
        counts=analysis.counts,
    )
    row.last_result = result.model_dump(mode="json")
    row.pass_started_at = row.position = row.counts = row.error = None
    row.runs = row.total = 0
    row.status = "finished"
    row.flow_run_id = flow_run_id
    row.updated_at = now


def _row(session: Session, project_id: int) -> AnalysisProgress:
    row = session.get(AnalysisProgress, project_id, with_for_update=True)
    if row is None:
        row = AnalysisProgress(project_id=project_id)
        session.add(row)
    return row
