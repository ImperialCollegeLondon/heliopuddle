"""``GET /files/{file_id}/analysis``: what file analysis found in a file (API-26)."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from heliopuddle.server.api.deps import Ctx, file_project, requires
from heliopuddle.server.api.files._shared import read_file
from heliopuddle.server.auth.roles import ROLE_READER
from heliopuddle.server.models import analysis as analysis_db
from heliopuddle.server.schemas import FileAnalysisRead

router = APIRouter()


@router.get(
    "/files/{file_id}/analysis",
    response_model=FileAnalysisRead | None,
    dependencies=[Depends(requires(ROLE_READER, project_of=file_project))],
)
def get_file_analysis(file_id: int, ctx: Ctx) -> FileAnalysisRead | None:
    """Return the times, gaps and bad data found in a file; null if it was not analysed."""
    read_file(ctx, file_id)
    with ctx.sessionmaker() as session:
        return analysis_db.get_analysis(session, file_id)
