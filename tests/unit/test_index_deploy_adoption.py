"""Index runs submitted when the server starts (SVC-10, SVC-18)."""

from __future__ import annotations

import logging
import types
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from heliopuddle.config.models import RecentIndexConfig
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import IndexProgress, StorageLocation
from heliopuddle.server.services.deploy import (
    START_TAG,
    choose_start_key,
    storage_locations_to_index,
    submit_index_runs,
)
from heliopuddle.server.services.deploy_adopt import submit_index_run_now
from heliopuddle.server.services.index_names import INDEX_DEPLOYMENT, INDEX_FLOW

pytestmark = pytest.mark.req("SVC-09")

NOW = datetime(2026, 5, 1, tzinfo=UTC)


def _set_progress(ctx: AppContext, name: str, **values: Any) -> None:
    with ctx.write_session() as session:
        loc = session.query(StorageLocation).filter_by(name=name).one()
        session.merge(IndexProgress(storage_location_id=loc.id, runs=0, **values))


def _due(ctx: AppContext) -> list[tuple[str, str]]:
    return [(t.storage_location, t.scope) for t in storage_locations_to_index(ctx)]


@pytest.mark.req("SVC-10")
def test_storage_locations_never_fully_indexed_are_due(ctx: AppContext) -> None:
    assert storage_locations_to_index(ctx) == [
        ("demo", "primary", 1, "all", None),
        ("demo", "secondary", 2, "all", None),
    ]
    _set_progress(ctx, "primary", last_full_at=NOW)
    _set_progress(ctx, "secondary", last_full_at=None)  # only recent folders so far
    assert _due(ctx) == [("secondary", "all")]


@pytest.mark.req("SVC-23")
def test_an_unfinished_index_is_continued(ctx: AppContext) -> None:
    _set_progress(ctx, "primary", last_full_at=NOW, pass_started_at=NOW, pass_scope="all")
    _set_progress(ctx, "secondary", last_full_at=NOW, pass_started_at=NOW, pass_scope="recent")
    assert _due(ctx) == [("primary", "all"), ("secondary", "all")]  # no index.recent any more
    ctx.projects["demo"].index.recent = RecentIndexConfig(folders=["{date:%Y}"])
    assert _due(ctx) == [("primary", "all"), ("secondary", "recent")]
    # They continue that index only, should another run finish it first.
    assert [t.continues for t in storage_locations_to_index(ctx)] == [f"{NOW.isoformat()}/0"] * 2
    _set_progress(ctx, "secondary", last_full_at=None, pass_started_at=NOW, pass_scope="recent")
    assert _due(ctx) == [("primary", "all"), ("secondary", "all")]  # everything is due anyway


def test_inactive_storage_locations_are_not_due(ctx: AppContext) -> None:
    with ctx.write_session() as session:
        session.query(StorageLocation).filter_by(name="secondary").one().active = False
    assert _due(ctx) == [("primary", "all")]


class _FakeClient:
    """Answers the key lookups from a list of earlier runs submitted on start."""

    def __init__(
        self,
        runs: list[tuple[str | None, str]] | None = None,
        age: timedelta = timedelta(0),
    ) -> None:
        self.runs = runs or []  # (idempotency key, state type)
        self.since = datetime.now(UTC) - age

    def read_flow_runs(self, **kwargs: Any) -> list[Any]:
        from prefect.client.schemas.objects import StateType

        ((prefix, number),) = [tag.rsplit("-", 1) for tag in kwargs["flow_run_filter"].tags.all_]
        assert prefix == START_TAG and number.isdigit()
        assert kwargs["flow_filter"].name.any_ == [INDEX_FLOW]
        return [
            types.SimpleNamespace(
                idempotency_key=key,
                state=types.SimpleNamespace(type=StateType(state), timestamp=self.since),
            )
            for key, state in self.runs
        ]


@pytest.mark.req("SVC-18")
@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([], ("index-sl1-g1", False)),
        ([("index-sl1-g1", "FAILED")], ("index-sl1-g2", False)),
        ([("index-sl1-g3", "COMPLETED"), ("index-sl1-g1", "FAILED")], ("index-sl1-g4", False)),
        ([("index-sl1-g2", "SCHEDULED")], ("index-sl1-g2", True)),  # reused
        # A run left running by a server that was killed never ends: it does not count.
        ([("index-sl1-g2", "RUNNING")], ("index-sl1-g3", False)),
        # Another storage location's keys never count.
        ([("index-sl2-g5", "COMPLETED"), ("index-sl11-g7", "PENDING")], ("index-sl1-g1", False)),
        ([(None, "PENDING")], ("index-sl1-g1", False)),
    ],
)
def test_choose_start_key(runs: list[Any], expected: tuple[str, bool]) -> None:
    assert choose_start_key(_FakeClient(runs), 1) == expected  # type: ignore[arg-type]


@pytest.mark.req("SVC-18")
def test_a_run_that_was_about_to_start_when_the_server_died_does_not_count() -> None:
    client: Any = _FakeClient([("index-sl1-g1", "PENDING")], age=timedelta(minutes=6))
    assert choose_start_key(client, 1) == ("index-sl1-g2", False)
    client = _FakeClient([("index-sl1-g1", "SCHEDULED")], age=timedelta(hours=6))
    assert choose_start_key(client, 1) == ("index-sl1-g1", True)  # it is only late


def _expected(storage_location: str, key: str) -> dict[str, Any]:
    return {
        "parameters": {"project": "demo", "storage_location": storage_location, "scope": "all"},
        "idempotency_key": key,
        "timeout": 0,
        "tags": [START_TAG, f"{START_TAG}-{1 if storage_location == 'primary' else 2}"],
        "as_subflow": False,
    }


@pytest.mark.req("SVC-12", "SVC-18", "STO-19")
def test_submit_one_run_now(caplog: pytest.LogCaptureFixture) -> None:
    """A storage location whose root moved while serving is re-checked at once."""
    submitted: list[tuple[str, dict[str, Any]]] = []

    def run(name: str, **kwargs: Any) -> Any:
        submitted.append((name, kwargs))
        return types.SimpleNamespace(id="run-1")

    client: Any = _FakeClient()
    assert submit_index_run_now("demo", "primary", 1, client=client, run=run) == "run-1"
    assert submitted == [(INDEX_DEPLOYMENT, _expected("primary", "index-sl1-g1"))]
    # Racing processes: a run that has not started yet is not submitted again.
    submitted.clear()
    client = _FakeClient([("index-sl1-g1", "SCHEDULED")])
    assert submit_index_run_now("demo", "primary", 1, client=client, run=run) is None
    assert submitted == []

    def down(name: str, **kwargs: Any) -> Any:
        raise RuntimeError("no Prefect")

    with caplog.at_level(logging.ERROR):
        client = _FakeClient()
        assert submit_index_run_now("demo", "primary", 1, client=client, run=down) is None
    assert "Submitting the index run of demo/primary failed" in caplog.text


@pytest.mark.req("SVC-10", "SVC-18")
def test_submit_index_runs_on_start(ctx: AppContext, caplog: pytest.LogCaptureFixture) -> None:
    submitted: list[tuple[str, dict[str, Any]]] = []

    def run(name: str, **kwargs: Any) -> Any:
        submitted.append((name, kwargs))
        return types.SimpleNamespace(id=f"run-{len(submitted)}")

    client: Any = _FakeClient()
    assert submit_index_runs(ctx, client, run) == ["run-1", "run-2"]
    assert submitted == [
        (INDEX_DEPLOYMENT, _expected("primary", "index-sl1-g1")),
        (INDEX_DEPLOYMENT, _expected("secondary", "index-sl2-g1")),
    ]

    submitted.clear()
    client = _FakeClient([("index-sl1-g1", "PENDING")])
    assert submit_index_runs(ctx, client, run) == ["run-1"]
    assert [k["idempotency_key"] for _, k in submitted] == ["index-sl2-g1"]

    # A failure is logged and the next storage location is still tried.
    def flaky(name: str, **kwargs: Any) -> Any:
        if kwargs["parameters"]["storage_location"] == "primary":
            raise RuntimeError("no Prefect")
        return types.SimpleNamespace(id="ok")

    with caplog.at_level(logging.ERROR):
        client = _FakeClient()
        assert submit_index_runs(ctx, client, flaky) == ["ok"]
    assert "Submitting the index run of demo/primary failed: RuntimeError: no Prefect" in (
        caplog.text
    )
