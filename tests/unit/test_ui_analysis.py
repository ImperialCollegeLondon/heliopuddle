"""The Analysis page, a file's analysis card and finding files with data issues (UI-18)."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from heliopuddle.server.schemas import (
    AnalysisCell,
    AnalysisCounts,
    AnalysisFilter,
    AnalysisGroup,
    AnalysisPeriod,
    AnalysisRunResult,
    AnalysisStatus,
    AnalysisTotals,
    FileAnalysisRead,
    FileAnalysisSummary,
    FileRead,
    ProjectAnalysis,
)
from heliopuddle.server.ui.pages.analysis.timeline import timeline
from heliopuddle.server.ui.pages.analysis.view import file_view, groups_view
from heliopuddle.server.ui.pages.files.filters import FileFilters
from heliopuddle.server.ui.shared import refresh
from heliopuddle.server.ui.shared.format import span
from heliopuddle.server.ui.shared.summary import attention_items
from tests.unit import _ui_helpers as _fixtures
from tests.unit._ui_helpers import RUN_ID, SAME_ORIGIN, Factory, make_file, ui_client

_no_prefect_env = _fixtures._no_prefect_env

pytestmark = pytest.mark.req("UI-18")

T0 = datetime(2026, 1, 1, tzinfo=UTC)
PAGE, STATUS = "/projects/demo/analysis", "/projects/demo/analysis-status"


def run(start: float, end: float, **extra: Any) -> dict[str, Any]:
    """One entry of a gap list, in seconds after :data:`T0`."""
    begin, stop = (T0 + timedelta(seconds=s) for s in (start, end))
    return {
        "start_time": begin.isoformat(),
        "end_time": stop.isoformat(),
        "duration_seconds": end - start,
        **extra,
    }


def found(**values: Any) -> FileAnalysisRead:
    base: dict[str, Any] = {
        "file_id": 1,
        "indexed_date": T0,
        "record_count": 900,
        "first_timestamp": T0,
        "last_timestamp": T0 + timedelta(seconds=1000),
        "has_gaps": False,
    }
    return FileAnalysisRead(**(base | values))


def analysed(i: int, analysis: FileAnalysisRead) -> FileRead:
    return make_file(i, analysis=FileAnalysisSummary(**analysis.model_dump()))


def overview(status: AnalysisStatus | None = None, **values: Any) -> ProjectAnalysis:
    return ProjectAnalysis(
        enabled=True, paths_to_match=["**"], status=status or AnalysisStatus(), **values
    )


def days(first: date, count: int) -> list[AnalysisPeriod]:
    found = [first + timedelta(days=i) for i in range(count)]
    return [AnalysisPeriod(start=day, end=day) for day in found]


def file_page(analysis: FileAnalysisRead, **values: Any) -> str:
    factory = Factory(
        files=[analysed(1, analysis)], analyses={1: analysis}, analysis=overview(), **values
    )
    response = ui_client(factory).get("/projects/demo/files/1")
    assert response.status_code == 200
    return response.text


# --- the file page ----------------------------------------------------------------------


def test_a_file_shows_everything_that_was_found_in_it() -> None:
    html = file_page(
        found(
            has_gaps=True, gap_count=1, gaps=[run(400, 500)],
            total_gap_duration=timedelta(seconds=100),
            total_time_without_gaps=timedelta(seconds=900),
            min_delta_between_timestamps=timedelta(seconds=1),
            median_delta_between_timestamps=timedelta(seconds=1),
            max_delta_between_timestamps=timedelta(seconds=100),
            has_bad_data=True, nan_gap_count=1,
            nan_gaps=[run(10, 19, column="b<x>", count=10)],
            has_missing_data=True, missing_data_gap_count=1,
            missing_data_gaps=[run(10, 12, column="b<x>", count=3)],
            column_stats={"b<x>": {
                "null_count": 3, "total_count": 900, "bad_data_count": 7,
                "out_of_range_count": 2, "min": -1.5, "max": 2.25, "mean": None,
            }},
            cdf_attributes={"Parents": ["a.cdf", "b.cdf"], "Level": "2"},
            pattern="data/*.csv", notes=["Not in the file, so not checked: temp."],
        )
    )  # fmt: skip
    for text in (
        "1 gap", "bad data", "missing data",  # the pills
        "Covered", "90%", "1 min 40 s in gaps", "16 min 40 s", "Typical interval",
        "b&lt;x&gt;", "0.8%", "0.3%", "2 out of range", "-1.5", "2.25",
        "a.cdf, b.cdf", "data/*.csv", "Not in the file, so not checked: temp.",
    ):  # fmt: skip
        assert text in html, text
    assert "2026-01-01 00:06:40 to 2026-01-01 00:08:20 UTC, 1 min 40 s" in html  # a hover text
    assert 'style="left: 40.0%; width: 10.0%"' in html
    assert "b<x>" not in html


def test_a_file_that_could_not_be_analysed_says_why() -> None:
    html = file_page(
        FileAnalysisRead(file_id=1, indexed_date=T0, error="ValueError: <not> a CDF file")
    )
    assert "analysis failed" in html and "ValueError: &lt;not&gt; a CDF file" in html
    assert "an-timeline" not in html and "an-tile" not in html


def test_a_changed_file_is_marked_until_it_is_analysed_again() -> None:
    page = file_page(found(out_of_date=True))
    assert "will be analysed again" in page and "out of date" in page
    assert "out of date" not in file_page(found())


def test_the_card_appears_only_where_the_project_analyses_files() -> None:
    on = ui_client(Factory(files=[make_file(1)], analysis=overview()))
    assert "Not analysed." in on.get("/projects/demo/files/1").text
    off = ui_client(Factory(files=[make_file(1)]))
    assert "Data analysis" not in off.get("/projects/demo/files/1").text


def test_a_file_can_be_analysed_again_from_its_page() -> None:
    factory = Factory(files=[make_file(1)], analysis=overview())
    client = ui_client(factory)
    response = client.post(
        "/projects/demo/files/1/analyse", headers=SAME_ORIGIN, follow_redirects=False
    )
    target = f"/projects/demo/files/1?analysis_run={RUN_ID}#analysis"
    assert (response.status_code, response.headers["location"]) == (303, target)
    assert ("analyse_files", [1]) in factory.made[-1].calls
    assert "File analysis submitted" in client.get(target).text


# --- the timeline -----------------------------------------------------------------------


def test_short_gaps_stay_visible_and_close_ones_become_one_mark() -> None:
    gaps = [run(500, 500.001), run(501, 501.001), run(999.9, 1000)]
    shown = timeline(found(gaps=gaps, gap_count=2000, has_gaps=True))
    assert shown is not None
    (lane,) = shown.lanes
    first, last = lane.marks
    assert first.width >= 0.4 and "(2 close together)" in first.title
    assert last.left + last.width <= 100  # stays inside the bar
    assert lane.note == "first 3 of 2,000"


@pytest.mark.parametrize(
    ("length", "ticks"),
    [
        (timedelta(minutes=2), ["00:00:00", "00:00:30", "00:01:00", "00:01:30", "00:02:00"]),
        (timedelta(hours=4), ["00:00", "01:00", "02:00", "03:00", "04:00"]),
        (timedelta(days=2), ["01-01 00:00", "01-01 12:00", "01-02 00:00", "01-02 12:00",
                             "01-03 00:00"]),
        (timedelta(days=8), ["2026-01-01", "2026-01-03", "2026-01-05", "2026-01-07",
                             "2026-01-09"]),
    ],
)  # fmt: skip
def test_the_axis_fits_the_length(length: timedelta, ticks: list[str]) -> None:
    shown = timeline(found(last_timestamp=T0 + length))
    assert shown is not None and [text for _, text in shown.ticks] == ticks


def test_without_a_time_range_there_is_no_timeline() -> None:
    assert timeline(found(last_timestamp=T0)) is None
    assert timeline(found(first_timestamp=None, last_timestamp=None)) is None


@pytest.mark.parametrize(
    ("covered", "shown"), [(1000, "100%"), (999.9999, ">99.9%"), (0.1, "<0.1%"), (505, "50.5%")]
)
def test_a_small_gap_is_never_rounded_away(covered: float, shown: str) -> None:
    view = file_view(found(total_time_without_gaps=timedelta(seconds=covered)))
    assert ("Covered", shown) in [tile[:2] for tile in view["tiles"]]


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0 s"), (0.0000078125, "8 µs"), (0.0078125, "7.812 ms"), (0.5, "500 ms"), (4, "4 s"),
     (59.99, "60 s"), (60, "1 min"), (200, "3 min 20 s"), (86400, "1 day"), (187_200, "2 days 4 h"),
     (90_000, "1 day 1 h")],
)  # fmt: skip
def test_lengths_of_time_are_readable(seconds: float, text: str) -> None:
    assert span(timedelta(seconds=seconds)) == text


# --- the analysis page ------------------------------------------------------------------


def test_the_page_shows_the_figures_and_leads_to_the_files() -> None:
    bad = found(has_bad_data=True, nan_gap_count=2)
    group = AnalysisGroup(
        name="data/*.csv",
        paths=["data/*.csv"],
        totals=AnalysisTotals(analysed=3, issues=2, gaps=1, bad_data=1),
        records=12345,
        cells=[
            AnalysisCell(start=date(2026, 1, 1), files=2, gaps=1, bad_data=1),
            AnalysisCell(start=date(2026, 1, 3), files=1),
        ],
    )
    page = overview(
        totals=AnalysisTotals(analysed=1234, issues=2, gaps=1, bad_data=1, failed=7),
        groups=[group],
        first_day=date(2026, 1, 1),
        last_day=date(2026, 1, 3),
        periods=days(date(2026, 1, 1), 3),
    )
    html = ui_client(Factory(files=[analysed(1, bad), make_file(2)], analysis=page)).get(PAGE).text
    assert "1,234" in html and "1,232 without issues" in html and "12,345 records" in html
    during = "data_from=2026-01-01&amp;data_to=2026-01-03"
    assert f"?analysis=analysed&amp;{during}" in html
    for kind in ("gaps", "bad_data", "missing_data", "failed"):
        assert f'href="/projects/demo/files?analysis={kind}&amp;{during}"' in html
    assert "file-1.csv" in html and "file-2.csv" not in html
    html = html.replace("%2F", "/")
    assert f"/projects/demo/files?view=issues&amp;{during}&amp;path=data/%2A.csv" in html
    one_day = "data_from=2026-01-01&amp;data_to=2026-01-01"
    assert f"/projects/demo/files?view=issues&amp;{one_day}&amp;path=data/%2A.csv" in html
    assert "2026-01-01: 2 files, 1 with bad data, 1 with gaps" in html
    kinds = [cell["kind"] for cell in groups_view(page, "/files")[0]["cells"]]
    assert kinds == ["bad", "none", "clean"]


def test_a_project_without_analysis_is_told_how_to_switch_it_on() -> None:
    factory = Factory()
    html = ui_client(factory).get(PAGE).text
    assert "File analysis is off for this project" in html and "paths_to_match:" in html
    assert "find" not in [name for name, _ in factory.made[-1].calls]


def _status(**values: Any) -> AnalysisStatus:
    now = datetime.now(UTC)
    base: dict[str, Any] = {
        "state": "running", "started_at": now, "updated_at": now, "runs": 2, "total": 10,
        "position": "data/a<b.csv", "percent": 40,
        "counts": AnalysisCounts(analysed=3, with_issues=1, failed=1, skipped=2),
    }  # fmt: skip
    return AnalysisStatus(**(base | values))


@pytest.mark.parametrize(
    ("status", "texts"),
    [
        (_status(), ["analysing 40%", 'aria-valuenow="40"', "data/a&lt;b.csv", "run 2",
                     "could not be analysed", "left for the next run", 'data-refresh="5"']),
        (_status(state="waiting", percent=None), [">analysing<", "to let other work go first"]),
        (_status(state="retrying", error="x<y"), ["retrying", "within 5 minutes", "x&lt;y"]),
        (_status(state="failed"), [">failed<", "The next change or index continues"]),
        (_status(state="stalled"), [">stopped<", 'data-refresh="15"']),
        (AnalysisStatus(schedule="0 5 * * *", next_at=T0), ["not started", "0 5 * * *",
                                                            "next 2026-01-01"]),
        (
            AnalysisStatus(
                state="finished", schedule=None,
                last=AnalysisRunResult(started_at=T0, finished_at=T0 + timedelta(minutes=3),
                                       counts=AnalysisCounts(analysed=5)),
            ),
            ["up to date", "in 3 min and 1 run", "within a minute after files change"],
        ),
    ],
)  # fmt: skip
def test_the_status_says_what_is_going_on(status: AnalysisStatus, texts: list[str]) -> None:
    html = ui_client(Factory(analysis=overview(status))).get(STATUS).text
    assert f'data-live="{STATUS}"' in html and "<html" not in html
    for text in texts:
        assert text in html, text


def test_only_a_few_status_refreshes_run_at_once() -> None:
    client = ui_client(Factory(analysis=overview()))
    held = [refresh._refreshes.acquire(blocking=False) for _ in range(refresh.MAX_REFRESHES)]
    try:
        assert client.get(STATUS).status_code == 503
    finally:
        for _ in filter(None, held):
            refresh._refreshes.release()


def test_new_files_can_be_analysed_now() -> None:
    factory = Factory(analysis=overview())
    client = ui_client(factory)
    response = client.post(f"{PAGE}/run", headers=SAME_ORIGIN, follow_redirects=False)
    assert response.headers["location"] == f"{PAGE}?analysis_run={RUN_ID}"
    assert ("analyse_files", None) in factory.made[-1].calls
    assert client.post(f"{PAGE}/run", headers={"Origin": "http://evil"}).status_code == 403


# --- the file list and the overview -----------------------------------------------------


def _mixed() -> Factory:
    files = [
        analysed(1, found()),
        analysed(2, found(has_gaps=True, gap_count=2)),
        analysed(3, found(error="broken")),
        make_file(4),
    ]
    return Factory(files=files, analysis=overview())


def listed(html: str) -> list[int]:
    return sorted({int(i) for i in re.findall(r"file-(\d)\.csv", html)})


@pytest.mark.parametrize(
    ("query", "ids"),
    [
        ("view=issues", [2, 3]), ("analysis=gaps", [2]), ("analysis=gaps&analysis=clean", [1, 2]),
        ("analysis=not_analysed", [4]), ("view=issues&analysis=failed", [3]), ("", [1, 2, 3, 4]),
    ],
)  # fmt: skip
def test_files_are_found_by_what_analysis_found(query: str, ids: list[int]) -> None:
    html = ui_client(_mixed()).get(f"/projects/demo/files?{query}").text
    assert listed(html) == ids


def test_the_file_list_shows_and_filters_the_findings() -> None:
    client = ui_client(_mixed())
    html = client.get("/projects/demo/files?analysis=bad_data,gaps").text
    assert "2 gaps" in html and "Data issues" in html and "+ Analysis" in html
    assert "bad data" in html  # the chip
    assert client.get("/projects/demo/files?analysis=odd").status_code == 400
    plain = ui_client(Factory(files=[make_file(1)])).get("/projects/demo/files").text
    assert "Data issues" not in plain and "+ Analysis" not in plain


def test_the_inspector_shows_the_headline() -> None:
    html = ui_client(_mixed()).get("/projects/demo/files?file=2").text
    assert "All that was found" in html and "/projects/demo/files/2#analysis" in html


def test_the_overview_counts_files_with_issues() -> None:
    html = ui_client(_mixed()).get("/projects/demo").text
    assert "2 files with data issues" in html and "1 with gaps, 1 not readable" in html
    assert "of 3 files analysed" in html
    assert "/projects/demo/files?view=issues" in html
    assert "Data issues" not in ui_client(Factory()).get("/projects/demo").text


# --- what is not known is not shown as good (UI-18) ---------------------------------------


def test_a_file_that_was_not_fully_checked_is_not_called_free_of_issues() -> None:
    page = file_page(found(incomplete=True, notes=["Without times"]))
    assert "partly checked" in page and "no issues" not in page


def test_the_timeline_shows_where_the_list_ends() -> None:
    whole = timeline(found(gaps=[run(100, 200)], gap_count=1))
    cut = timeline(found(gaps=[run(100, 200)], gap_count=12_345))
    assert whole is not None and cut is not None
    assert whole.lanes[0].unlisted is None
    last = max(mark.left + mark.width for mark in cut.lanes[0].marks)
    assert cut.lanes[0].unlisted == pytest.approx(last, abs=0.5)
    assert "an-unlisted" in file_page(found(gaps=[run(100, 200)], gap_count=12_345))


def test_a_check_that_is_off_is_not_shown_as_zero() -> None:
    stats = {"v": {"null_count": None, "total_count": 5, "bad_data_count": None}}
    assert file_page(found(column_stats=stats)).count("not checked") == 2


def test_an_analysis_filter_replaces_the_issues_view() -> None:
    filters = FileFilters.parse({"view": ["issues"], "analysis": ["clean"]})
    assert (filters.view, filters.analysis) == ("all", (AnalysisFilter.CLEAN,))


def test_a_failed_analysis_needs_attention() -> None:
    summary = SimpleNamespace(
        project="demo", storage_locations=[], analysis=AnalysisTotals(), analysis_state="failed"
    )
    (item,) = attention_items(summary, str, str, "the page")
    assert (item.title, item.url) == ("The last file analysis failed", "the page")


def test_short_files_have_fractions_on_the_axis() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    short = found(first_timestamp=start, last_timestamp=start + timedelta(seconds=5))
    line = timeline(short)
    assert line is not None
    assert [text for _, text in line.ticks][:2] == ["00:00:00.0", "00:00:01.2"]
