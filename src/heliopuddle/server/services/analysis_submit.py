"""Start file analysis: after file changes, on start, on request, and for the next run (ANA-07).

Every way to start one ends in :func:`submit`, which creates a run only if none
of the project waits to start: a waiting run finds everything that changed
until it starts. So there is at most one run going on and one waiting per
project, however many files change.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Collection, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from heliopuddle.server.database.orm import utcnow
from heliopuddle.server.models import analysis as analysis_db
from heliopuddle.server.services.analysis_names import ANALYSIS_DEPLOYMENT, project_tag
from heliopuddle.server.services.rule_lookup import _project_id

if TYPE_CHECKING:
    from prefect.client.orchestration import SyncPrefectClient
    from prefect.client.schemas.objects import FlowRun
    from sqlalchemy.orm import Session

    from heliopuddle.server.context import AppContext

logger = logging.getLogger(__name__)

SLOT = timedelta(minutes=1)
"""Changes within one slot start one run, at its end."""
PENDING_LIMIT = timedelta(minutes=5)
"""A run that has been about to start for longer died with an earlier server."""

BATCH = 500
"""Rows written in one transaction."""

_last_slot: dict[tuple[str, int], int] = {}
_lock = threading.Lock()


def waiting_run(client: SyncPrefectClient, project_id: int) -> FlowRun | None:
    """The project's submitted run that has not started yet, or None."""
    from prefect.client.schemas.filters import (
        FlowRunFilter,
        FlowRunFilterState,
        FlowRunFilterStateType,
        FlowRunFilterTags,
    )
    from prefect.client.schemas.objects import StateType

    runs = client.read_flow_runs(
        flow_run_filter=FlowRunFilter(
            tags=FlowRunFilterTags(all_=[project_tag(project_id)]),
            state=FlowRunFilterState(
                type=FlowRunFilterStateType(any_=[StateType.SCHEDULED, StateType.PENDING])
            ),
        )
    )
    for run in runs:
        state = run.state
        if state is None:
            continue
        if state.type != StateType.PENDING or utcnow() - state.timestamp < PENDING_LIMIT:
            return run
    return None


def submit(
    project: str,
    project_id: int,
    *,
    key: str | None = None,
    at: datetime | None = None,
    attempt: int = 0,
) -> FlowRun:
    """Submit an analysis run of a project, unless one waits to start already.

    Args:
        project: project name.
        project_id: its DB id.
        key: the idempotency key, so that racing processes create one run.
        at: when it should start; None for now.
        attempt: how many runs in a row failed before it.

    Returns:
        The new run, or the waiting one.

    Raises:
        prefect.exceptions.ObjectNotFound: the deployment is not registered.
    """
    from prefect.client.orchestration import get_client
    from prefect.states import Scheduled

    from heliopuddle.server.services.rule_prefect import _prefect_requests

    with _prefect_requests(), get_client(sync_client=True) as client:
        waiting = waiting_run(client, project_id)
        if waiting is not None:
            return waiting
        deployment = client.read_deployment_by_name(ANALYSIS_DEPLOYMENT)
        return client.create_flow_run_from_deployment(
            deployment.id,
            parameters={"project": project} | ({"attempt": attempt} if attempt else {}),
            state=Scheduled(scheduled_time=at),
            tags=[project_tag(project_id)],
            idempotency_key=key,
        )


def trigger_analysis(
    ctx: AppContext, project: str, file_ids: Collection[int] | None = None
) -> bool:
    """Start an analysis within a minute if there is anything to analyse (best effort).

    While one is running, the new one waits for it to end: it may have looked
    at these files before they changed.

    Args:
        ctx: the app context.
        project: project name.
        file_ids: the files that changed; None looks at all.

    Returns:
        Whether a run was submitted, or waits already.
    """
    cfg = ctx.projects.get(project)
    if cfg is None or cfg.file_analysis is None:
        return False
    now = utcnow()
    slot = int(now.timestamp() // SLOT.total_seconds())
    try:
        with ctx.sessionmaker() as session:
            project_id = _project_id(session, project)
            if not analysis_db.files_to_analyse(
                session, project_id, cfg.file_analysis, file_ids=file_ids, limit=1
            ):
                return False
        memo = (ctx.settings.resolved_database_url, project_id)
        with _lock:
            if _last_slot.get(memo) == slot:
                return True
        at = datetime.fromtimestamp((slot + 1) * SLOT.total_seconds(), tz=now.tzinfo)
        key = f"analysis-p{project_id}-{slot}"
        run = submit(project, project_id, key=key, at=at)
        if run.idempotency_key == key:  # an older one may start before this slot ends
            with _lock:
                _last_slot[memo] = slot
        return True
    except Exception as error:
        logger.warning(
            "Could not start the file analysis of %s; the next change, index or start of the "
            "server does: %s: %s", project, type(error).__name__, error,
        )  # fmt: skip
        return False


def ask_for_files(
    ctx: AppContext, project_id: int, file_ids: Collection[int], path: str | None
) -> None:
    """Have the next run analyse these files again, and those matching the glob, before others."""
    with ctx.sessionmaker() as session:
        rows = analysis_db.rows_to_ask_for(session, project_id, file_ids=file_ids, path=path)
    _in_batches(ctx, rows, lambda s, batch: analysis_db.mark(s, batch, analysis_db.ASKED_FOR))


def submit_analysis_runs(ctx: AppContext) -> None:
    """Start what is to be analysed when the server starts, such as after a changed config.

    First drops the analyses of files that the config no longer selects, and marks
    those made with other settings as out of date. Failures are logged, not raised.
    """
    for project in sorted(ctx.projects):
        try:
            _apply_config(ctx, project)
        except Exception:
            logger.exception("Could not bring the file analyses of project %s up to date", project)
        trigger_analysis(ctx, project)


def _apply_config(ctx: AppContext, project: str) -> None:
    config = ctx.projects[project].file_analysis
    with ctx.sessionmaker() as session:
        project_id = _project_id(session, project)
        dropped = analysis_db.rows_not_selected(session, project_id, config)
        old = analysis_db.rows_with_old_settings(session, project_id, config) if config else []
    _in_batches(ctx, dropped, analysis_db.drop)
    _in_batches(ctx, old, lambda s, batch: analysis_db.mark(s, batch, analysis_db.OLD_SETTINGS))
    if dropped:
        logger.info("%s: dropped %d analyses of files not in config", project, len(dropped))
    with ctx.write_session() as session:
        if config is None:
            analysis_db.forget_progress(session, project_id)
        else:
            analysis_db.mark_interrupted(session, project_id)


def _in_batches(
    ctx: AppContext, rows: Sequence[int], write: Callable[[Session, Sequence[int]], None]
) -> None:
    """Write in short transactions: others must not wait for thousands of rows."""
    for start in range(0, len(rows), BATCH):
        with ctx.write_session() as session:
            write(session, rows[start : start + BATCH])
