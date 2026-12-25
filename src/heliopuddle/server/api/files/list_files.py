"""``GET /projects/{project}/files``: query a project's files (API-02)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import AfterValidator, Field

from heliopuddle.globs import MAX_GLOB_LENGTH
from heliopuddle.server import models
from heliopuddle.server.api.deps import (
    Ctx,
    require_project,
    requires,
)
from heliopuddle.server.auth.roles import ROLE_READER
from heliopuddle.server.models.files import Order
from heliopuddle.server.schemas import (
    AnalysisFilter,
    FileList,
    FileState,
)
from heliopuddle.server.schemas.analysis import MAX_LIST_PATHS

router = APIRouter()


def _utc(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC) if value.tzinfo else value
    except OverflowError:
        raise ValueError("the time is out of range") from None


Time = Annotated[datetime, AfterValidator(_utc)]


@router.get(
    "/projects/{project}/files",
    response_model=FileList,
    dependencies=[Depends(requires(ROLE_READER))],
)
def list_files(
    project: str,
    ctx: Ctx,
    path: Annotated[
        list[Annotated[str, Field(max_length=MAX_GLOB_LENGTH)]] | None,
        Query(
            max_length=MAX_LIST_PATHS,
            description="Path glob: '*' (one segment), '**' (any depth), '?'; repeat it for "
            "files that match any",
        ),
    ] = None,
    series_id: int | None = None,
    latest_only: bool = False,
    state: Annotated[
        list[FileState] | None,
        Query(
            description="Files with a copy in this state, or in any of the states when "
            "repeated (in storage_location if given)"
        ),
    ] = None,
    storage_location: Annotated[
        str | None, Query(description="Files with a (non-deleted) copy in this storage location")
    ] = None,
    content_date_from: Annotated[Time | None, Query(description="Inclusive")] = None,
    content_date_to: Annotated[Time | None, Query(description="Inclusive")] = None,
    include_deleted: bool = False,
    deleted_only: Annotated[
        bool, Query(description="Only deleted files (implies include_deleted)")
    ] = False,
    ignored_from_all_rules: bool | None = None,
    analysis: Annotated[
        list[AnalysisFilter] | None,
        Query(description="Files in which file analysis found this, or any of these if repeated"),
    ] = None,
    data_from: Annotated[
        Time | None,
        Query(
            description="Files with data at or after this time, as file analysis found; a file "
            "without known times counts by its content date"
        ),
    ] = None,
    data_to: Annotated[Time | None, Query(description="As data_from: at or before")] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    order: Annotated[Order, Query()] = "-created_at",
) -> FileList:
    """List a project's files matching every given filter (newest first by default)."""
    require_project(ctx, project)
    with ctx.sessionmaker() as session:
        files, total = models.list_files(
            session,
            project,
            path=path,
            series_id=series_id,
            latest_only=latest_only,
            state=state,
            storage_location=storage_location,
            content_date_from=content_date_from,
            content_date_to=content_date_to,
            include_deleted=include_deleted,
            deleted_only=deleted_only,
            ignored_from_all_rules=ignored_from_all_rules,
            analysis=analysis,
            data_from=data_from,
            data_to=data_to,
            limit=limit,
            offset=offset,
            order=order,
        )
        return FileList(
            items=[models.to_file_read(f) for f in files], total=total, limit=limit, offset=offset
        )
