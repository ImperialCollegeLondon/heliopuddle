"""The period and the rows of the Analysis page, and files by data date (UI-19, UI-20)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from heliopuddle.client import HelioPuddleError
from heliopuddle.server.schemas import (
    AnalysisCell,
    AnalysisGroup,
    AnalysisPeriod,
    AnalysisRow,
    AnalysisRows,
    AnalysisStep,
    AnalysisTotals,
    FileAnalysisSummary,
    ProjectAnalysis,
)
from tests.unit._ui_helpers import SAME_ORIGIN, Factory, make_file, ui_client
from tests.unit._ui_stub import RUN_ID

PAGE = "/projects/demo/analysis"
ROWS = f"{PAGE}/rows"
TODAY = datetime.now(UTC).date()
UNDATED = AnalysisTotals(analysed=2, issues=1)
OPERATOR_ONLY = HelioPuddleError(403, "needs the role hp-operator")


def overview(first: date | None = None, last: date | None = None, **values: Any) -> ProjectAnalysis:
    first, last = first or TODAY - timedelta(days=89), last or TODAY
    base = {"enabled": True, "first_day": first, "last_day": last, "latest_day": last,
            "totals": AnalysisTotals(analysed=1)}  # fmt: skip
    return ProjectAnalysis(**(base | values))


def ago(days: int) -> date:
    return TODAY - timedelta(days=days)


def shown(query: str, page: ProjectAnalysis | None = None) -> tuple[str, dict[str, Any]]:
    """The page, and what it asked the API for."""
    factory = Factory(files=[make_file(1)], analysis=page or overview())
    html = ui_client(factory).get(f"{PAGE}{query}").text
    calls = [c for client in factory.made for c in client.calls]
    return html, dict(next(asked for name, asked in calls if name == "project_analysis"))


def active(html: str) -> list[str]:
    bar = html.split('class="an-choices"')[1].split("</nav>")[0]
    return re.findall(r'aria-current="true">([^<]+)<', bar)


@pytest.mark.req("UI-19")
@pytest.mark.parametrize(
    ("query", "asked", "choice"),
    [
        ("", {}, ["Last 90 days"]),
        ("?range=30d", {"data_from": ago(29), "data_to": TODAY}, ["Last 30 days"]),
        ("?range=90d", {"data_from": ago(89), "data_to": TODAY}, ["Last 90 days"]),
        ("?range=1y", {"data_from": ago(364), "data_to": TODAY}, ["Last year"]),
        ("?range=all", {"all_time": True}, ["All time"]),
        ("?from=2026-01-02&to=2026-02-03",
         {"data_from": date(2026, 1, 2), "data_to": date(2026, 2, 3)}, []),
        ("?from=2026-01-02&to=", {"data_from": date(2026, 1, 2)}, []),
        ("?range=30d&to=2026-02-03", {"data_to": date(2026, 2, 3)}, []),
    ],
)  # fmt: skip
def test_the_page_shows_any_period(query: str, asked: dict[str, Any], choice: list[str]) -> None:
    html, was_asked = shown(query)
    assert was_asked == asked
    assert active(html) == choice


@pytest.mark.req("UI-19")
@pytest.mark.parametrize(
    "query", ["?range=2d", "?from=1/2/2026", "?from=2026-02-01&to=2026-01-01", "?to=9999-12-31"]
)
def test_a_period_that_makes_no_sense_is_refused(query: str) -> None:
    assert ui_client(Factory(analysis=overview())).get(f"{PAGE}{query}").status_code == 400


@pytest.mark.req("UI-19")
def test_the_page_says_when_a_period_leaves_something_out() -> None:
    old = overview(date(2020, 1, 1), date(2020, 3, 30))
    html, _ = shown("", old)
    assert "The last 90 days have no data" in html and active(html) == []
    assert 'value="2020-01-01"' in html and 'value="2020-03-30"' in html
    empty = overview(totals=AnalysisTotals(), latest_day=date(2020, 3, 30), undated=UNDATED)
    html, _ = shown("?range=30d", empty)
    assert "No data in this period. The latest is from 2020-03-30." in html
    assert f"{PAGE}?from=2020-01-01&amp;to=2020-03-30" in html
    assert "2 analysed files have no known date (1 with issues)" in html
    html, _ = shown("?range=all", overview(all_time=True, undated=UNDATED))
    assert "no known date" not in html


@pytest.mark.req("UI-19")
def test_the_period_stays_when_files_are_analysed_now() -> None:
    client = ui_client(Factory(analysis=overview()))
    assert f'action="{PAGE}/run?range=30d"' in client.get(f"{PAGE}?range=30d").text
    response = client.post(f"{PAGE}/run?range=30d", headers=SAME_ORIGIN, follow_redirects=False)
    assert response.headers["location"] == f"{PAGE}?range=30d&analysis_run={RUN_ID}"


@pytest.mark.req("UI-19", "UI-20")
def test_a_cell_leads_to_the_files_behind_it() -> None:
    first, last = date(2026, 1, 1), date(2026, 1, 31)
    weeks = [AnalysisPeriod(start=first, end=date(2026, 1, 4)),
             AnalysisPeriod(start=date(2026, 1, 5), end=last)]  # fmt: skip
    group = AnalysisGroup(
        name="Level <2>", paths=["l2/*", "x/*"], totals=AnalysisTotals(analysed=3, issues=1),
        cells=[AnalysisCell(start=first, files=1),
               AnalysisCell(start=weeks[1].start, files=2, failed=1)],
    )  # fmt: skip
    page = overview(
        first, last, groups=[group], periods=weeks, step=AnalysisStep.WEEK, customised=True,
        other=AnalysisTotals(analysed=5, issues=4),
    )  # fmt: skip
    html, _ = shown("?from=2026-01-01&to=2026-01-31", page)
    assert "Level &lt;2&gt;" in html and "one cell per week, 2026-01-01 to 2026-01-31" in html
    assert "5 more analysed files are in none of these rows, 4 with issues" in html
    assert "2026-01-05 to 2026-01-31: 2 files, 1 not readable" in html
    cells = re.findall(r'class="an-day an-(\w+)" href="([^"]+)"', html)
    assert [kind for kind, _ in cells] == ["clean", "failed"]
    assert parse_qs(urlsplit(cells[1][1].replace("&amp;", "&")).query) == {
        "view": ["issues"], "path": ["l2/*", "x/*"],
        "data_from": ["2026-01-05"], "data_to": ["2026-01-31"],
    }  # fmt: skip


@pytest.mark.req("UI-20")
def test_a_row_of_latest_versions_says_so_and_leads_to_them() -> None:
    day = AnalysisPeriod(start=TODAY, end=TODAY)
    found = {"paths": ["a/*"], "totals": AnalysisTotals(analysed=2, issues=1),
             "cells": [AnalysisCell(start=TODAY, files=2, gaps=1)]}  # fmt: skip
    groups = [
        AnalysisGroup(name="New", latest_only=True, **found),
        AnalysisGroup(name="All", **found),
    ]
    page = overview(groups=groups, periods=[day], customised=True,
                    older=AnalysisTotals(analysed=3, issues=2))  # fmt: skip
    html, _ = shown("", page)
    new, every = html.split('class="an-group"')[1:]
    assert ("latest only" in new, "latest only" in every.split("</section>")[0]) == (True, False)
    links = re.findall(r'href="([^"]*path=[^"]*)"', new)
    assert len(links) == 3 and all("latest_only=1" in link for link in links)
    assert "latest_only" not in every.split("</section>")[0]
    assert "3 older versions are left out of these rows, 2 with issues" in html


# --- the rows -----------------------------------------------------------------------------


def post(
    factory: Factory, do: str, *rows: tuple[str, str], seen: str = "", latest: Sequence[str] = ()
) -> Any:
    form = {"do": do, "seen": seen, "name": [r[0] for r in rows], "paths": [r[1] for r in rows],
            "latest_only": list(latest)}  # fmt: skip
    return ui_client(factory).post(ROWS, data=form, headers=SAME_ORIGIN, follow_redirects=False)


def saved(factory: Factory) -> list[Any]:
    return [asked for c in factory.made for name, asked in c.calls if name == "set_analysis_rows"]


def typed(html: str) -> list[tuple[str, str]]:
    names = re.findall(r'name="name" value="([^"]*)"', html)
    paths = re.findall(r"<textarea[^>]*>([^<]*)</textarea>", html)
    return list(zip(names, paths, strict=True))


@pytest.mark.req("UI-20")
def test_the_editor_starts_from_what_the_page_shows() -> None:
    groups = [AnalysisGroup(name="a/**", paths=["a/**"])]
    html = ui_client(Factory(analysis=overview(groups=groups))).get(ROWS).text
    assert typed(html) == [("", "a/**")]
    assert "Go back to one row per pattern" not in html
    rows = AnalysisRows(rows=[AnalysisRow(name="One", paths=["a/*", "b/*"])])
    html = ui_client(Factory(analysis=overview(), rows=rows)).get(ROWS).text
    assert typed(html) == [("One", "a/*\nb/*")]
    assert "Go back to one row per pattern" in html


@pytest.mark.req("UI-20")
def test_saving_the_rows() -> None:
    factory = Factory(analysis=overview())
    response = post(factory, "save", ("One", "a/*\r\n\r\n b/* "), ("", ""), ("", "c/*"))
    assert (response.status_code, response.headers["location"]) == (303, PAGE)
    assert saved(factory) == [
        [AnalysisRow(name="One", paths=["a/*", "b/*"]), AnalysisRow(name="c/*", paths=["c/*"])]
    ]
    factory = Factory(analysis=overview())
    assert post(factory, "reset").status_code == 303
    assert saved(factory) == [[]]


@pytest.mark.req("UI-20")
@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([("One", "a/*"), ("Two", "")], "Give at least one path"),
        ([("One", "/a")], "non-empty relative"),
        ([("One", "a"), ("One", "b")], "two rows are called"),
        ([(str(i), "a") for i in range(51)], "at most 50"),
    ],
)
def test_wrong_rows_are_shown_again_and_not_saved(
    rows: list[tuple[str, str]], message: str
) -> None:
    factory = Factory(analysis=overview())
    response = post(factory, "save", *rows)
    assert response.status_code == 422
    assert message in response.text and "Nothing was saved" in response.text
    assert typed(response.text) == rows
    assert saved(factory) == []


@pytest.mark.req("UI-20")
@pytest.mark.parametrize(
    ("do", "names"),
    [
        ("add", ["1", "2", "3", ""]), ("remove-1", ["1", "3"]), ("up-2", ["1", "3", "2"]),
        ("down-0", ["2", "1", "3"]), ("up-0", ["1", "2", "3"]), ("down-2", ["1", "2", "3"]),
    ],
)  # fmt: skip
def test_rows_are_arranged_without_saving(do: str, names: list[str]) -> None:
    factory = Factory(analysis=overview())
    response = post(factory, do, ("1", "a"), ("2", "b"), ("3", "c"))
    assert (response.status_code, [name for name, _ in typed(response.text)]) == (200, names)
    assert saved(factory) == []


def ticked(html: str) -> list[str]:
    return re.findall(r'name="latest_only" value="(\d+)" checked', html)


@pytest.mark.req("UI-20")
@pytest.mark.parametrize(
    ("do", "expected"),
    [("add", ["1"]), ("remove-0", ["0"]), ("remove-1", []), ("up-1", ["0"]), ("down-1", ["2"]),
     ("check", ["1"])],
)  # fmt: skip
def test_latest_only_stays_with_its_row(do: str, expected: list[str]) -> None:
    html = post(Factory(analysis=overview()), do, ("1", "a"), ("2", "b"), ("3", "c"), latest="1")
    assert ticked(html.text) == expected


@pytest.mark.req("UI-20")
def test_latest_only_is_counted_saved_and_shown_again() -> None:
    summary = FileAnalysisSummary(indexed_date=datetime.now(UTC))
    changes = {"path": "b/x.csv", "is_latest": True, "analysis": summary}
    files = [make_file(1).model_copy(update=changes)]
    factory = Factory(files=files, analysis=overview())
    rows = ("One", "a/*"), ("", ""), ("Two", "b/*")
    html = post(factory, "check", *rows, latest=["2"]).text
    asked = [found for c in factory.made for name, found in c.calls if name == "find"]
    assert [found["latest_only"] for found in asked] == [False, True]
    assert html.count("older versions left out") == 1
    # The blank row before it is dropped; the choice does not move to another row.
    assert post(factory, "save", *rows, latest=["2"]).status_code == 303
    expected = [AnalysisRow(name="One", paths=["a/*"]),
                AnalysisRow(name="Two", paths=["b/*"], latest_only=True)]  # fmt: skip
    assert saved(factory) == [expected]
    factory = Factory(analysis=overview(), rows=AnalysisRows(rows=expected))
    assert ticked(ui_client(factory).get(ROWS).text) == ["1"]


@pytest.mark.req("UI-20")
@pytest.mark.parametrize("do", ["remove-9", "up-x", "up-\u00b2", "nonsense", ""])
def test_an_unknown_action_is_refused(do: str) -> None:
    assert post(Factory(analysis=overview()), do, ("1", "a")).status_code == 400


@pytest.mark.req("UI-20")
def test_the_files_of_each_row_are_counted() -> None:
    factory = Factory(analysis=overview())
    html = post(factory, "check", ("One", "a/*"), ("Bad", "/x"), ("", "")).text
    assert "Matches no analysed file" in html and "non-empty relative" in html
    asked = [found for c in factory.made for name, found in c.calls if name == "find"]
    assert [found["path"] for found in asked] == [["a/*"]]


@pytest.mark.req("UI-20")
def test_a_save_does_not_silently_remove_what_others_did() -> None:
    now = datetime(2026, 5, 1, tzinfo=UTC)
    kept = AnalysisRows(
        rows=[AnalysisRow(name="Keep", paths=["k/*"])], updated_at=now, updated_by="ann"
    )
    factory = Factory(analysis=overview(), rows=kept)
    response = post(factory, "save", ("", ""), seen=now.isoformat())
    assert response.status_code == 422 and "There is no row to save" in response.text
    response = post(factory, "save", ("One", "a/*"))
    assert response.status_code == 422 and "ann changed the rows since" in response.text
    assert typed(response.text) == [("One", "a/*")] and saved(factory) == []
    seen = re.findall(r'name="seen" value="([^"]+)"', response.text)[0]
    assert post(factory, "save", ("One", "a/*"), seen=seen).status_code == 303


@pytest.mark.req("UI-20")
def test_the_editor_is_not_there_without_file_analysis() -> None:
    response = ui_client(Factory()).get(ROWS, follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, PAGE)


@pytest.mark.req("UI-20", "UI-15")
def test_only_an_operator_on_this_site_sets_the_rows() -> None:
    factory = Factory(analysis=overview(), action_error=OPERATOR_ONLY)
    assert post(factory, "save", ("1", "a")).status_code == 403
    other = {"Origin": "http://evil"}
    data = {"do": "save", "name": "1", "paths": "a"}
    assert ui_client(factory).post(ROWS, data=data, headers=other).status_code == 403


# --- files by the date of their data ------------------------------------------------------


@pytest.mark.req("UI-19")
def test_files_can_be_found_by_the_date_of_their_data() -> None:
    factory = Factory(files=[make_file(1)], analysis=overview())
    query = "path=a/*&path=b/*&data_from=2026-01-05&data_to=2026-01-06"
    html = ui_client(factory).get(f"/projects/demo/files?{query}").text
    asked = next(found for c in factory.made for name, found in c.calls if name == "find")
    assert asked["path"] == ["a/*", "b/*"]
    assert asked["data_from"] == datetime(2026, 1, 5, tzinfo=UTC)
    assert asked["data_to"] == datetime.combine(date(2026, 1, 6), time.max, UTC)
    assert "2026-01-05 \u2013 2026-01-06" in html
    text = html.replace("&amp;", "&").replace("%2A", "*").replace("%2F", "/")
    assert "?path=b/*&data_from=2026-01-05&data_to=2026-01-06" in text  # without the first path
