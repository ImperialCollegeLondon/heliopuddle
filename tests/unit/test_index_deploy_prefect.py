"""Index deployments: concurrency limit races and a Prefect server."""

from __future__ import annotations

import threading
import types
import uuid
from typing import Any

import pytest
from prefect import flow

from heliopuddle.server.context import AppContext
from heliopuddle.server.services import deploy
from heliopuddle.server.services.deploy import (
    START_TAG,
    ServicesRunner,
    build_deployments,
    prepare_index_services,
    storage_location_ids,
    submit_index_runs,
    upsert_limit,
)
from heliopuddle.server.services.index_names import INDEX_DEPLOYMENT
from tests.unit._index_deploy_helpers import _no_reconcile_deployments, _project

_FIXTURES = (_no_reconcile_deployments,)  # referenced so ruff sees the imports used

pytestmark = pytest.mark.req("SVC-09")


def _unique(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:8]}"


# --- concurrency limits: creation races (SVC-18) -----------------------------------------


class _RacingLimits:
    """A client whose first create(s) lose a race against another process."""

    def __init__(self, conflicts: int, error: type[Exception] | None = None) -> None:
        self.conflicts = conflicts
        self.calls = 0
        self.error = error

    def upsert_global_concurrency_limit_by_name(self, name: str, limit: int) -> None:
        from prefect.exceptions import ObjectAlreadyExists

        self.calls += 1
        if self.error is not None:
            raise self.error("unrelated")
        if self.calls <= self.conflicts:
            raise ObjectAlreadyExists(http_exc=Exception("409"))


@pytest.mark.req("SVC-18")
def test_upsert_limit_rereads_after_losing_a_creation_race() -> None:
    client = _RacingLimits(conflicts=2)
    upsert_limit(client, "storage-location:p:s")  # type: ignore[arg-type]
    assert client.calls == 3

    always = _RacingLimits(conflicts=99)
    from prefect.exceptions import ObjectAlreadyExists

    with pytest.raises(ObjectAlreadyExists):
        upsert_limit(always, "storage-location:p:s")  # type: ignore[arg-type]
    assert always.calls == deploy.LIMIT_ATTEMPTS

    other = _RacingLimits(conflicts=0, error=OSError)
    with pytest.raises(OSError):
        upsert_limit(other, "storage-location:p:s")  # type: ignore[arg-type]
    assert other.calls == 1


@pytest.mark.req("SVC-18")
def test_http_409_counts_as_a_conflict() -> None:
    error = Exception("conflict")
    error.response = types.SimpleNamespace(status_code=409)  # type: ignore[attr-defined]
    assert deploy.is_conflict(error)  # pyright: ignore[reportPrivateUsage]
    assert not deploy.is_conflict(Exception("other"))  # pyright: ignore[reportPrivateUsage]


# --- against a Prefect server ---------------------------------------------------------


def _serve_once(deployments: list[Any]) -> None:
    """Register ``deployments`` with Prefect (nothing executes their runs)."""
    services = ServicesRunner(deployments, query_seconds=1)
    services.start()
    services.stop()


@flow(name="index_full")
def index_full(project: str, storage_location: str) -> None:
    """A flow of releases up to 0.3."""


@pytest.mark.usefixtures("prefect_harness")
@pytest.mark.req("SVC-13")
@pytest.mark.slow
def test_prepare_creates_limits_and_removes_what_is_not_in_config() -> None:
    from prefect.client.orchestration import get_client

    project = _unique("p")
    old = {
        project: _project(
            project,
            ["keep", "gone"],
            schedule="0 3 * * *",
            recent={"folders": ["{date:%Y}"], "schedule": "0 * * * *"},
        )
    }
    new = {project: _project(project, ["keep"], schedule="0 5 * * *")}
    ids = {(project, "keep"): (900, 901), (project, "gone"): (900, 902)}

    first = build_deployments(projects=old, ids=ids)
    legacy = index_full.to_deployment(name=f"index-full-p900-sl901-{project}-keep")
    _serve_once([*first, legacy])
    with get_client(sync_client=True) as client:
        assert len(client.read_deployment_by_name(INDEX_DEPLOYMENT).schedules) == 4

    second = build_deployments(projects=new, ids=ids)
    deleted = prepare_index_services(new, second)
    _serve_once(second)

    assert {d for d in deleted if project in d} == {f"index_full/{legacy.name}"}
    with get_client(sync_client=True) as client:
        assert legacy.name not in {d.name for d in client.read_deployments()}
        deployment = client.read_deployment_by_name(INDEX_DEPLOYMENT)
        (schedule,) = deployment.schedules
        assert schedule.slug == f"p900-sl901-{project}-keep-all"
        assert schedule.schedule.cron == "0 5 * * *"  # type: ignore[union-attr]
        assert schedule.parameters == {
            "project": project,
            "storage_location": "keep",
            "scope": "all",
        }
        limit = client.read_global_concurrency_limit_by_name(f"storage-location:{project}:keep")
        assert (limit.limit, limit.active) == (1, True)


@pytest.mark.usefixtures("prefect_harness")
@pytest.mark.req("SVC-13")
def test_a_schedule_paused_in_prefect_stays_paused_after_a_restart() -> None:
    from prefect.client.orchestration import get_client

    project = _unique("pause")
    projects = {project: _project(project, ["a"], schedule="0 3 * * *")}
    deployments = build_deployments(projects=projects, ids={(project, "a"): (910, 911)})
    prepare_index_services(projects, deployments)
    _serve_once(deployments)
    with get_client(sync_client=True) as client:
        deployment = client.read_deployment_by_name(INDEX_DEPLOYMENT)
        (schedule,) = deployment.schedules
        client.update_deployment_schedule(deployment.id, schedule.id, active=False)

    again = build_deployments(projects=projects, ids={(project, "a"): (910, 911)})
    prepare_index_services(projects, again)
    _serve_once(again)

    with get_client(sync_client=True) as client:
        (schedule,) = client.read_deployment_by_name(INDEX_DEPLOYMENT).schedules
    assert schedule.active is False


@pytest.mark.usefixtures("prefect_harness")
@pytest.mark.req("SVC-18")
def test_concurrent_prepares_both_succeed() -> None:
    from prefect.client.orchestration import get_client

    project = _unique("race")
    projects = {project: _project(project, ["a", "b", "c"])}
    stale = index_full.to_deployment(name=f"index-full-p0-sl0-{project}-stale")
    _serve_once([stale])
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    deleted: list[list[str]] = []

    def start() -> None:
        try:
            barrier.wait()
            deleted.append(prepare_index_services(projects, []))
        except BaseException as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=start) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == []
    assert f"index_full/{stale.name}" in {name for d in deleted for name in d}
    with get_client(sync_client=True) as client:
        assert stale.name not in {d.name for d in client.read_deployments()}
        for loc in ("a", "b", "c"):
            limit = client.read_global_concurrency_limit_by_name(
                f"storage-location:{project}:{loc}"
            )
            assert limit.limit == 1


@pytest.mark.usefixtures("prefect_harness")
@pytest.mark.req("SVC-10", "SVC-18")
def test_racing_starts_submit_one_run_per_storage_location(ctx: AppContext) -> None:
    from prefect.client.orchestration import get_client

    # A storage location unique to this test, so earlier runs do not count.
    sl_name = _unique("race")
    ctx.projects["demo"].storage_locations.append(
        ctx.projects["demo"].storage_locations[0].model_copy(update={"name": sl_name})
    )
    ctx.sync_config()
    ids = storage_location_ids(ctx)
    _serve_once(build_deployments(projects=ctx.projects, ids=ids))  # nothing executes the runs
    barrier = threading.Barrier(2)
    results: list[list[str]] = []

    def start() -> None:
        barrier.wait()
        results.append(submit_index_runs(ctx))

    threads = [threading.Thread(target=start) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    results.append(submit_index_runs(ctx))  # still waiting to start: not submitted again

    with get_client(sync_client=True) as client:
        runs = [client.read_flow_run(uuid.UUID(i)) for i in {i for r in results for i in r}]
    mine = [r for r in runs if r.parameters["storage_location"] == sl_name]
    assert len(mine) == 1, [r.idempotency_key for r in mine]
    assert mine[0].idempotency_key == f"index-sl{ids[('demo', sl_name)][1]}-g1"
    assert START_TAG in mine[0].tags
    assert mine[0].parameters == {"project": "demo", "storage_location": sl_name, "scope": "all"}
    assert results[-1] == []
