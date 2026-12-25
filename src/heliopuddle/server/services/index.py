"""The index flow: keep the DB in step with a storage location (SVC-03, SVC-23, SVC-35).

An *index* looks at every file of a storage location once. It may take many
*runs*: each works for at most ``HELIOPUDDLE_INDEX_MAX_RUN_TIME``, saves its
position every few seconds and, if work remains, starts the next run, which
continues there. The steps, in order:

1. ``prune``: drop copies the file patterns no longer select;
2. ``files``: list the store and compare every file with the DB;
3. ``expired``: repair expired operations;
4. ``removals``: record the copies that were not listed and are gone;
5. ``pending`` and ``deleting``: verify and delete again what was left halfway.

See docs/design/indexing.md.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from prefect import flow, get_run_logger
from prefect.artifacts import create_markdown_artifact
from prefect.runtime import flow_run

from heliopuddle.server.context import AppContext, get_context
from heliopuddle.server.database.engine import refresh_statistics
from heliopuddle.server.database.orm import utcnow
from heliopuddle.server.models import index as index_db
from heliopuddle.server.schemas.indexing import IndexCounts, IndexPhase, IndexScope
from heliopuddle.server.services.analysis_submit import trigger_analysis
from heliopuddle.server.services.concurrency import ensure_concurrency_limit, hp_concurrency
from heliopuddle.server.services.index_diff import Location, resolve_location
from heliopuddle.server.services.index_files import index_files
from heliopuddle.server.services.index_finish import (
    prune,
    remove_gone,
    repair_expired,
    retry_deleting,
    verify_pending,
)
from heliopuddle.server.services.index_models import IndexSummary, NothingToDo
from heliopuddle.server.services.index_names import (
    INDEX_DEPLOYMENT,
    INDEX_FLOW,
    index_parameters,
    storage_location_lock,
)
from heliopuddle.server.services.index_run import IndexRun, Step

STEPS: dict[IndexPhase, Step] = {
    "prune": prune,
    "files": index_files,
    "expired": repair_expired,
    "removals": remove_gone,
    "pending": verify_pending,
    "deleting": retry_deleting,
}
LOCK_WAIT = timedelta(minutes=1)
"""How long a run waits for a storage location that something else uses. Short: a
waiting run takes one of the few places for running flows."""
RETRY_AFTER = timedelta(minutes=5)
"""When a run that could not get the storage location is started again."""
LOCK_MARGIN = timedelta(minutes=6)
"""How long reconcile waits, on top of the time an index run works. Longer than the five
minutes after which Prefect frees the slot of a run that was killed."""


@flow(
    name=INDEX_FLOW,
    flow_run_name="index-{project}-{storage_location}-{scope}",
    retries=index_db.RETRIES,
    retry_delay_seconds=index_db.RETRY_DELAY.total_seconds(),
)
def index(
    project: str,
    storage_location: str,
    scope: IndexScope = "all",
    continues: str | None = None,
) -> IndexSummary:
    """Index a storage location: add, update and remove files to match the store (SVC-03).

    Continues the storage location's unfinished index if there is one, else
    starts a new one. Stops when the index is finished or the run's time is
    up; then the next run starts at once.

    A file that cannot be read "needs attention" and does not stop the index.
    If the run fails, such as when the storage location does not answer,
    Prefect tries it again three times, five minutes apart, from where it stopped.

    Args:
        project: project name.
        storage_location: storage location name.
        scope: ``all``, or ``recent`` for the ``index.recent`` folders only.
        continues: leave empty. A run passes it to the next one, so that each
            index is continued by one run at a time.

    Returns:
        The summary of the index so far.

    Raises:
        LookupError: if the storage location is not in config.
        ValueError: ``recent`` without ``index.recent`` in the project.
        StorageUnavailableError: if the storage location does not answer.
        StorageEmptyError: if it is empty although hp knows files there.
    """
    summary = run_index(project, storage_location, scope, continues=continues)
    # Only now: the storage location must be free for the next run.
    if summary.remaining:
        _start_run(summary, summary.next_run)
    elif summary.nothing_to_do == "in use":
        _start_run(summary, continues, later=True)
    trigger_analysis(get_context(), project)
    return summary


def index_to_the_end(project: str, storage_location: str) -> IndexSummary:
    """Index a whole storage location inside the calling flow, however long it takes (reconcile).

    Works in runs like :func:`index`, so others can use the storage location in
    between. Takes over an unfinished index, then does a whole one of its own:
    the files must have been looked at after this was called.

    Raises:
        RuntimeError: if any file failed, naming the first ones.
    """
    ctx, asked_at = get_context(), utcnow()
    while True:
        summary = run_index(project, storage_location, "all", take_over=True)
        if summary.nothing_to_do == "in use":
            raise RuntimeError(f"{project}/{storage_location} is in use by another run")
        with ctx.sessionmaker() as session:
            progress = index_db.get_index_progress(session, project, storage_location)
            last = progress and index_db.last_finished(session, progress.storage_location_id)
        if last and last.scope == "all" and last.started_at >= asked_at:
            break
    if last.counts.failed:
        first = "; ".join(f"{p.path}: {p.error}" for p in last.problems[:5])
        raise RuntimeError(f"{last.counts.failed} file(s) failed: {first}")
    return summary


def run_index(
    project: str,
    storage_location: str,
    scope: IndexScope = "all",
    *,
    continues: str | None = None,
    take_over: bool = False,
) -> IndexSummary:
    """Do one index run and return the summary of the index so far.

    Args:
        project: project name.
        storage_location: storage location name.
        scope: ``all`` or ``recent``.
        continues: only continue this index (:attr:`IndexPass.key`).
        take_over: continue an unfinished index even if its next run is on its way
            (which then finds nothing to do), and wait for as long as it takes.
    """
    ctx = get_context()
    loc = resolve_location(ctx, project, storage_location)
    if scope == "recent" and loc.project.index.recent is None:
        raise ValueError(f"project {project} has no index.recent folders")
    asked = _Asked(scope, utcnow(), continues, take_over)
    if _next_pass(ctx, loc, asked) == "busy":
        return _nothing(loc, scope, "busy")  # without waiting: it is being done
    lock = storage_location_lock(project, storage_location)
    ensure_concurrency_limit(lock)
    wait_s = (
        ctx.settings.index_max_run_time + LOCK_MARGIN if take_over else LOCK_WAIT
    ).total_seconds()
    try:
        with hp_concurrency(lock, timeout_seconds=wait_s):
            index_pass = _next_pass(ctx, loc, asked)
            if isinstance(index_pass, str):
                return _nothing(loc, scope, index_pass)
            summary = _run(ctx, loc, index_pass, retried=not take_over and _is_retried())
    except TimeoutError:
        return _nothing(loc, scope, "in use")
    _publish(summary)
    return summary


@dataclass(frozen=True)
class _Asked:
    """What a run was started for, and when."""

    scope: IndexScope
    at: datetime
    continues: str | None
    take_over: bool

    def is_covered_by(self, scope: IndexScope) -> bool:
        return scope in ("all", self.scope)


def _next_pass(ctx: AppContext, loc: Location, asked: _Asked) -> index_db.IndexPass | NothingToDo:
    """The unfinished index to continue, or a new one, or why there is nothing to do."""
    sl_id = loc.storage_location_id
    with ctx.sessionmaker() as session:
        index_pass = index_db.unfinished_pass(session, sl_id)
        last = index_db.last_finished(session, sl_id)
        carried_on = index_db.is_carried_on(session, sl_id, utcnow(), _flow_run_id())
        if asked.continues and not index_db.may_continue(session, sl_id, asked.continues):
            return "done"  # by another run
    if index_pass is not None and index_pass.scope == "recent" and not loc.project.index.recent:
        index_pass = None  # its folders are not in config any more
    if index_pass is not None and asked.is_covered_by(index_pass.scope):
        if carried_on and not asked.continues and not asked.take_over:
            return "busy"
        return index_pass
    if last and last.started_at >= asked.at and asked.is_covered_by(last.scope):
        return "done"  # while this run waited
    return index_db.IndexPass(scope=asked.scope, started_at=utcnow())


def _flow_run_id() -> str | None:
    return str(flow_run.id) if flow_run.id else None


def _is_retried() -> bool:
    """Whether Prefect tries this run again if it fails."""
    return bool(flow_run.id) and (flow_run.run_count or 0) <= index_db.RETRIES


def _run(
    ctx: AppContext, loc: Location, index_pass: index_db.IndexPass, *, retried: bool
) -> IndexSummary:
    run = IndexRun(
        ctx,
        loc,
        index_pass,
        max_run_time=ctx.settings.index_max_run_time,
        flow_run_id=_flow_run_id(),
    )
    run.save()
    get_run_logger().info(
        "index of %s/%s (%s): run %d, %s",
        loc.project.project, loc.config.name, index_pass.scope, index_pass.runs,
        f"continuing after {index_pass.cursor}" if index_pass.cursor else "from the start",
    )  # fmt: skip
    try:
        run.connect()
        finished = _work(run)
        if finished:
            _finish(run)
        else:
            run.pause()
    except Exception as error:
        _record_failure(run, error, "retrying" if retried else "failed")
        raise
    summary = IndexSummary(
        project=loc.project.project,
        storage_location=loc.config.name,
        scope=index_pass.scope,
        started_at=index_pass.started_at,
        runs=index_pass.runs,
        next_run=None if finished else index_pass.key,
        **run.counts.model_dump(),
    )
    _log_summary(summary)
    return summary


def _work(run: IndexRun) -> bool:
    """Do the steps from the saved one on; False if the run's time was up."""
    phases = list(STEPS)
    for phase in phases[phases.index(run.index_pass.phase) :]:
        if phase != run.index_pass.phase:
            run.start_phase(phase)
        if not STEPS[phase](run):
            return False
    return True


def _finish(run: IndexRun) -> None:
    run.confirm_storage()
    with run.ctx.write_session() as session:
        index_db.finish_index_pass(session, run.loc.storage_location_id, run.index_pass, run.mark)
    if run.index_pass.scope == "all":
        # It may have added many rows: let SQLite plan with them.
        refresh_statistics(run.ctx.engine)


def _record_failure(run: IndexRun, error: Exception, status: Literal["retrying", "failed"]) -> None:
    try:
        run.save(status, index_db.short_error(error))
    except Exception:
        get_run_logger().warning("index: the failure could not be recorded", exc_info=True)


WHY = {
    "busy": "an index of it is already going on, or waits to be tried again",
    "in use": "something else uses the storage location; another run tries again in 5 minutes",
    "done": "another run has done it",
}


def _nothing(loc: Location, scope: IndexScope, why: NothingToDo) -> IndexSummary:
    get_run_logger().info(
        "index of %s/%s (%s): nothing to do: %s",
        loc.project.project, loc.config.name, scope, WHY[why],
    )  # fmt: skip
    return IndexSummary(
        project=loc.project.project,
        storage_location=loc.config.name,
        scope=scope,
        nothing_to_do=why,
    )


def _start_run(summary: IndexSummary, continues: str | None, *, later: bool = False) -> None:
    """Start the run that continues an index, or one to try again ``later``.

    If this fails, the next scheduled run or start of the server continues.
    """
    from prefect.deployments import run_deployment

    project, storage_location, scope = summary.project, summary.storage_location, summary.scope
    # One next run per run, should this one be retried.
    key = f"index-{project}/{storage_location}-{continues}"
    when: datetime | None = None
    if later:  # however many runs could not get the storage location, one tries again
        slot = int(utcnow().timestamp() // RETRY_AFTER.total_seconds())
        when = utcnow() + RETRY_AFTER
        key = f"{key}-{scope}-{slot}"
    try:
        run_deployment(
            INDEX_DEPLOYMENT,
            parameters=index_parameters(project, storage_location, scope, continues),
            scheduled_time=when,
            idempotency_key=key,
            timeout=0,
            as_subflow=False,
        )
    except Exception:
        get_run_logger().exception(
            "index: could not start the next run; the next scheduled run or start continues"
        )


# --- reporting ------------------------------------------------------------------


def _log_summary(summary: IndexSummary) -> None:
    counts = ", ".join(
        f"{getattr(summary, name)} {name}" for name in IndexCounts.model_fields
        if name == "listed" or getattr(summary, name)
    )  # fmt: skip
    get_run_logger().info(
        "index of %s/%s (%s) %s after %d run(s): %s",
        summary.project, summary.storage_location, summary.scope,
        "continues in the next run" if summary.remaining else "finished", summary.runs, counts,
    )  # fmt: skip


def _artifact_key(project: str, storage_location: str) -> str:
    key = re.sub(r"[^a-z0-9-]+", "-", f"index-{project}-{storage_location}".lower())
    return re.sub(r"-{2,}", "-", key).strip("-")


def _publish(summary: IndexSummary) -> None:
    rows = "\n".join(f"| {name} | {getattr(summary, name)} |" for name in IndexCounts.model_fields)
    status = "continues in the next run" if summary.remaining else "finished"
    try:
        create_markdown_artifact(
            markdown=(
                f"# Index of {summary.project}/{summary.storage_location} ({summary.scope})\n\n"
                f"Status: {status}. Started: {summary.started_at}. Runs: {summary.runs}.\n\n"
                f"| count | so far |\n|---|---|\n{rows}\n"
            ),
            key=_artifact_key(summary.project, summary.storage_location),
            description="index summary",
        )
    except Exception:  # only a report: it must not stop the next run
        get_run_logger().warning("index: the summary was not published", exc_info=True)
