"""The file analysis flow: which files, limits, problems and progress (ANA-06 to ANA-08)."""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from heliopuddle.sandbox import LimitExceeded
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import AnalysisProgress, FileAnalysis, utcnow
from heliopuddle.server.models import analysis as analysis_db
from heliopuddle.server.models.run_state import shown_state
from heliopuddle.server.schemas import FileAnalysisRead
from heliopuddle.server.services import analysis, analysis_run
from heliopuddle.server.services.analysis import analyse_files
from heliopuddle.server.services.analysis_run import AnalysisRun
from heliopuddle.server.services.analysis_submit import ask_for_files, submit_analysis_runs
from heliopuddle.server.services.index import index
from heliopuddle.server.services.index_models import StorageUnavailableError
from heliopuddle.storage import StorageLocation
from tests.unit._analysis_helpers import config, seconds, write_csv
from tests.unit._index_helpers import by_path, put

pytestmark = pytest.mark.usefixtures("inline_prefect")

GOOD = seconds(0, 1, 2)
GAP = seconds(0, 1, 500)


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The runs submitted by the flow itself."""
    runs: list[dict[str, Any]] = []
    monkeypatch.setattr(
        analysis, "submit", lambda project, project_id, **kw: runs.append({"project": project} | kw)
    )
    return runs


@pytest.fixture
def demo(ctx: AppContext, started: list[dict[str, Any]], store: Path) -> AppContext:
    """The demo project with file analysis on, and nothing triggered by itself."""
    ctx.projects["demo"].file_analysis = config("v")
    return ctx


@pytest.fixture(autouse=True)
def no_triggers(monkeypatch: pytest.MonkeyPatch) -> None:
    from heliopuddle.server.services import index as index_module
    from heliopuddle.server.services import rule_notify

    monkeypatch.setattr(index_module, "trigger_analysis", lambda *a: False)
    monkeypatch.setattr(rule_notify, "trigger_analysis", lambda *a: False)


def write(store: Path, path: str, times: list[Any], values: list[Any] | None = None) -> None:
    """Write a CSV file that is old enough to be indexed."""
    target = write_csv(store / path, times, v=values or [1.0] * len(times))
    put(store, path, target.read_bytes())


def add(store: Path, path: str, times: list[Any], values: list[Any] | None = None) -> None:
    """Write a CSV file into the primary storage location and index it."""
    write(store, path, times, values)
    index.fn("demo", "primary")


def analysis_of(ctx: AppContext, path: str) -> FileAnalysisRead | None:
    with ctx.sessionmaker() as session:
        return analysis_db.get_analysis(session, by_path(ctx, path).id)


def tick(monkeypatch: pytest.MonkeyPatch, ctx: AppContext, files_per_run: int) -> None:
    """Let every file take a second, and limit runs to so many seconds."""
    clock = [0.0]
    real = AnalysisRun.analyse

    def analyse(self: AnalysisRun, file_id: int) -> None:
        clock[0] += 1
        real(self, file_id)

    monkeypatch.setattr(analysis_run, "monotonic", lambda: clock[0])
    monkeypatch.setattr(AnalysisRun, "analyse", analyse)
    ctx.settings.analysis_max_run_time = timedelta(seconds=files_per_run)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The paths analysed, without a child process each."""
    from heliopuddle.analysis.readers import analyse_file

    paths: list[str] = []

    def run(target: str, local: str, path: str, cfg: Any, **_: Any) -> Any:
        paths.append(path)
        return analyse_file(local, path, cfg)

    monkeypatch.setattr(analysis_run, "run_limited", run)
    return paths


# --- which files ----------------------------------------------------------------------


@pytest.mark.req("ANA-01", "ANA-02", "ANA-06")
def test_new_files_are_analysed_in_a_child_process(demo: AppContext, store: Path) -> None:
    add(store, "a/good.csv", GOOD)
    add(store, "a/gap.csv", GAP, [1.0, None, 3.0])
    put(store, "a/notes.txt", b"not data")
    index.fn("demo", "primary")
    summary = analyse_files.fn("demo")
    assert (summary.analysed, summary.with_issues, summary.failed) == (2, 1, 0)
    assert not summary.remaining
    found = analysis_of(demo, "a/gap.csv")
    assert found is not None
    assert (found.has_gaps, found.gap_count, found.has_missing_data) == (True, 1, True)
    assert (found.pattern, found.out_of_date, found.record_count) == ("**", False, 3)
    assert by_path(demo, "a/notes.txt").analysis is None
    good = by_path(demo, "a/good.csv").analysis
    assert good is not None
    assert not good.has_issues


@pytest.mark.req("ANA-07")
def test_a_file_is_analysed_again_only_when_it_changes(
    demo: AppContext, store: Path, reads: list[str]
) -> None:
    add(store, "a.csv", GOOD)
    add(store, "b.csv", GOOD)
    analyse_files.fn("demo")
    assert reads == ["b.csv", "a.csv"]  # the newest first
    analyse_files.fn("demo")
    assert len(reads) == 2
    add(store, "a.csv", GAP)
    before = by_path(demo, "a.csv").analysis
    assert before is not None
    assert before.out_of_date
    analyse_files.fn("demo")
    assert reads[2:] == ["a.csv"]
    after = by_path(demo, "a.csv").analysis
    assert after is not None
    assert (after.has_gaps, after.out_of_date) == (True, False)
    with demo.sessionmaker() as session:
        assert len(session.scalars(select(FileAnalysis)).all()) == 2


@pytest.mark.req("ANA-07")
def test_changed_settings_analyse_the_files_they_apply_to(
    demo: AppContext, store: Path, reads: list[str]
) -> None:
    two = [{"pattern": "a/**"}, {"pattern": "b/**"}]
    demo.projects["demo"].file_analysis = config(file_patterns=two)
    for path in ("a/x.csv", "b/x.csv", "c/x.csv"):
        add(store, path, GOOD)
    analyse_files.fn("demo")
    reads.clear()
    two[1]["expected_time_between_records"] = "00:00:05"
    demo.projects["demo"].file_analysis = config(file_patterns=two)
    analyse_files.fn("demo")
    assert reads == ["b/x.csv"]
    demo.projects["demo"].file_analysis = config(file_patterns=two, nan_sentinel=-1)
    analyse_files.fn("demo")
    assert sorted(reads[1:]) == ["a/x.csv", "b/x.csv", "c/x.csv"]


@pytest.mark.req("ANA-07")
def test_files_asked_for_come_first(demo: AppContext, store: Path, reads: list[str]) -> None:
    for name in ("a.csv", "b.csv"):
        add(store, name, GOOD)
    analyse_files.fn("demo")
    add(store, "c.csv", GOOD)
    reads.clear()
    ask_for_files(demo, 1, [by_path(demo, "a.csv").id], None)
    ask_for_files(demo, 1, [], "zzz/**")
    assert by_path(demo, "a.csv").analysis.out_of_date  # type: ignore[union-attr]
    analyse_files.fn("demo")
    assert reads == ["a.csv", "c.csv"]


@pytest.mark.req("ANA-07")
def test_files_no_longer_in_config_lose_their_analysis(
    demo: AppContext, store: Path, reads: list[str]
) -> None:
    add(store, "a/x.csv", GOOD)
    add(store, "b/x.csv", GOOD)
    analyse_files.fn("demo")
    demo.projects["demo"].file_analysis = config(paths_to_match=["a/**"])
    submit_analysis_runs(demo)
    assert analysis_of(demo, "b/x.csv") is None
    assert analysis_of(demo, "a/x.csv") is not None
    demo.projects["demo"].file_analysis = None
    submit_analysis_runs(demo)
    assert analysis_of(demo, "a/x.csv") is None
    with demo.sessionmaker() as session:
        assert analysis_db.get_progress(session, 1) is None


@pytest.mark.req("ANA-01")
def test_a_project_without_the_setting_has_nothing_to_do(ctx: AppContext) -> None:
    assert analyse_files.fn("demo").analysed == 0
    with pytest.raises(LookupError):
        analyse_files.fn("nope")


# --- runs -----------------------------------------------------------------------------


@pytest.mark.req("ANA-08")
def test_a_long_analysis_takes_several_runs(
    demo: AppContext,
    store: Path,
    reads: list[str],
    started: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(5):
        add(store, f"{i}.csv", GOOD)
    tick(monkeypatch, demo, 2)
    first = analyse_files.fn("demo")
    assert (first.analysed, first.stopped, first.runs) == (2, "time", 1)
    with demo.sessionmaker() as session:
        progress = analysis_db.get_progress(session, 1)
        assert progress is not None
        assert (progress.status, progress.total, progress.runs) == ("waiting", 5, 1)
    assert (started[0]["project"], started[0]["at"]) == ("demo", None)
    analyse_files.fn("demo")
    last = analyse_files.fn("demo")
    assert (last.analysed, last.stopped, last.runs) == (5, "finished", 3)
    assert len(started) == len({s["key"] for s in started}) == 2
    assert reads == ["4.csv", "3.csv", "2.csv", "1.csv", "0.csv"]
    with demo.sessionmaker() as session:
        progress = analysis_db.get_progress(session, 1)
        assert progress is not None
        assert progress.status == "finished"
        assert progress.pass_started_at is None
        assert progress.last_result is not None
        assert progress.last_result["counts"]["analysed"] == 5


@pytest.mark.req("ANA-08")
def test_a_run_makes_room_for_more_urgent_work(
    demo: AppContext,
    store: Path,
    reads: list[str],
    started: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(3):
        add(store, f"{i}.csv", GOOD)
    monkeypatch.setattr(analysis, "LOOK_EVERY_S", 0)
    monkeypatch.setattr(analysis, "_others_wait", lambda: len(reads) >= 1)
    summary = analyse_files.fn("demo")
    assert (summary.analysed, summary.stopped) == (1, "made room")
    assert started[0]["at"] is not None


@pytest.mark.req("ANA-08")
def test_progress_that_stops_moving_is_shown_as_stalled(demo: AppContext) -> None:
    now = utcnow()
    assert shown_state("running", now, now) == "running"
    assert shown_state("running", now - timedelta(minutes=6), now) == "stalled"
    assert shown_state("retrying", now - timedelta(minutes=6), now) == "retrying"
    assert shown_state(None, None, now) == "never"
    waits = AnalysisProgress(status="waiting", updated_at=now - timedelta(minutes=30))
    assert analysis_db.analysis_state(waits, now) == "waiting"  # for the runs of other projects


# --- problems --------------------------------------------------------------------------


@pytest.mark.req("ANA-06")
def test_a_broken_file_is_reported_and_not_tried_again(
    demo: AppContext, store: Path, reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()  # the real child process
    monkeypatch.setattr(analysis, "submit", lambda *a, **k: None)
    demo.projects["demo"].file_analysis = config("v")
    put(store, "broken.cdf", b"no cdf")
    add(store, "good.csv", GOOD)
    summary = analyse_files.fn("demo")
    assert (summary.analysed, summary.failed) == (1, 1)
    found = analysis_of(demo, "broken.cdf")
    assert found is not None
    assert found.error is not None
    assert "is not a CDF file" in found.error
    assert str(store) not in found.error
    assert found.has_issues
    assert not found.out_of_date
    assert analyse_files.fn("demo").failed == 0


@pytest.mark.req("ANA-06")
@pytest.mark.parametrize(("limit", "text"), [("time", "longer than"), ("memory", "more memory")])
def test_a_file_over_a_limit_is_reported(
    demo: AppContext, store: Path, monkeypatch: pytest.MonkeyPatch, limit: Any, text: str
) -> None:
    def stopped(*_: Any, **__: Any) -> None:
        raise LimitExceeded(limit)

    add(store, "a.csv", GOOD)
    monkeypatch.setattr(analysis_run, "run_limited", stopped)
    assert analyse_files.fn("demo").failed == 1
    found = analysis_of(demo, "a.csv")
    assert found is not None
    assert text in (found.error or "")
    assert analyse_files.fn("demo").failed == 0


@pytest.mark.req("ANA-06")
def test_a_file_that_cannot_be_read_now_is_tried_again_by_the_next_run(
    demo: AppContext, store: Path, reads: list[str]
) -> None:
    add(store, "a.csv", GOOD)
    add(store, "b.csv", GOOD)
    os.chmod(store / "b.csv", 0)
    if os.access(store / "b.csv", os.R_OK):
        pytest.skip("runs as a user who may read everything")
    summary = analyse_files.fn("demo")
    assert (summary.analysed, summary.failed) == (1, 1)
    found = analysis_of(demo, "b.csv")
    assert found is not None
    assert found.error == "The file could not be read (PermissionError)."
    os.chmod(store / "b.csv", 0o644)
    summary = analyse_files.fn("demo")
    assert (summary.analysed, summary.failed) == (1, 0)


@pytest.mark.req("ANA-07")
def test_a_file_that_changed_meanwhile_is_left_to_the_index(
    demo: AppContext, store: Path, reads: list[str]
) -> None:
    add(store, "a.csv", GOOD)
    write(store, "a.csv", GAP)  # not indexed yet
    assert analyse_files.fn("demo").skipped == 1
    assert analysis_of(demo, "a.csv") is None
    index.fn("demo", "primary")
    assert analyse_files.fn("demo").analysed == 1


@pytest.mark.req("ANA-07")
def test_a_result_for_replaced_content_is_not_saved(demo: AppContext, store: Path) -> None:
    add(store, "a.csv", GOOD)
    file = by_path(demo, "a.csv")

    def save(file_hash: str) -> bool:
        with demo.write_session() as session:
            return analysis_db.save_result(
                session, file.id, file_hash, config_hash="x", pattern=None, values={}
            )

    assert not save("other")
    assert save(file.hash)


@pytest.mark.req("ANA-06")
def test_storage_that_does_not_answer_is_tried_again_later(
    demo: AppContext,
    store: Path,
    reads: list[str],
    started: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(3):
        add(store, f"{i}.csv", GOOD)

    def down(self: StorageLocation) -> bool:
        raise ConnectionError("no route")

    def progress() -> tuple[str | None, int]:
        with demo.sessionmaker() as session:
            row = analysis_db.get_progress(session, 1)
            assert row is not None and row.counts is not None
            assert "no route" in (row.error or "")
            return row.status, row.counts["skipped"]

    with monkeypatch.context() as patch:
        patch.setattr(StorageLocation, "check_root", down)
        for attempt in range(3):  # each run ends, so that other projects get their turn
            assert analyse_files.fn("demo", attempt=attempt).stopped == "failed"
            assert started[-1]["attempt"] == attempt + 1
            delay = started[-1]["at"] - utcnow()
            assert timedelta(minutes=4) < delay <= timedelta(minutes=5)
            assert progress() == ("retrying", 0)
        with pytest.raises(StorageUnavailableError, match="no route"):
            analyse_files.fn("demo", attempt=3)
    assert (len(started), reads) == (3, [])
    assert progress() == ("failed", 0)
    assert analysis_of(demo, "0.csv") is None  # not the file's fault
    assert analyse_files.fn("demo").analysed == 3


@pytest.mark.req("ANA-06")
def test_storage_without_local_paths_is_read_through_a_copy(
    demo: AppContext, store: Path, reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add(store, "a.csv", GAP)
    monkeypatch.setattr(analysis_run.backends, "local_path", lambda fs, path: None)
    assert analyse_files.fn("demo").with_issues == 1
    demo.settings.analysis_max_bytes = 10  # type: ignore[assignment]
    ask_for_files(demo, 1, [], "**")
    assert analyse_files.fn("demo").failed == 1
    found = analysis_of(demo, "a.csv")
    assert found is not None
    assert "HELIOPUDDLE_ANALYSIS_MAX_BYTES" in (found.error or "")


# --- looking for other work --------------------------------------------------------------


@pytest.mark.req("ANA-08")
@pytest.mark.parametrize("late", [[], [object()]])
def test_looking_for_late_runs(monkeypatch: pytest.MonkeyPatch, late: list[Any]) -> None:
    import prefect.client.orchestration as orchestration

    asked: list[dict[str, Any]] = []

    def read(**kwargs: Any) -> list[Any]:
        asked.append(kwargs)
        return late

    class Client(SimpleNamespace):
        def __enter__(self) -> Client:
            return self

        def __exit__(self, *_: object) -> None:
            return None

    make: Callable[..., Any] = lambda **_: Client(read_flow_runs=read)  # noqa: E731
    monkeypatch.setattr(orchestration, "get_client", make)
    assert analysis._others_wait() is bool(late)
    assert asked[0]["flow_run_filter"].state.name.any_ == ["Late"]


@pytest.mark.req("ANA-08")
def test_not_reaching_prefect_does_not_stop_an_analysis() -> None:
    assert analysis._others_wait() is False


@pytest.mark.req("ANA-06")
@pytest.mark.parametrize(
    ("text", "storage"),
    [
        ("[Errno 5] Input/output error", True),
        ("[Errno 13] Permission denied", True),
        ("[Errno 22] Invalid argument", False),  # what a damaged file can cause
        ("no errno", False),
    ],
)
def test_which_errors_are_the_storages_fault(text: str, storage: bool) -> None:
    assert analysis_run._is_storage_error(text) is storage


@pytest.mark.req("ANA-07")
def test_analyses_with_other_settings_show_as_out_of_date(
    demo: AppContext, store: Path, reads: list[str]
) -> None:
    add(store, "a.csv", GOOD)
    index.fn("demo", "primary")
    analyse_files.fn("demo")
    same = demo.projects["demo"].file_analysis
    assert same is not None
    other = same.model_copy(update={"nan_sentinel": -5.0})
    with demo.sessionmaker() as session:
        assert analysis_db.rows_with_old_settings(session, 1, same) == []
        assert len(analysis_db.rows_with_old_settings(session, 1, other)) == 1
    demo.projects["demo"].file_analysis = other
    submit_analysis_runs(demo)
    with demo.sessionmaker() as session:
        assert analysis_db.rows_with_old_settings(session, 1, other) == []  # marked
    found = analysis_of(demo, "a.csv")
    assert found is not None
    assert (found.out_of_date, found.record_count) == (True, len(GOOD))
