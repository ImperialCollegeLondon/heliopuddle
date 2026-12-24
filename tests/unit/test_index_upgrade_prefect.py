"""What a new release does with what an older one, or an operator, left in Prefect (SVC-18)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from prefect import flow
from prefect.client.orchestration import get_client
from prefect.client.schemas.objects import State, StateType
from prefect.deployments import run_deployment

from heliopuddle.server.services.deploy import build_deployments, prepare_index_services
from heliopuddle.server.services.deploy_runner import ServicesRunner
from heliopuddle.server.services.index_names import INDEX_DEPLOYMENT
from tests.unit._index_deploy_helpers import _no_reconcile_deployments, _project

_FIXTURES = (_no_reconcile_deployments,)  # referenced so ruff sees the imports used

pytestmark = [pytest.mark.req("SVC-09"), pytest.mark.usefixtures("prefect_harness")]


def _serve(deployments: list[Any]) -> None:
    services = ServicesRunner(deployments, query_seconds=60)
    services.start()
    services.stop()


@flow(name="index_full")
def index_full(project: str, storage_location: str) -> None:
    """A flow of releases up to 0.3."""


def test_the_waiting_runs_of_old_deployments_are_cancelled() -> None:
    project = f"old{uuid.uuid4().hex[:8]}"
    legacy = index_full.to_deployment(name=f"index-full-p1-sl1-{project}-a")
    _serve([legacy])
    states = {
        "queued": State(type=StateType.SCHEDULED, name="AwaitingConcurrencySlot"),
        "starting": State(type=StateType.PENDING),
    }
    with get_client(sync_client=True) as client:
        runs = {}
        for name, state in states.items():
            run: Any = run_deployment(
                f"index_full/{legacy.name}",
                parameters={"project": project, "storage_location": "a"},
                timeout=0,
                as_subflow=False,
            )
            client.set_flow_run_state(run.id, state, force=True)
            runs[name] = run.id
        projects = {project: _project(project, ["a"], schedule="0 3 * * *")}
        prepare_index_services(
            projects, build_deployments(projects=projects, ids={(project, "a"): (1, 1)})
        )
        after = {name: client.read_flow_run(run_id).state for name, run_id in runs.items()}
    assert {name: state.type for name, state in after.items() if state} == {
        "queued": StateType.CANCELLED,
        "starting": StateType.CANCELLED,
    }


def test_a_deployment_paused_in_prefect_stays_paused_after_a_restart() -> None:
    project = f"pause{uuid.uuid4().hex[:8]}"
    projects = {project: _project(project, ["a"], schedule="0 3 * * *")}

    def start() -> bool:
        deployments = build_deployments(projects=projects, ids={(project, "a"): (920, 921)})
        prepare_index_services(projects, deployments)
        _serve(deployments)
        with get_client(sync_client=True) as client:
            return client.read_deployment_by_name(INDEX_DEPLOYMENT).paused

    assert start() is False
    with get_client(sync_client=True) as client:
        client.pause_deployment(client.read_deployment_by_name(INDEX_DEPLOYMENT).id)
    assert start() is True
    with get_client(sync_client=True) as client:  # for the tests that share this server
        client.resume_deployment(client.read_deployment_by_name(INDEX_DEPLOYMENT).id)
    assert start() is False
