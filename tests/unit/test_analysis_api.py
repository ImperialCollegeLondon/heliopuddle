"""File analysis through the API and the client (API-26, CLI-20, ANA-09)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from heliopuddle.client import HelioPuddleClient, HelioPuddleError, NotFoundError
from heliopuddle.server.api import create_api
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import utcnow
from heliopuddle.server.models import analysis as analysis_db
from heliopuddle.server.schemas import AnalysisFilter, FileAnalysisRead
from heliopuddle.server.services import analysis_submit
from tests.unit._analysis_helpers import config
from tests.unit._index_helpers import register

NOW = datetime(2026, 3, 10, 12, tzinfo=UTC)


@pytest.fixture
def client(ctx: AppContext) -> Iterator[HelioPuddleClient]:
    two = [{"pattern": "a/**"}, {"pattern": "b/**"}]
    ctx.projects["demo"].file_analysis = config(file_patterns=two, schedule="0 3 * * *")
    with (
        TestClient(create_api(ctx)) as http,
        HelioPuddleClient("http://testserver", "demo", user="alice", http_client=http) as c,
    ):
        yield c


def found(ctx: AppContext, path: str, pattern: str | None, **values: Any) -> int:
    """A registered file with this analysis."""
    result = register(ctx, "primary", path, path.encode())
    with ctx.write_session() as session:
        file = analysis_db.selection.File
        row = session.get_one(file, result.file_id)
        cfg = ctx.projects["demo"].file_analysis
        assert cfg is not None
        assert analysis_db.save_result(
            session,
            row.id,
            row.hash,
            config_hash=analysis_db.config_hash(cfg, path),
            pattern=pattern,
            values=values,
            error=values.pop("error", None),
        )
    return result.file_id


@pytest.fixture
def files(ctx: AppContext, client: HelioPuddleClient) -> dict[str, int]:
    day = timedelta(days=1)
    gap = {
        "start_time": "2026-03-10T13:00:00",
        "end_time": "2026-03-10T14:00:00",
        "duration_seconds": 3600.0,
    }
    ids = {
        "clean": found(
            ctx, "a/clean.csv", "a/**", record_count=5, first_timestamp=NOW, last_timestamp=NOW
        ),
        "gap": found(
            ctx, "a/gap.csv", "a/**", record_count=7, first_timestamp=NOW,
            last_timestamp=NOW + timedelta(hours=5), has_gaps=True, gaps=[gap], gap_count=1,
            total_gap_duration=timedelta(hours=1),
        ),
        "bad": found(
            ctx, "b/bad.csv", "b/**", first_timestamp=NOW - 2 * day, last_timestamp=NOW - day,
            has_bad_data=True,
        ),
        "missing": found(
            ctx, "b/old.csv", "b/**", first_timestamp=NOW - 90 * day, has_missing_data=True
        ),
        "failed": found(ctx, "c.csv", None, error="OSError: no"),
        "future": found(ctx, "a/future.csv", "a/**", first_timestamp=NOW + 9999 * day),
    }  # fmt: skip
    ids["new"] = register(ctx, "primary", "new.csv", b"new").file_id
    return ids


@pytest.mark.req("API-26", "CLI-20")
def test_one_files_analysis(client: HelioPuddleClient, files: dict[str, int]) -> None:
    gap = client.get_file_analysis("a/gap.csv")
    assert gap is not None
    assert gap == client.get_file_analysis(files["gap"])
    assert (gap.record_count, gap.gap_count, gap.has_issues) == (7, 1, True)
    assert gap.total_gap_duration == timedelta(hours=1)
    assert gap.gaps is not None
    assert gap.gaps[0]["duration_seconds"] == 3600
    assert client.get_file_analysis("new.csv") is None
    with pytest.raises(NotFoundError):
        client.get_file_analysis(999)
    summary = client.get_file(files["gap"]).analysis
    assert summary is not None
    assert (summary.has_gaps, summary.out_of_date) == (True, False)


@pytest.mark.req("API-26", "CLI-20")
@pytest.mark.parametrize(
    ("found", "expected"),
    [
        ("issues", {"gap", "bad", "missing", "failed"}),
        ("gaps", {"gap"}),
        (AnalysisFilter.BAD_DATA, {"bad"}),
        (["gaps", "missing_data"], {"gap", "missing"}),
        ("failed", {"failed"}),
        ("clean", {"clean", "future"}),
        ("not_analysed", {"new"}),
    ],
)
def test_finding_files_by_what_was_found(
    client: HelioPuddleClient, files: dict[str, int], found: Any, expected: set[str]
) -> None:
    ids = {f.id for f in client.find_all(analysis=found)}
    assert ids == {files[name] for name in expected}


@pytest.mark.req("API-26", "ANA-09")
def test_the_projects_analysis(client: HelioPuddleClient, files: dict[str, int]) -> None:
    overview = client.project_analysis(all_time=True)
    assert overview.enabled
    totals = overview.totals
    assert (totals.analysed, totals.issues, totals.gaps) == (6, 4, 1)
    assert (totals.bad_data, totals.missing_data, totals.failed) == (1, 1, 1)
    assert [g.name for g in overview.groups] == ["a/**", "b/**"]
    a = overview.groups[0]
    assert (a.records, a.totals.analysed, overview.other.failed) == (12, 3, 1)
    assert overview.last_day == NOW.date()  # a clock in the future does not count
    a, b = client.project_analysis().groups[:2]
    assert [(d.files, d.gaps) for d in a.cells] == [(2, 1)]
    assert [(d.start, d.bad_data) for d in b.cells] == [
        (NOW.date() - timedelta(days=ago), 1) for ago in (2, 1)
    ]
    assert (overview.status.state, overview.status.schedule) == ("never", "0 3 * * *")
    assert overview.status.next_at is not None

    summary = client.project_summary()
    assert summary.analysis == totals
    assert summary.views.data_issues == 4


@pytest.mark.req("API-26", "ANA-09")
def test_the_status_of_an_unfinished_analysis(
    ctx: AppContext, client: HelioPuddleClient, files: dict[str, int]
) -> None:
    current = analysis_db.AnalysisPass(utcnow(), runs=2, total=10, position="a/gap.csv")
    current.counts.analysed, current.counts.failed = 3, 1
    with ctx.write_session() as session:
        analysis_db.save_pass(session, 1, current, str(uuid.uuid4()), "retrying", "no route")
    status = client.project_analysis().status
    assert (status.state, status.percent, status.position) == ("retrying", 40, "a/gap.csv")
    assert (status.runs, status.error) == (2, "no route")
    with ctx.write_session() as session:
        analysis_db.finish_pass(session, 1, current, None)
    status = client.project_analysis().status
    assert (status.state, status.started_at) == ("finished", None)
    assert status.last is not None
    assert status.last.counts.analysed == 3


@pytest.mark.req("ANA-01", "API-26")
def test_a_project_that_does_not_set_it(ctx: AppContext, client: HelioPuddleClient) -> None:
    ctx.projects["demo"].file_analysis = None
    assert not client.project_analysis().enabled
    assert client.project_summary().analysis is None
    with pytest.raises(HelioPuddleError, match="does not set file_analysis"):
        client.analyse_files()


@pytest.mark.req("API-26", "CLI-20")
def test_asking_for_files_again(
    client: HelioPuddleClient, files: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        analysis_submit, "submit", lambda *a, **k: SimpleNamespace(id=uuid.UUID(int=1))
    )
    run = client.analyse_files([files["failed"]], path="a/g*")
    assert run.flow_run_id == str(uuid.UUID(int=1))
    assert run.deployment == "analyse_files/analyse-files"
    out_of_date = {f.id for f in client.find_all() if f.analysis and f.analysis.out_of_date}
    assert out_of_date == {files["failed"], files["gap"]}
    failed = client.get_file(files["failed"]).analysis
    assert failed is not None
    assert failed.error == "OSError: no"  # what is known stays until it was tried again
    with pytest.raises(NotFoundError):
        client.analyse_files([99])


@pytest.mark.req("API-26")
def test_asking_without_prefect_is_a_503(client: HelioPuddleClient) -> None:
    with pytest.raises(HelioPuddleError, match="could not submit") as error:
        client.analyse_files()
    assert error.value.status_code == 503


@pytest.mark.req("CLI-20")
@pytest.mark.parametrize(
    ("start", "end", "lacks"),
    [((0, 0), (1, 0), False), ((0, 0), (1, 30), True), ((2, 0), (5, 0), False),
     ((-1, 0), (0, 30), True), ((4, 0), (6, 0), True)],
)  # fmt: skip
def test_a_gap_in_a_window(start: tuple[int, int], end: tuple[int, int], lacks: bool) -> None:
    gap = {"start_time": "2026-03-10T13:00:00", "end_time": "2026-03-10T14:00:00"}
    analysis = FileAnalysisRead(
        file_id=1, indexed_date=NOW, first_timestamp=NOW,
        last_timestamp=NOW + timedelta(hours=5), gaps=[gap], gap_count=1,
    )  # fmt: skip
    window = [NOW + timedelta(hours=h, minutes=m) for h, m in (start, end)]
    assert analysis.gap_in_window(window[0], window[1]) is lacks
    naive = [w.replace(tzinfo=None) for w in window]
    assert analysis.gap_in_window(naive[0], naive[1]) is lacks
    assert FileAnalysisRead(file_id=1, indexed_date=NOW).gap_in_window(window[0], window[1])
    analysis.gap_count = 5  # more than are listed
    assert analysis.gap_in_window(NOW + timedelta(hours=2), NOW + timedelta(hours=5))
