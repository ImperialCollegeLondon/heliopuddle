"""The index deployment: one, with a schedule per storage location (SVC-09, SVC-13)."""

from __future__ import annotations

import pytest

from heliopuddle.server.context import AppContext
from heliopuddle.server.services import deploy
from heliopuddle.server.services.deploy import (
    INDEX_TAG,
    build_deployments,
    index_schedule_specs,
    storage_location_ids,
)
from tests.unit._index_deploy_helpers import _ids, _no_reconcile_deployments, _project

_FIXTURES = (_no_reconcile_deployments,)  # referenced so ruff sees the imports used

pytestmark = pytest.mark.req("SVC-09")

RECENT = {"folders": ["{date:%Y}"], "schedule": "*/10 * * * *"}


def test_a_schedule_per_storage_location_and_scope() -> None:
    projects = {
        "b": _project("b", ["one"]),  # no schedule: only on demand
        "a": _project("a", ["x", "y"], schedule="0 3 * * *", recent=RECENT),
    }

    specs = index_schedule_specs(projects, _ids(projects))

    assert [(s.slug, s.cron) for s in specs] == [
        ("p2-sl2-a-x-all", "0 3 * * *"),
        ("p2-sl2-a-x-recent", "*/10 * * * *"),
        ("p2-sl3-a-y-all", "0 3 * * *"),
        ("p2-sl3-a-y-recent", "*/10 * * * *"),
    ]
    assert specs[1].parameters == {"project": "a", "storage_location": "x", "scope": "recent"}


@pytest.mark.req("SVC-13")
def test_names_that_used_to_collide_are_distinct() -> None:
    projects = {
        "alpha-beta": _project("alpha-beta", ["primary"], schedule="0 3 * * *"),
        "alpha": _project("alpha", ["beta-primary"], schedule="0 3 * * *"),
    }
    assert {
        s.slug: s.parameters["project"] for s in index_schedule_specs(projects, _ids(projects))
    } == {
        "p1-sl1-alpha-beta-primary-all": "alpha-beta",
        "p2-sl2-alpha-beta-primary-all": "alpha",
    }


@pytest.mark.req("SVC-13")
def test_a_storage_location_without_ids_is_rejected_before_registration() -> None:
    projects = {"p": _project("p", ["a", "b"])}
    with pytest.raises(ValueError, match="no DB id"):
        build_deployments(projects=projects, ids={("p", "a"): (1, 1)})


def test_one_deployment_indexes_every_storage_location() -> None:
    projects = {
        "p": _project("p", ["s1", "s2"], schedule="0 3 * * *"),
        "q": _project("q", ["s1"], schedule="0 4 * * *", recent=RECENT),
    }

    deps = {
        f"{d.flow_name}/{d.name}": d
        for d in build_deployments(projects=projects, ids=_ids(projects))
    }

    assert set(deps) == {
        "verify_files/verify-files",
        "delete_files/delete-files",
        "run_rule_once/rule-once",
        "index_storage_location/index-storage-location",
    }
    index = deps["index_storage_location/index-storage-location"]
    assert index.parameters == {}
    assert index.tags == [INDEX_TAG]
    assert index.concurrency_limit is None  # storage locations are indexed side by side
    assert index.entrypoint == "heliopuddle.server.services.index.index"
    assert [
        (s.slug, s.schedule.cron, s.parameters["project"], s.parameters["scope"])  # type: ignore[union-attr]
        for s in index.schedules or []
    ] == [
        ("p1-sl1-p-s1-all", "0 3 * * *", "p", "all"),
        ("p1-sl2-p-s2-all", "0 3 * * *", "p", "all"),
        ("p2-sl3-q-s1-all", "0 4 * * *", "q", "all"),
        ("p2-sl3-q-s1-recent", "*/10 * * * *", "q", "recent"),
    ]


def test_projects_need_the_index_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deploy, "INDEX_MODULE", "heliopuddle.server.services.no_index_here")
    projects = {"p": _project("p", ["s1"])}
    with pytest.raises(RuntimeError, match="indexing requires"):
        build_deployments(projects=projects, ids=_ids(projects))


def test_build_without_projects_has_no_index_deployment() -> None:
    assert {d.name for d in build_deployments()} == {"verify-files", "delete-files", "rule-once"}


@pytest.mark.req("SVC-13")
def test_storage_location_ids_come_from_the_db(ctx: AppContext) -> None:
    assert storage_location_ids(ctx) == {("demo", "primary"): (1, 1), ("demo", "secondary"): (1, 2)}
