"""Submit background index, rule, reconcile and file analysis runs (API-04/API-10)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from heliopuddle.config.models import RuleSpec
from heliopuddle.server import models
from heliopuddle.server.api.deps import Ctx, get_principal, require_also, require_project, requires
from heliopuddle.server.api.errors import rule_errors
from heliopuddle.server.auth.principal import Principal
from heliopuddle.server.auth.roles import ROLE_DELETER, ROLE_OPERATOR
from heliopuddle.server.context import AppContext
from heliopuddle.server.models import analysis as analysis_db
from heliopuddle.server.schemas import AnalysisRunRequest, RunInfo, RunSubmission
from heliopuddle.server.services import rule_control, runs

router = APIRouter(tags=["runs"])


def removes_copies(spec: RuleSpec) -> bool:
    """Whether an unsaved rule can remove or replace copies (a delete, a move, an overwrite)."""
    return spec.action in ("delete", "move") or spec.options.overwrite


@router.post(
    "/projects/{project}/runs",
    dependencies=[Depends(requires(ROLE_OPERATOR))],
    status_code=202,
    response_model=RunInfo,
    responses={
        403: {
            "description": "A one-off delete, move or overwrite also needs hp-deleter "
            "on the project"
        },
        404: {"description": "Unknown project, storage location or configured rule"},
        409: {
            "description": "The storage location is inactive, the rule is disabled, "
            "or a reconcile is already unfinished"
        },
        422: {
            "description": "Invalid one-off specification, unsupported run overrides, "
            "a recent index without index.recent, an analysis without file_analysis "
            "or unknown reconcile rule names"
        },
        503: {"description": "The deployment is missing or Prefect is unreachable"},
    },
)
def submit_run(
    project: str,
    body: RunSubmission,
    ctx: Ctx,
    request: Request,
    principal: Annotated[Principal, Depends(get_principal)],
) -> RunInfo:
    """Submit a validated run without waiting for it.

    Index requests default to the first storage location and to all of it.
    Configured rules accept only mode and dry run; one-offs validate complete
    unsaved specs, including this project's storage-location references. A
    one-off that can remove or replace copies (delete, move or overwrite) also
    needs ``hp-deleter`` on the project, like ``DELETE /files/{id}`` (AUTH-07).
    """
    cfg = require_project(ctx, project)
    if body.kind == "reconcile":
        try:
            cfg.check_rule_names(body.rules, field="rules")
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        with rule_errors():
            return rule_control.submit_reconcile_run(ctx, project, body.verify, body.rules)
    if body.kind == "rule":
        with rule_errors():
            return rule_control.submit_rule_run(ctx, project, body.rule, body.mode, body.dry_run)
    if body.kind == "rule_once":
        if removes_copies(body.spec):
            require_also(request, ctx, principal, ROLE_DELETER, project)
        return _submit_rule_once(ctx, project, body.spec)
    if body.kind == "analysis":
        if cfg.file_analysis is None:
            raise HTTPException(
                status_code=422, detail=f"project {project!r} does not set file_analysis"
            )
        return _submit_analysis(ctx, project, body)
    name = body.storage_location or cfg.storage_locations[0].name
    with ctx.sessionmaker() as session:
        row = models.get_storage_location(session, project, name)
        if row is None:
            raise HTTPException(
                status_code=404, detail=f"storage location {name!r} not found in {project!r}"
            )
        if not row.active:
            raise HTTPException(
                status_code=409, detail=f"storage location {name!r} in {project!r} is inactive"
            )
    if body.scope == "recent" and cfg.index.recent is None:
        raise HTTPException(status_code=422, detail=f"project {project!r} sets no index.recent")
    try:
        return runs.submit_index_run(project, name, body.scope, settings=ctx.settings)
    except runs.RunSubmitError as e:
        raise HTTPException(status_code=503, detail=str(e)) from None


def _submit_analysis(ctx: AppContext, project: str, body: AnalysisRunRequest) -> RunInfo:
    """Mark the named files to be analysed again, then submit a run for them and all others."""
    with ctx.write_session() as session:
        row = models.get_project(session, project)
        if row is not None and (body.file_ids or body.path):
            unknown = analysis_db.unknown_files(session, row.id, body.file_ids or ())
            if unknown:
                raise HTTPException(status_code=404, detail=f"file {unknown[0]} not found")
            analysis_db.forget(session, row.id, file_ids=body.file_ids, path=body.path)
    if row is None:
        raise HTTPException(status_code=404, detail=f"project {project!r} not found")
    try:
        return runs.submit_analysis_run(project, row.id, settings=ctx.settings)
    except runs.RunSubmitError as e:
        raise HTTPException(status_code=503, detail=str(e)) from None


def _submit_rule_once(ctx: AppContext, project: str, spec: RuleSpec) -> RunInfo:
    """Validate an unsaved spec against this project's active storage locations, then submit it."""
    cfg = require_project(ctx, project)
    try:
        cfg.validate_rule(spec)
        with ctx.sessionmaker() as session:
            for name in (spec.source, spec.destination):
                if name is None:
                    continue
                location = models.get_storage_location(session, project, name)
                if location is None or not location.active:
                    raise ValueError(f"storage location {name!r} is not active in {project!r}")
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    with rule_errors():
        return runs.submit_rule_once(project, spec, settings=ctx.settings)
