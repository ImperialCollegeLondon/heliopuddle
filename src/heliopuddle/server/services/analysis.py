"""The file analysis flow: find out what is in new and changed files (ANA-01, ANA-07, ANA-08).

A run analyses the files that are new, changed or asked for, for at most
``HELIOPUDDLE_ANALYSIS_MAX_RUN_TIME``; if more are left, it starts the next
run. It is the least urgent work there is: one run at a time for all projects,
one file at a time, at the lowest CPU priority, without a lock on any storage
location, and it makes room as soon as another run cannot start.

See docs/design/analysis.md.
"""

from __future__ import annotations

from datetime import timedelta
from time import monotonic
from typing import Any, Literal, cast

from prefect import flow, get_run_logger
from prefect.runtime import flow_run

from heliopuddle.server.context import AppContext, get_context
from heliopuddle.server.database.orm import utcnow
from heliopuddle.server.models import analysis as analysis_db
from heliopuddle.server.models.run_state import RETRIES, RETRY_DELAY, short_error
from heliopuddle.server.schemas.analysis import AnalysisCounts
from heliopuddle.server.services.analysis_names import ANALYSIS_FLOW
from heliopuddle.server.services.analysis_run import AnalysisRun
from heliopuddle.server.services.analysis_submit import submit
from heliopuddle.server.services.index_models import StorageUnavailableError
from heliopuddle.server.services.rule_lookup import _project_id

LOOK_EVERY_S = 30.0
"""How often a run looks whether other work waits for its place."""
MAKE_ROOM = timedelta(minutes=1)
"""When the next run starts after one that made room, or if other projects may wait."""
LATE_WITHIN = timedelta(hours=1)
"""Runs that are late for longer do not wait for a place: nothing serves them."""
MORE_URGENT = (
    "index_storage_location",
    "verify_files",
    "delete_files",
    "run_rule",
    "run_rule_once",
    "reconcile",
)

Stopped = Literal["finished", "time", "made room", "failed"]


class AnalysisSummary(AnalysisCounts):
    """What a run returns. The counts cover all runs of the analysis so far."""

    project: str
    runs: int = 0
    stopped: Stopped = "finished"

    @property
    def remaining(self) -> bool:
        """Whether there is more to do."""
        return self.stopped != "finished"


@flow(name=ANALYSIS_FLOW, flow_run_name="analyse-{project}")
def analyse_files(project: str, attempt: int = 0) -> AnalysisSummary:
    """Analyse the project's new and changed files: their times, gaps and bad data.

    A file that cannot be analysed is reported on its page and does not stop
    the others. If a storage location does not answer, or anything else goes
    wrong, this run ends and another is scheduled 5 minutes later, up to three
    times. (With the retries of a flow, it would keep its place, and all other
    projects waiting.)

    Args:
        project: project name.
        attempt: how many runs in a row failed before this one.

    Returns:
        The counts so far.

    Raises:
        LookupError: the project is not in config.
        StorageUnavailableError: a storage location with files to analyse still does not
            answer at the last attempt.
        Exception: whatever else went wrong at the last attempt.
    """
    ctx = get_context()
    cfg = ctx.projects.get(project)
    if cfg is None:
        raise LookupError(f"project {project} is not in config")
    if cfg.file_analysis is None:
        get_run_logger().info("project %s does not set file_analysis: nothing to do", project)
        return AnalysisSummary(project=project)
    with ctx.sessionmaker() as session:
        project_id = _project_id(session, project)
        analysis_pass = analysis_db.unfinished_pass(session, project_id) or (
            analysis_db.AnalysisPass(started_at=utcnow())
        )
    run = AnalysisRun(
        ctx,
        project,
        project_id,
        cfg.file_analysis,
        analysis_pass,
        flow_run_id=str(flow_run.id) if flow_run.id else None,
    )
    stopped = _run(ctx, run, attempt)
    summary = AnalysisSummary(
        project=project, runs=analysis_pass.runs, stopped=stopped, **run.counts.model_dump()
    )
    get_run_logger().info(
        "analysis of %s %s after %d run(s): %d analysed, %d with issues, %d failed, %d skipped",
        project, "continues in the next run" if summary.remaining else "finished", summary.runs,
        summary.analysed, summary.with_issues, summary.failed, summary.skipped,
    )  # fmt: skip
    if summary.remaining:
        _start_next(run, stopped, attempt)
    return summary


def _run(ctx: AppContext, run: AnalysisRun, attempt: int) -> Stopped:
    try:
        run.count_files()
        run.save()
        stopped = _work(run)
        if stopped != "finished":
            run.save("waiting")
            return stopped
        run.require_storage()
        with ctx.write_session() as session:
            analysis_db.finish_pass(session, run.project_id, run.analysis_pass, run.flow_run_id)
        return "finished"
    except Exception as error:
        again = attempt < RETRIES
        try:
            run.save("retrying" if again else "failed", short_error(error))
        except Exception:
            get_run_logger().warning("the failure could not be recorded", exc_info=True)
        if not again:
            raise
        expected = isinstance(error, StorageUnavailableError)
        get_run_logger().warning(
            "%s; trying again in %s", short_error(error), RETRY_DELAY, exc_info=not expected
        )
        return "failed"


def _work(run: AnalysisRun) -> Stopped:
    """Analyse until nothing is left, the time is up or other work needs the place."""
    looked = monotonic()
    while files := run.next_files():
        for file_id in files:
            if run.out_of_time():
                return "time"
            if monotonic() - looked >= LOOK_EVERY_S:
                if _others_wait():
                    get_run_logger().info("other work waits for a place: making room")
                    return "made room"
                looked = monotonic()
            run.analyse(file_id)
    return "finished"


def _others_wait() -> bool:
    """Whether a more urgent run should have started, but found no place to run."""
    from prefect.client.orchestration import get_client
    from prefect.client.schemas.filters import (
        FlowFilter,
        FlowFilterName,
        FlowRunFilter,
        FlowRunFilterExpectedStartTime,
        FlowRunFilterState,
        FlowRunFilterStateName,
    )

    try:
        with get_client(sync_client=True) as client:
            late = client.read_flow_runs(
                flow_filter=FlowFilter(name=FlowFilterName(any_=list(MORE_URGENT))),
                flow_run_filter=FlowRunFilter(
                    state=FlowRunFilterState(name=FlowRunFilterStateName(any_=["Late"])),
                    expected_start_time=FlowRunFilterExpectedStartTime(
                        after_=cast(Any, utcnow() - LATE_WITHIN)
                    ),
                ),
                limit=1,
            )
        return bool(late)
    except Exception:
        get_run_logger().debug("could not look for waiting runs", exc_info=True)
        return False


def _start_next(run: AnalysisRun, stopped: Stopped, attempt: int) -> None:
    """Start the run that continues; if this fails, the next change or start does.

    Prefect lets a run that waits for its turn try again every 30 seconds. So the
    next run of this project starts a minute later if others may be waiting:
    else it would always be first.
    """
    others = any(
        cfg.file_analysis is not None
        for name, cfg in run.ctx.projects.items()
        if name != run.project
    )
    delay = MAKE_ROOM if stopped == "made room" or others else None
    if stopped == "failed":
        delay = RETRY_DELAY
    analysis_pass = run.analysis_pass
    started = int(analysis_pass.started_at.timestamp() * 1e6)
    try:
        submit(
            run.project,
            run.project_id,
            key=f"analysis-p{run.project_id}-{started}-{analysis_pass.runs}",
            at=utcnow() + delay if delay else None,
            attempt=attempt + 1 if stopped == "failed" else 0,
        )
    except Exception:
        get_run_logger().exception(
            "could not start the next run; the next change, index or start of the server does"
        )
