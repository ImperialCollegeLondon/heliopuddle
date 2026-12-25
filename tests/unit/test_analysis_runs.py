"""File analysis over many runs: nothing is lost, repeated or in the way (ANA-06 to ANA-08)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import StatementError

from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import utcnow
from heliopuddle.server.models import analysis as analysis_db
from heliopuddle.server.services import analysis_run
from heliopuddle.server.services.analysis import analyse_files
from heliopuddle.server.services.analysis_run import AnalysisRun
from heliopuddle.server.services.analysis_submit import ask_for_files, submit_analysis_runs
from heliopuddle.server.services.index import index
from heliopuddle.storage import StorageLocation
from tests.unit._index_helpers import by_path
from tests.unit.test_analysis_flow import (  # noqa: F401 - fixtures
    GAP,
    GOOD,
    add,
    analysis_of,
    demo,
    no_triggers,
    reads,
    started,
    tick,
    write,
)

pytestmark = pytest.mark.usefixtures("inline_prefect")


@pytest.mark.req("ANA-07")
def test_files_that_changed_are_left_out_until_they_are_indexed(
    demo: AppContext,  # noqa: F811
    store: Path,
    reads: list[str],  # noqa: F811
    started: list[dict[str, Any]],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = [f"{i}.csv" for i in range(5)]
    for name in names:
        add(store, name, GOOD)
    for name in names[2:]:
        write(store, name, GAP)  # the newest three, which come first, are not indexed yet
    tick(monkeypatch, demo, 2)
    runs = [analyse_files.fn("demo")]
    assert (runs[0].skipped, runs[0].stopped) == (2, "time")
    index.fn("demo", "primary")  # in the middle of the analysis: all have a new record
    while runs[-1].remaining:
        runs.append(analyse_files.fn("demo"))
        assert len(runs) < 6
    assert (runs[-1].analysed, runs[-1].skipped) == (5, 0)
    assert sorted(reads) == names


@pytest.mark.req("ANA-07")
def test_files_that_changed_do_not_keep_runs_going(
    demo: AppContext,  # noqa: F811
    store: Path,
    reads: list[str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(5):
        add(store, f"{i}.csv", GOOD)
    for i in range(2, 5):
        write(store, f"{i}.csv", GAP)
    tick(monkeypatch, demo, 2)
    runs = [analyse_files.fn("demo") for _ in range(3)]
    assert [run.stopped for run in runs] == ["time", "time", "finished"]
    assert (runs[-1].analysed, runs[-1].skipped) == (2, 3)
    assert reads == ["1.csv", "0.csv"]


@pytest.mark.req("ANA-07")
def test_a_store_that_rounds_times_is_analysed(
    demo: AppContext,  # noqa: F811
    store: Path,
    reads: list[str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add(store, "a.csv", GOOD)
    real = StorageLocation.info

    def info(self: StorageLocation, path: str) -> Any:
        found = real(self, path)
        assert found.mtime is not None
        return replace(found, mtime=found.mtime.replace(microsecond=0))

    monkeypatch.setattr(StorageLocation, "info", info)
    assert analyse_files.fn("demo").analysed == 1


@pytest.mark.req("ANA-07")
def test_files_asked_for_during_a_run_come_next(
    demo: AppContext,  # noqa: F811
    store: Path,
    reads: list[str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add(store, "old.csv", GOOD)
    analyse_files.fn("demo")
    reads.clear()
    for i in range(4):
        add(store, f"{i}.csv", GOOD)
    monkeypatch.setattr(analysis_run, "BATCH", 1)
    monkeypatch.setattr(analysis_run, "LOOK_EVERY_S", 0)
    real = AnalysisRun.analyse

    def analyse(self: AnalysisRun, file_id: int) -> None:
        real(self, file_id)
        if reads == ["3.csv"]:
            ask_for_files(demo, 1, [by_path(demo, "old.csv").id], None)

    monkeypatch.setattr(AnalysisRun, "analyse", analyse)
    assert analyse_files.fn("demo").analysed == 5
    assert reads == ["3.csv", "old.csv", "2.csv", "1.csv", "0.csv"]


@pytest.mark.req("ANA-06")
def test_a_result_that_cannot_be_saved_does_not_stop_the_others(
    demo: AppContext,  # noqa: F811
    store: Path,
    reads: list[str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(3):
        add(store, f"{i}.csv", GOOD)
    bad = by_path(demo, "2.csv").id
    real = analysis_db.save_result

    def save(session: Any, file_id: int, *args: Any, **kwargs: Any) -> bool:
        if file_id == bad and kwargs["values"]:
            raise StatementError("not accepted", None, None, ValueError("no"))
        return real(session, file_id, *args, **kwargs)

    monkeypatch.setattr(analysis_db, "save_result", save)
    summary = analyse_files.fn("demo")
    assert (summary.analysed, summary.failed, summary.stopped) == (2, 1, "finished")
    found = analysis_of(demo, "2.csv")
    assert found is not None and "could not be saved" in (found.error or "")
    assert analyse_files.fn("demo").failed == 0  # not tried again until it changes


@pytest.mark.req("ANA-06")
def test_a_copy_that_takes_too_long_is_given_up(
    demo: AppContext,  # noqa: F811
    store: Path,
    reads: list[str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add(store, "a.csv", GOOD)
    monkeypatch.setattr(analysis_run.backends, "local_path", lambda fs, path: None)
    demo.settings.analysis_timeout = timedelta(0)
    assert analyse_files.fn("demo").failed == 1
    found = analysis_of(demo, "a.csv")
    assert found is not None and "could not be read (CopyTimeout)" in (found.error or "")
    demo.settings.analysis_timeout = timedelta(minutes=1)
    assert analyse_files.fn("demo").analysed == 1  # the next analysis tries again


@pytest.mark.req("ANA-08")
def test_other_projects_get_their_turn(
    demo: AppContext,  # noqa: F811
    store: Path,
    reads: list[str],  # noqa: F811
    started: list[dict[str, Any]],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(3):
        add(store, f"{i}.csv", GOOD)
    demo.projects["other"] = demo.projects["demo"].model_copy()
    tick(monkeypatch, demo, 1)
    analyse_files.fn("demo")
    # A run that waits for its turn looks every 30 seconds: it must find the place free.
    assert started[0]["at"] - utcnow() > timedelta(seconds=45)


@pytest.mark.req("ANA-08")
def test_a_restart_shows_that_the_analysis_goes_on(demo: AppContext) -> None:  # noqa: F811
    now = utcnow()
    with demo.write_session() as session:
        analysis_db.save_pass(session, 1, analysis_db.AnalysisPass(started_at=now), "x")
    submit_analysis_runs(demo)
    with demo.sessionmaker() as session:
        assert analysis_db.analysis_state(analysis_db.get_progress(session, 1), now) == "waiting"


@pytest.mark.req("ANA-08")
def test_a_failed_analysis_is_not_continued(demo: AppContext) -> None:  # noqa: F811
    """A new one starts, so that files that could not be read are tried again."""
    with demo.write_session() as session:
        analysis_db.save_pass(
            session, 1, analysis_db.AnalysisPass(started_at=utcnow()), "x", "failed", "no route"
        )
        assert analysis_db.unfinished_pass(session, 1) is None
