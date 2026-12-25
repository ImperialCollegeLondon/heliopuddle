"""The analysis figures of a period, and the rows that people set (ANA-09, ANA-10, API-27)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest
from sqlalchemy import select

from heliopuddle.client import AnalysisRow, HelioPuddleClient, HelioPuddleError
from heliopuddle.config.models import VersionRule
from heliopuddle.config.models.analysis import FileAnalysisPatternConfig
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import AnalysisRowSet, File
from heliopuddle.server.models.analysis import period
from heliopuddle.server.schemas import AnalysisStep, ProjectAnalysis
from heliopuddle.testing import FakeHelioPuddleClient
from tests.unit._index_helpers import register
from tests.unit.test_analysis_api import client, found  # noqa: F401 - a fixture

NOW = datetime.now(UTC).replace(hour=12)
TODAY = NOW.date()


def ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def dated(ctx: AppContext, file_id: int, when: datetime) -> None:
    """Give a file a content date, as from its name."""
    with ctx.write_session() as session:
        session.get_one(File, file_id).content_date = when


@pytest.fixture
def files(ctx: AppContext, client: HelioPuddleClient) -> dict[str, int]:  # noqa: F811
    def data(first: float, last: float) -> dict[str, Any]:
        return {"first_timestamp": ago(first), "last_timestamp": ago(last), "record_count": 1}

    ids = {
        "new": found(ctx, "a/new.csv", "a/**", **data(1, 1)),
        "long": found(ctx, "a/long.csv", "a/**", has_gaps=True, **data(40, 20)),
        "old": found(ctx, "b/old.csv", "b/**", has_bad_data=True, **data(400, 399)),
        "broken": found(ctx, "b/broken.csv", "b/**", error="OSError: no"),
        "undated": found(ctx, "c.csv", None, error="OSError: no"),
        "future": found(ctx, "a/future.csv", "a/**", **data(-9999, -9999)),
    }
    dated(ctx, ids["broken"], ago(5))
    ids["not analysed"] = register(ctx, "primary", "x.csv", b"x").file_id
    dated(ctx, ids["not analysed"], ago(5))
    return ids


PERIODS = [
    ({}, {"new", "long", "broken"}),
    ({"data_from": ago(29).date(), "data_to": TODAY}, {"new", "long", "broken"}),
    ({"data_from": ago(19).date()}, {"new", "broken"}),
    ({"data_from": ago(35).date(), "data_to": ago(30).date()}, {"long"}),
    ({"data_from": ago(20).date(), "data_to": ago(20).date()}, {"long"}),
    ({"data_to": ago(41).date()}, {"old"}),
    ({"data_to": ago(5).date()}, {"old", "long", "broken"}),
    ({"all_time": True}, {"new", "long", "old", "broken", "undated", "future"}),
]


@pytest.mark.req("ANA-09", "API-26")
@pytest.mark.parametrize(("asked", "expected"), PERIODS)
def test_the_figures_of_a_period_are_those_of_its_files(
    client: HelioPuddleClient,  # noqa: F811
    files: dict[str, int],
    asked: dict[str, Any],
    expected: set[str],
) -> None:
    overview = client.project_analysis(**asked)
    assert overview.totals.analysed == len(expected)
    in_rows = sum(g.totals.analysed for g in overview.groups)
    assert in_rows + overview.other.analysed == len(expected)
    assert overview.latest_day == ago(1).date()
    assert (overview.undated.analysed, overview.undated.failed) == (1, 1)
    assert overview.all_time is bool(asked.get("all_time"))
    if overview.all_time:
        return
    # What the page links to: the same files.
    assert overview.first_day is not None and overview.last_day is not None
    start, end = period.day_bounds(overview.first_day, overview.last_day)
    listed = client.find(data_from=start, data_to=end, analysis="analysed")
    assert {f.id for f in listed.items} == {files[name] for name in expected}
    everything = {f.id for f in client.find(data_from=start, data_to=end).items}
    by_name = overview.first_day <= ago(5).date() <= overview.last_day
    assert (files["not analysed"] in everything) is by_name


@pytest.mark.req("ANA-09")
def test_a_file_counts_in_every_cell_it_has_data_in(
    client: HelioPuddleClient,  # noqa: F811
    files: dict[str, int],
) -> None:
    overview = client.project_analysis()
    a, b = overview.groups
    assert len(overview.periods) == 90
    assert [c.start for c in a.cells] == [ago(d).date() for d in (*range(40, 19, -1), 1)]
    assert [c.gaps for c in a.cells] == [1] * 21 + [0]
    assert [(c.start, c.files, c.failed) for c in b.cells] == [(ago(5).date(), 1, 1)]
    part = client.project_analysis(data_from=ago(30).date(), data_to=ago(25).date())
    assert [c.files for c in part.groups[0].cells] == [1] * 6


@pytest.mark.req("ANA-09")
def test_without_recent_data_the_latest_is_shown(
    ctx: AppContext,
    client: HelioPuddleClient,  # noqa: F811
) -> None:
    empty = client.project_analysis()
    assert (empty.latest_day, empty.last_day, empty.totals.analysed) == (None, TODAY, 0)
    assert client.project_analysis(all_time=True).periods == []
    found(ctx, "a/x.csv", "a/**", first_timestamp=ago(500))
    overview = client.project_analysis()
    assert overview.totals.analysed == 1
    assert overview.first_day == ago(589).date()
    assert overview.last_day == overview.latest_day == ago(500).date()


@pytest.mark.req("ANA-09")
@pytest.mark.parametrize(
    ("first", "last", "step", "count", "second"),
    [
        (date(2026, 1, 1), date(2026, 1, 1), "day", 1, None),
        (date(2026, 1, 1), date(2026, 4, 2), "day", 92, date(2026, 1, 2)),
        (date(2026, 1, 1), date(2026, 4, 3), "week", 14, date(2026, 1, 5)),
        (date(2025, 1, 31), date(2026, 12, 31), "month", 24, date(2025, 2, 1)),
        (date(1970, 6, 1), date(2026, 12, 24), "year", 57, date(1971, 1, 1)),
    ],
)
def test_long_periods_have_longer_cells(
    first: date, last: date, step: str, count: int, second: date | None
) -> None:
    found_step, cells = period.cells(first, last)
    assert (found_step, len(cells)) == (AnalysisStep(step), count)
    assert (cells[0].start, cells[-1].end) == (first, last)
    assert second is None or cells[1].start == second
    for one, two in pairwise(cells):
        assert two.start - one.end == timedelta(days=1)


@pytest.mark.req("API-26")
def test_a_period_must_have_an_order(client: HelioPuddleClient) -> None:  # noqa: F811
    with pytest.raises(HelioPuddleError, match="data_from is after data_to"):
        client.project_analysis(data_from=TODAY, data_to=ago(3).date())


@pytest.mark.req("ANA-09")
def test_a_long_file_counts_up_to_its_end(
    ctx: AppContext,
    client: HelioPuddleClient,  # noqa: F811
) -> None:
    found(ctx, "a/long.csv", "a/**", first_timestamp=ago(300), last_timestamp=ago(2))
    found(ctx, "a/other.csv", "a/**", first_timestamp=ago(320), last_timestamp=ago(320))
    overview = client.project_analysis()
    assert (overview.latest_day, overview.last_day) == (ago(2).date(), TODAY)
    assert overview.totals.analysed == 1
    overview = client.project_analysis(all_time=True)
    assert (overview.first_day, overview.last_day) == (ago(320).date(), ago(2).date())
    assert overview.groups[0].cells[-1].files == 1
    found(ctx, "a/wrong.csv", "a/**", first_timestamp=ago(5), last_timestamp=ago(-900))
    assert client.project_analysis().latest_day == TODAY


@pytest.mark.req("ANA-09", "API-26")
def test_dates_that_cannot_be_right_do_no_harm(
    ctx: AppContext,
    client: HelioPuddleClient,  # noqa: F811
) -> None:
    found(ctx, "a/x.csv", "a/**", first_timestamp=datetime(1, 1, 2, tzinfo=UTC))
    found(ctx, "a/y.csv", "a/**", first_timestamp=datetime(9999, 12, 31, 23, tzinfo=UTC))
    assert client.project_analysis().latest_day is None
    overview = client.project_analysis(all_time=True)
    assert (overview.totals.analysed, overview.periods) == (2, [])
    for name in ("data_from", "data_to"):
        with pytest.raises(HelioPuddleError) as error:
            client.project_analysis(**{name: date(9999, 12, 31)})
        assert error.value.status_code == 422
    for name, text in (("data_to", "9999-12-31T23:59:59-05:00"),
                       ("content_date_from", "0001-01-01T00:00:00+05:00")):  # fmt: skip
        with pytest.raises(HelioPuddleError, match="out of range"):
            client._request("GET", "/projects/demo/files", params={name: text})


@pytest.mark.req("ANA-09")
def test_a_file_in_two_patterns_counts_in_both_as_in_the_list_behind_them(
    ctx: AppContext,
    client: HelioPuddleClient,  # noqa: F811
) -> None:
    cfg = ctx.projects["demo"].file_analysis
    assert cfg is not None
    cfg.file_patterns = [
        FileAnalysisPatternConfig(pattern="a/special/**"),
        FileAnalysisPatternConfig(pattern="a/**"),
    ]
    found(ctx, "a/special/x.csv", "a/special/**", first_timestamp=ago(1))
    found(ctx, "a/y.csv", "a/**", first_timestamp=ago(1))
    for group in client.project_analysis().groups:
        listed = client.find(path=group.paths, analysis="analysed").total
        assert group.totals.analysed == listed == (1 if "special" in group.name else 2)
    cfg.file_patterns = []
    assert [g.name for g in client.project_analysis().groups] == cfg.paths_to_match


# --- rows -----------------------------------------------------------------------------


@pytest.mark.req("ANA-10", "API-27", "CLI-20")
def test_people_can_set_the_rows(
    client: HelioPuddleClient,  # noqa: F811
    files: dict[str, int],
) -> None:
    assert client.analysis_rows().rows == []
    rows = [
        AnalysisRow(name=" New  and long ", paths=["a/new*", " a/long.csv ", "a/new*"]),
        AnalysisRow(paths=["a/l*"]),
        AnalysisRow(name="Nothing", paths=["zzz/**"]),
    ]
    saved = client.set_analysis_rows(rows)
    assert [(r.name, r.paths) for r in saved.rows] == [
        ("New and long", ["a/new*", "a/long.csv"]), ("a/l*", ["a/l*"]), ("Nothing", ["zzz/**"]),
    ]  # fmt: skip
    assert (saved.updated_by, client.analysis_rows()) == ("alice", saved)
    overview = client.project_analysis()
    assert overview.customised
    assert [(g.name, g.totals.analysed, g.totals.gaps) for g in overview.groups] == [
        ("New and long", 2, 1), ("a/l*", 1, 1), ("Nothing", 0, 0),
    ]  # fmt: skip
    assert overview.totals.analysed == 3  # each file once
    assert (overview.other.analysed, overview.other.failed) == (1, 1)  # b/broken.csv
    paths = overview.groups[0].paths
    assert client.find(path=paths).total == 2
    assert client.set_analysis_rows([]).rows == []
    assert [g.name for g in client.project_analysis().groups] == ["a/**", "b/**"]


@pytest.mark.req("ANA-10", "API-27")
def test_a_row_can_have_the_latest_versions_only(
    ctx: AppContext,
    client: HelioPuddleClient,  # noqa: F811
) -> None:
    ctx.projects["demo"].versioning = [
        VersionRule(paths=["**"], extraction_pattern=r"_v(?P<version>\d+)\.csv$")
    ]
    data = {"first_timestamp": ago(3), "last_timestamp": ago(3), "record_count": 1}
    found(ctx, "a/x_v1.csv", "a/**", has_gaps=True, **data)
    found(ctx, "a/x_v2.csv", "a/**", **data)
    found(ctx, "a/plain.csv", "a/**", **data)  # without a version it is its own latest
    found(ctx, "b/y_v1.csv", "b/**", error="OSError: no", **data)
    found(ctx, "b/y_v2.csv", "b/**", **data)
    found(ctx, "c.csv", None, **data)
    rows = [
        AnalysisRow(name="All", paths=["a/**"]),
        AnalysisRow(name="Latest", paths=["a/**"], latest_only=True),
        AnalysisRow(name="Latest b", paths=["b/**"], latest_only=True),
    ]
    assert client.set_analysis_rows(rows).rows == rows
    overview = client.project_analysis()
    figures = [(g.name, g.latest_only, g.totals.analysed, g.totals.issues, g.records,
                [c.files for c in g.cells]) for g in overview.groups]  # fmt: skip
    assert figures == [
        ("All", False, 3, 1, 3, [3]), ("Latest", True, 2, 0, 2, [2]),
        ("Latest b", True, 1, 0, 1, [1]),
    ]  # fmt: skip
    for g in overview.groups:  # as many as in the list behind it
        listed = client.find(path=g.paths, latest_only=g.latest_only, analysis="analysed")
        assert listed.total == g.totals.analysed
    # a/x_v1 is in the first row; b/y_v1 is in none, but only for its version.
    assert (overview.older.analysed, overview.older.failed) == (1, 1)
    assert (overview.other.analysed, overview.totals.analysed) == (1, 6)
    # A newer version takes over at once, also before it is analysed.
    register(ctx, "primary", "a/x_v3.csv", b"3")
    assert [g.totals.analysed for g in client.project_analysis().groups] == [3, 1, 1]


@pytest.mark.req("ANA-10")
def test_rows_saved_before_versions_could_be_chosen_have_them_all(
    ctx: AppContext,
    client: HelioPuddleClient,  # noqa: F811
) -> None:
    client.set_analysis_rows([AnalysisRow(name="One", paths=["a/**"])])
    with ctx.write_session() as session:
        session.scalars(select(AnalysisRowSet)).one().rows = [{"name": "One", "paths": ["a/**"]}]
    assert client.analysis_rows().rows == [AnalysisRow(name="One", paths=["a/**"])]
    assert not client.project_analysis().groups[0].latest_only


@pytest.mark.req("API-27")
@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([{"name": "x", "paths": []}], "at least 1"),
        ([{"name": "x", "paths": ["/abs"]}], "non-empty relative"),
        ([{"name": "x", "paths": ["a[0-9]"]}], "not supported"),
        ([{"name": "x", "paths": ["a"]}, {"name": "x", "paths": ["b"]}], "two rows are called"),
        ([{"name": f"{i}", "paths": ["a"]} for i in range(51)], "at most 50"),
        ([{"name": "x" * 201, "paths": ["a"]}], "at most 200"),
        ([{"name": "x", "paths": ["a" * 201]}], "at most 200"),
        ([{"name": f"{i}", "paths": [f"{j}" for j in range(6)]} for i in range(17)], "100 paths"),
        ([{"name": "x", "paths": ["a/**\nb/**"]}], "do not print"),
        ([{"name": "a\u200bb", "paths": ["a"]}], "do not print"),
        ([{"name": "a\x00b", "paths": ["a"]}], "do not print"),
    ],
)
def test_rows_that_cannot_work_are_refused(
    client: HelioPuddleClient,  # noqa: F811
    rows: list[Any],
    message: str,
) -> None:
    with pytest.raises(HelioPuddleError, match=message) as error:
        client._request("PUT", "/projects/demo/analysis/rows", json={"rows": rows})
    assert error.value.status_code == 422


@pytest.mark.req("API-27")
def test_text_that_is_no_unicode_is_refused(client: HelioPuddleClient) -> None:  # noqa: F811
    body = b'{"rows": [{"name": "\\ud800", "paths": ["a"]}]}'
    headers = {"content-type": "application/json"}
    with pytest.raises(HelioPuddleError) as error:
        client._request("PUT", "/projects/demo/analysis/rows", content=body, headers=headers)
    assert error.value.status_code == 422


@pytest.mark.req("CLI-20")
def test_the_fake_has_periods_and_rows() -> None:
    fake = FakeHelioPuddleClient("demo")
    for name, days in (("new", 1), ("old", 300)):
        fake.seed(f"a/{name}.csv", b"x")
        fake.set_analysis(f"a/{name}.csv", record_count=1, first_timestamp=ago(days))
    recent = {"data_from": ago(30).date(), "data_to": TODAY}
    assert fake.project_analysis().totals.analysed == 2
    assert fake.project_analysis(**recent).totals.analysed == 1
    assert [f.name for f in fake.find(data_from=ago(30)).items] == ["new.csv"]
    assert [f.name for f in fake.find(data_to=ago(30)).items] == ["old.csv"]
    assert fake.project_analysis(all_time=True, **recent).totals.analysed == 2
    assert fake.find(path=["a/n*", "a/o*"]).total == 2
    with pytest.raises(HelioPuddleError, match="422"):
        fake.project_analysis(data_from=TODAY, data_to=ago(3).date())
    with pytest.raises(HelioPuddleError, match="422"):
        fake.find(path=["a"] * 21)
    fake.set_analysis_rows([AnalysisRow(paths=["a/**"])])
    assert fake.analysis_rows().rows[0].name == "a/**"
    assert fake.project_analysis().customised


def test_answers_without_a_period_are_understood() -> None:
    assert ProjectAnalysis.model_validate({"enabled": True}).periods == []
