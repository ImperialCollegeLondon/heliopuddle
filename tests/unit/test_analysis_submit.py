"""Starting file analysis: triggers, one waiting run, the deployment (ANA-07, ANA-08)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import utcnow
from heliopuddle.server.services import analysis_submit, rule_notify
from heliopuddle.server.services.analysis_names import ANALYSIS_DEPLOYMENT, project_tag
from heliopuddle.server.services.analysis_submit import (
    submit,
    submit_analysis_runs,
    trigger_analysis,
    waiting_run,
)
from heliopuddle.server.services.deploy import build_deployments, storage_location_ids
from heliopuddle.server.services.deploy_analysis import prepare_analysis_services
from heliopuddle.server.services.index import index
from tests.unit._analysis_helpers import config, seconds, write_csv
from tests.unit._index_helpers import put


@pytest.fixture
def submitted(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, Any]]]:
    runs: list[dict[str, Any]] = []

    def fake(project: str, project_id: int, *, key: str | None = None, at: Any = None) -> Any:
        runs.append({"project": project, "key": key, "at": at})
        return SimpleNamespace(id=uuid.uuid4(), idempotency_key=key)

    monkeypatch.setattr(analysis_submit, "submit", fake)
    analysis_submit._last_slot.clear()
    yield runs
    analysis_submit._last_slot.clear()


@pytest.fixture
def demo(ctx: AppContext) -> AppContext:
    ctx.projects["demo"].file_analysis = config("v")
    return ctx


def add(store: Path, path: str = "a.csv") -> None:
    put(store, path, write_csv(store / path, seconds(0, 1), v=[1, 2]).read_bytes())


@pytest.mark.req("ANA-07")
@pytest.mark.usefixtures("inline_prefect")
def test_an_index_that_finds_files_starts_an_analysis(
    demo: AppContext, store: Path, submitted: list[dict[str, Any]]
) -> None:
    index.fn("demo", "primary")
    assert submitted == []  # nothing to analyse
    add(store)
    index.fn("demo", "primary")
    for thread in analysis_submit.threading.enumerate():
        if thread.name == "hp-rule-notify":
            thread.join()
    assert submitted
    assert {s["project"] for s in submitted} == {"demo"}
    assert timedelta() < submitted[0]["at"] - utcnow() <= timedelta(minutes=1)


@pytest.mark.req("ANA-07")
@pytest.mark.usefixtures("inline_prefect")
def test_many_changes_in_a_minute_start_one_run(
    demo: AppContext,
    store: Path,
    submitted: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [utcnow().replace(second=10)]
    monkeypatch.setattr(analysis_submit, "utcnow", lambda: now[0])
    add(store)
    with monkeypatch.context() as patch:
        patch.setattr(rule_notify, "trigger_analysis", lambda *a: False)
        patch.setattr("heliopuddle.server.services.index.trigger_analysis", lambda *a: False)
        index.fn("demo", "primary")
    assert trigger_analysis(demo, "demo")
    assert trigger_analysis(demo, "demo", [1])
    assert len(submitted) == 1
    now[0] += timedelta(minutes=1)
    assert trigger_analysis(demo, "demo")
    assert len({s["key"] for s in submitted}) == 2
    assert not trigger_analysis(demo, "demo", [999])  # not a file to analyse


@pytest.mark.req("ANA-07")
def test_notifications_reach_file_analysis_in_a_project_without_rules(
    demo: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[Any] = []
    monkeypatch.setattr(rule_notify, "trigger_analysis", lambda ctx, *a: asked.append(a))
    rule_notify.notify_file_changes(demo, "demo", [3, 3])
    for thread in analysis_submit.threading.enumerate():
        if thread.name == "hp-rule-notify":
            thread.join()
    assert asked == [("demo", (3,))]


@pytest.mark.req("ANA-07")
@pytest.mark.usefixtures("inline_prefect")
def test_prefect_out_of_reach_does_not_break_the_caller(demo: AppContext, store: Path) -> None:
    add(store)
    index.fn("demo", "primary")
    assert trigger_analysis(demo, "demo") is False
    submit_analysis_runs(demo)  # logs it


@pytest.mark.req("ANA-07")
def test_a_project_without_the_setting_is_never_triggered(
    ctx: AppContext, submitted: list[dict[str, Any]]
) -> None:
    assert trigger_analysis(ctx, "demo") is False
    assert trigger_analysis(ctx, "nope") is False
    submit_analysis_runs(ctx)
    assert submitted == []


@pytest.mark.req("ANA-08")
def test_the_deployment(demo: AppContext) -> None:
    demo.projects["demo"].file_analysis = config(schedule="0 3 * * *")
    deployments = build_deployments(projects=demo.projects, ids=storage_location_ids(demo))
    (found,) = [d for d in deployments if d.flow_name == "analyse_files"]
    assert found.concurrency_limit == 1
    assert [s.slug for s in found.schedules or []] == ["p1-demo"]
    demo.projects["demo"].file_analysis = None
    deployments = build_deployments(projects=demo.projects, ids=storage_location_ids(demo))
    assert "analyse_files" not in {d.flow_name for d in deployments}


@pytest.mark.req("ANA-07", "ANA-08")
def test_at_most_one_run_waits_per_project(demo: AppContext, prefect_harness: None) -> None:
    from prefect.client.orchestration import get_client
    from prefect.client.schemas.objects import StateType
    from prefect.exceptions import ObjectNotFound
    from prefect.states import Completed, Pending, Running

    demo.projects["demo"].file_analysis = config(schedule="0 3 * * *")
    ids = storage_location_ids(demo)
    prepare_analysis_services([])  # nothing registered yet
    deployments = build_deployments((), projects=demo.projects, ids=ids)
    (served,) = [d for d in deployments if d.flow_name == "analyse_files"]
    served.apply()

    first = submit("demo", 1, key="k1", at=utcnow() + timedelta(minutes=1))
    assert first.parameters == {"project": "demo"}
    assert project_tag(1) in first.tags
    assert submit("demo", 1).id == first.id  # it waits already
    other = submit("other", 2, key="k2")
    assert other.id != first.id  # another project's
    with get_client(sync_client=True) as client:
        client.set_flow_run_state(first.id, Pending(), force=True)
        assert waiting_run(client, 1) is not None
        client.set_flow_run_state(first.id, Running(), force=True)
        assert waiting_run(client, 1) is None  # it may have looked at the files already
        second = submit("demo", 1)
        assert second.id != first.id
        assert second.state is not None
        assert second.state.type == StateType.SCHEDULED
        for run in (first, second, other):
            client.set_flow_run_state(run.id, Completed(), force=True)
        assert submit("demo", 1, key="k1").id == first.id  # racing processes make one

        deployment = client.read_deployment_by_name(ANALYSIS_DEPLOYMENT)
        assert [s.slug for s in deployment.schedules] == ["p1-demo"]
        client.pause_deployment(deployment.id)
        demo.projects["demo"].file_analysis = config()
        deployments = build_deployments((), projects=demo.projects, ids=ids)
        prepare_analysis_services(deployments)
        (served,) = [d for d in deployments if d.flow_name == "analyse_files"]
        assert served.paused is True
        assert client.read_deployment_by_name(ANALYSIS_DEPLOYMENT).schedules == []
        prepare_analysis_services([])
        with pytest.raises(ObjectNotFound):
            client.read_deployment_by_name(ANALYSIS_DEPLOYMENT)
