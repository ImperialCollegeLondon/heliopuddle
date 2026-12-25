"""``GET /projects/{project}/analysis``: how file analysis stands in a project (API-26)."""

from __future__ import annotations

from datetime import date
from typing import Annotated

from annotated_types import Ge, Le
from fastapi import APIRouter, Depends, HTTPException, Query

from heliopuddle.server import models
from heliopuddle.server.api.deps import Ctx, CurrentPrincipal, require_project, requires
from heliopuddle.server.api.problems import sees_paths
from heliopuddle.server.auth.roles import ROLE_READER
from heliopuddle.server.models import analysis as analysis_db
from heliopuddle.server.schemas import AnalysisGroup, ProjectAnalysis
from heliopuddle.server.schemas.analysis import FIRST_DAY, LAST_DAY
from heliopuddle.server.services.analysis_status import analysis_status

router = APIRouter()

Day = Annotated[date, Ge(FIRST_DAY), Le(LAST_DAY)]


@router.get(
    "/projects/{project}/analysis",
    response_model=ProjectAnalysis,
    dependencies=[Depends(requires(ROLE_READER))],
)
def get_project_analysis(
    project: str,
    ctx: Ctx,
    principal: CurrentPrincipal,
    data_from: Annotated[Day | None, Query(description="First day of data (UTC)")] = None,
    data_to: Annotated[Day | None, Query(description="Last day of data, included")] = None,
    all_time: Annotated[bool, Query(description="Every file, in place of a period")] = False,
    status_only: bool = False,
) -> ProjectAnalysis:
    """Return what file analysis is doing, and what it found in a period, per row and day.

    Without a period these are the last 90 days, or, if they have no data, the 90
    days up to the latest that has. ``status_only`` leaves out what it found, which
    takes longer to add up.
    """
    if data_from and data_to and data_from > data_to:
        raise HTTPException(status_code=422, detail="data_from is after data_to")
    config = require_project(ctx, project).file_analysis
    if config is None:
        return ProjectAnalysis(enabled=False)
    with ctx.sessionmaker() as session:
        row = models.get_project(session, project)
        if row is None:
            return ProjectAnalysis(enabled=True, paths_to_match=config.paths_to_match)
        answer = ProjectAnalysis(
            enabled=True,
            paths_to_match=config.paths_to_match,
            status=analysis_status(
                analysis_db.get_progress(session, row.id),
                config,
                ctx.settings,
                show_errors=sees_paths(principal),
            ),
        )
        if not status_only:
            chosen = analysis_db.get_display_rows(session, row.id).rows
            answer.customised = bool(chosen)
            globs = [p.pattern for p in config.file_patterns] or config.paths_to_match
            patterns = [AnalysisGroup(name=g, paths=[g]) for g in dict.fromkeys(globs)]
            analysis_db.add_figures(
                session,
                row.id,
                answer,
                rows=[AnalysisGroup(**row.model_dump()) for row in chosen] or patterns,
                wanted=analysis_db.Wanted(data_from, data_to, all_time),
            )
        return answer
