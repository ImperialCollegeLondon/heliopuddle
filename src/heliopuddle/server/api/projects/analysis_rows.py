"""``/projects/{project}/analysis/rows``: the rows of the analysis page (API-27)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from heliopuddle.server import models
from heliopuddle.server.api.deps import Ctx, require_project, requires
from heliopuddle.server.auth.principal import Principal
from heliopuddle.server.auth.roles import ROLE_OPERATOR, ROLE_READER
from heliopuddle.server.models import analysis as analysis_db
from heliopuddle.server.schemas import AnalysisRows, AnalysisRowsUpdate

router = APIRouter()
PATH = "/projects/{project}/analysis/rows"


def _project_id(session: Session, project: str) -> int:
    row = models.get_project(session, project)
    if row is None:
        raise HTTPException(status_code=404, detail=f"project {project!r} not found")
    return row.id


@router.get(PATH, response_model=AnalysisRows, dependencies=[Depends(requires(ROLE_READER))])
def get_analysis_rows(project: str, ctx: Ctx) -> AnalysisRows:
    """Return the rows that people set; none if the page has one per pattern."""
    require_project(ctx, project)
    with ctx.sessionmaker() as session:
        return analysis_db.get_display_rows(session, _project_id(session, project))


@router.put(PATH, response_model=AnalysisRows)
def set_analysis_rows(
    project: str,
    body: AnalysisRowsUpdate,
    ctx: Ctx,
    principal: Annotated[Principal, Depends(requires(ROLE_OPERATOR))],
) -> AnalysisRows:
    """Replace the rows, for everyone; an empty list goes back to one per pattern."""
    require_project(ctx, project)
    with ctx.write_session() as session:
        project_id = _project_id(session, project)
        analysis_db.set_display_rows(session, project_id, body.rows, principal.username)
    with ctx.sessionmaker() as session:
        return analysis_db.get_display_rows(session, project_id)
