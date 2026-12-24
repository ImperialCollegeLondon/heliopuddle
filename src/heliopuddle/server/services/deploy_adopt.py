"""Index storage locations as soon as the server runs, without waiting for a schedule (SVC-10).

After serving, :func:`submit_index_runs` submits an index run for each storage
location that was never fully indexed (which adopts the files already there) or
whose index is unfinished. :func:`submit_index_run_now` does the same for one
storage location whose block-resolved root moved while serving (STO-19). A
Prefect idempotency key makes racing starts create one run.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from heliopuddle.server.services.deploy_state import IndexTarget, storage_locations_to_index
from heliopuddle.server.services.index_names import INDEX_DEPLOYMENT, INDEX_FLOW, index_parameters

if TYPE_CHECKING:
    from prefect.client.orchestration import SyncPrefectClient
    from prefect.client.schemas.objects import FlowRun

    from heliopuddle.server.context import AppContext

logger = logging.getLogger("heliopuddle.server.services.deploy")

START_TAG = "heliopuddle-index-on-start"
"""Tag of the index runs submitted on start."""

HISTORY_LIMIT = 50
"""Earlier runs of a storage location read to choose the next idempotency key."""
PENDING_LIMIT = timedelta(minutes=5)
"""A run that has been about to start for longer died with an earlier server."""


def _start_tag(storage_location_id: int) -> str:
    return f"{START_TAG}-{storage_location_id}"


def _will_start(run: FlowRun) -> bool:
    """Whether ``run`` was submitted, has not started, and still can."""
    state = run.state
    if state is None or state.type.value not in ("SCHEDULED", "PENDING"):
        return False
    return state.type.value == "SCHEDULED" or datetime.now(UTC) - state.timestamp < PENDING_LIMIT


def choose_start_key(client: SyncPrefectClient, storage_location_id: int) -> tuple[str, bool]:
    """Choose the idempotency key of a storage location's next run on start (SVC-18).

    Keys are ``index-sl<id>-g<generation>``; the generation comes from the
    Prefect run history, so no DB counter is needed. A run that has not started
    yet gives its key again, so submitting is a no-op that returns that run.
    Otherwise it is one more than the highest so far. Every process
    starting at the same time computes the same key, so Prefect creates one
    run. A run shown as running does not count: it may have died with the
    previous server, and if it did not, the new one finds the storage
    location busy and leaves it to it.

    Returns:
        The key, and True if it is that of a run that has not started.
    """
    from prefect.client.schemas.filters import (
        FlowFilter,
        FlowFilterName,
        FlowRunFilter,
        FlowRunFilterTags,
    )
    from prefect.client.schemas.sorting import FlowRunSort

    runs = client.read_flow_runs(
        flow_filter=FlowFilter(name=FlowFilterName(any_=[INDEX_FLOW])),
        flow_run_filter=FlowRunFilter(
            tags=FlowRunFilterTags(all_=[_start_tag(storage_location_id)])
        ),
        sort=FlowRunSort.EXPECTED_START_TIME_DESC,
        limit=HISTORY_LIMIT,
    )
    pattern = re.compile(rf"^index-sl{storage_location_id}-g(\d+)$")
    highest = 0
    for run in runs:
        match = pattern.match(run.idempotency_key or "")
        if match is None:
            continue
        if _will_start(run):
            return match.group(0), True
        highest = max(highest, int(match.group(1)))
    return f"index-sl{storage_location_id}-g{highest + 1}", False


def submit_index_runs(
    ctx: AppContext,
    client: SyncPrefectClient | None = None,
    run: Callable[..., Any] | None = None,
) -> list[str]:
    """Submit a run for each storage location never fully indexed or with an unfinished index.

    Called once the deployments are served. Failures are logged, not raised:
    the schedule or the next start tries again.

    Args:
        ctx: the app context (its database is only read).
        client: a Prefect client (default: a new one for the current API).
        run: submits a run (default :func:`prefect.deployments.run_deployment`).

    Returns:
        The ids of the newly submitted flow runs.
    """
    if client is None:
        from prefect.client.orchestration import get_client

        with get_client(sync_client=True) as new_client:
            return submit_index_runs(ctx, new_client, run)
    submitted = [_submit_one(client, run, target) for target in storage_locations_to_index(ctx)]
    ids = [flow_run_id for flow_run_id in submitted if flow_run_id is not None]
    logger.info("Index runs submitted on start: %d", len(ids))
    return ids


def submit_index_run_now(
    project: str,
    storage_location: str,
    storage_location_id: int,
    *,
    client: SyncPrefectClient | None = None,
    run: Callable[..., Any] | None = None,
) -> str | None:
    """Submit an index run of one storage location now (SVC-12, STO-19).

    Used when a block-configured storage location's root moves while the
    server runs: its copies were reset to pending and its index progress
    dropped, so an index re-checks them without waiting for a restart.
    Processes that see the same move create one run. Failures are logged, not
    raised.

    Returns:
        The id of the newly submitted flow run, or None (already submitted, or failed).
    """
    target = IndexTarget(project, storage_location, storage_location_id, "all")
    if client is not None:
        return _submit_one(client, run, target)
    from prefect.client.orchestration import get_client

    try:
        with get_client(sync_client=True) as new_client:
            return _submit_one(new_client, run, target)
    except Exception as e:
        logger.error(
            "Submitting the index run of %s/%s failed: %s: %s",
            project, storage_location, type(e).__name__, e,
        )  # fmt: skip
        return None


def _submit_one(
    client: SyncPrefectClient, run: Callable[..., Any] | None, target: IndexTarget
) -> str | None:
    """Submit one run unless one is waiting to start; the new flow run id, or None."""
    if run is None:
        from functools import partial

        from prefect.deployments import run_deployment

        # the blocking variant, even in a thread that has an event loop
        run = partial(cast(Any, run_deployment), _sync=True)
    project, sl = target.project, target.storage_location
    try:
        key, waiting = choose_start_key(client, target.storage_location_id)
        if waiting:
            logger.info("An index run of %s/%s is already submitted (%s)", project, sl, key)
            return None
        flow_run = run(
            INDEX_DEPLOYMENT,
            parameters=index_parameters(project, sl, target.scope, target.continues),
            idempotency_key=key,
            timeout=0,
            tags=[START_TAG, _start_tag(target.storage_location_id)],
            as_subflow=False,
        )
    except Exception as e:
        logger.error(
            "Submitting the index run of %s/%s failed: %s: %s", project, sl, type(e).__name__, e
        )
        return None
    logger.info("Submitted an index run of %s/%s (flow run %s, key %s)",
                project, sl, flow_run.id, key)  # fmt: skip
    return str(flow_run.id)
