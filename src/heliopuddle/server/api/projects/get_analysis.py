"""``GET /projects/{project}/analysis``: how file analysis stands in a project (API-26)."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from heliopuddle.server import models
from heliopuddle.server.api.deps import Ctx, CurrentPrincipal, require_project, requires
from heliopuddle.server.api.problems import sees_paths
from heliopuddle.server.auth.roles import ROLE_READER
from heliopuddle.server.models import analysis as analysis_db
from heliopuddle.server.schemas import ProjectAnalysis
from heliopuddle.server.services.analysis_status import analysis_status

router = APIRouter()


@router.get(
    "/projects/{project}/analysis",
    response_model=ProjectAnalysis,
    dependencies=[Depends(requires(ROLE_READER))],
)
def get_project_analysis(project: str, ctx: Ctx, principal: CurrentPrincipal) -> ProjectAnalysis:
    """Return what file analysis is doing, and what it found per file pattern and day."""
    config = require_project(ctx, project).file_analysis
    if config is None:
        return ProjectAnalysis(enabled=False)
    with ctx.sessionmaker() as session:
        row = models.get_project(session, project)
        if row is None:
            return ProjectAnalysis(enabled=True, paths_to_match=config.paths_to_match)
        groups, first_day, last_day = analysis_db.analysis_groups(
            session, row.id, [p.pattern for p in config.file_patterns]
        )
        return ProjectAnalysis(
            enabled=True,
            paths_to_match=config.paths_to_match,
            status=analysis_status(
                analysis_db.get_progress(session, row.id),
                config,
                ctx.settings,
                show_errors=sees_paths(principal),
            ),
            totals=analysis_db.analysis_totals(session, row.id),
            groups=groups,
            first_day=first_day,
            last_day=last_day,
        )
