"""File analysis on a real Postgres: what is selected, saved, filtered and counted (DB-11)."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from heliopuddle.config.models import FileAnalysisConfig
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.migrate import schema_diffs, upgrade_to_head
from heliopuddle.server.database.orm import AnalysisRowSet
from heliopuddle.server.models import analysis, list_files
from heliopuddle.server.models.search import project_summary
from heliopuddle.server.schemas import (
    AnalysisFilter,
    AnalysisGroup,
    AnalysisRow,
    FileState,
    ProjectAnalysis,
)
from heliopuddle.settings import Settings
from tests.golden_files import add_file

pytestmark = pytest.mark.req("DB-11", "ANA-07", "ANA-09")

HASH = "0" * 32  # of every file that add_file makes
CONFIG = FileAnalysisConfig.model_validate(
    {"paths_to_match": ["sci/**/*.cdf", "h_k/*.csv"], "file_patterns": [{"pattern": "sci/**"}]}
)
DAY = datetime(2026, 1, 5, 6, tzinfo=UTC)


@pytest.fixture
def ctx(postgres_url: str, tmp_path: Path) -> Iterator[AppContext]:
    config = tmp_path / "config"
    config.mkdir()
    (config / "demo.yaml").write_text(
        f"project: demo\nstorage_locations:\n  - {{name: primary, url: 'file://{tmp_path}'}}\n"
    )
    settings = Settings(config_dir=config, data_dir=tmp_path / "data", database_url=postgres_url)
    context = AppContext.from_settings(settings)
    upgrade_to_head(context.engine)
    context.sync_config()
    yield context
    context.dispose()


def _save(ctx: AppContext, file_id: int, path: str, **values: Any) -> bool:
    pattern = CONFIG.pattern_for(path)
    with ctx.write_session() as session:
        return analysis.save_result(
            session, file_id, HASH, config_hash=analysis.config_hash(CONFIG, path),
            pattern=pattern.pattern if pattern else None, error=values.pop("error", None),
            values=values,
        )  # fmt: skip


def test_file_analysis_on_postgres(ctx: AppContext) -> None:
    assert schema_diffs(ctx.engine) == []
    paths = ["sci/a/1.cdf", "sci/2.cdf", "h_k/3.csv", "hxk/4.csv", "sci/5.txt", "sci/6.cdf"]
    available = {"primary": FileState.AVAILABLE}
    with ctx.write_session() as session:
        ids = [add_file(session, "demo", p, copies=available, minute=i)
               for i, p in enumerate(paths)]  # fmt: skip
    with ctx.sessionmaker() as session:
        assert analysis.files_to_analyse(session, 1, CONFIG) == [ids[5], ids[2], ids[1], ids[0]]
        assert analysis.files_to_analyse(session, 1, CONFIG, limit=1) == [ids[5]]

    gap = {"start_time": "2026-01-05T06:00:00", "end_time": "2026-01-05T07:00:00"}
    timed = {"first_timestamp": DAY, "last_timestamp": DAY + timedelta(hours=5)}
    assert _save(ctx, ids[0], paths[0], record_count=5_000_000_000, has_gaps=True, gap_count=1,
                 gaps=[gap], total_gap_duration=timedelta(hours=1), **timed)  # fmt: skip
    assert _save(ctx, ids[1], paths[1], record_count=7, has_gaps=False, has_bad_data=True, **timed)
    assert _save(ctx, ids[2], paths[2], error="ValueError: broken")

    with ctx.sessionmaker() as session:
        assert analysis.files_to_analyse(session, 1, CONFIG) == [ids[5]]
        found = analysis.get_analysis(session, ids[0])
        assert found is not None and found.gaps == [gap]
        assert found.total_gap_duration == timedelta(hours=1) and found.first_timestamp == DAY
        totals = analysis.analysis_totals(session, 1)
        assert (totals.analysed, totals.issues, totals.gaps, totals.failed) == (3, 3, 1, 1)
        assert project_summary(session, "demo", ["primary"], analysed=True).views.data_issues == 3
        week = analysis.Wanted(DAY.date() - timedelta(days=6), DAY.date())
        last_week, overview = ProjectAnalysis(enabled=True), ProjectAnalysis(enabled=True)
        analysis.add_figures(
            session,
            1,
            last_week,
            rows=[AnalysisGroup(name="Science", paths=["sci/**"])],
            wanted=week,
        )
        assert (last_week.totals.analysed, last_week.undated.analysed) == (2, 1)
        during = {"data_from": DAY - timedelta(days=6), "data_to": DAY + timedelta(days=1)}
        assert list_files(session, "demo", path=["sci/a/*", "sci/2*"], **during)[1] == 2
        everything = analysis.Wanted(all_time=True)
        analysis.add_figures(
            session,
            1,
            overview,
            rows=[AnalysisGroup(name="Science", paths=["sci/**"])],
            wanted=everything,
        )
        groups = overview.groups
        assert overview.latest_day == DAY.date()
        assert [(g.name, g.records) for g in groups] == [("Science", 5_000_000_007)]
        assert [(d.files, d.gaps, d.bad_data) for d in groups[0].cells] == [(2, 1, 1)]
        for wanted, expected in {
            AnalysisFilter.GAPS: [ids[0]],
            AnalysisFilter.FAILED: [ids[2]],
            AnalysisFilter.CLEAN: [],
            AnalysisFilter.NOT_ANALYSED: [ids[5], ids[4], ids[3]],
        }.items():
            files, total = list_files(session, "demo", analysis=[wanted])
            assert ([f.id for f in files], total) == (expected, len(expected)), wanted

    with ctx.write_session() as session:
        shown = [AnalysisRow(name="One", paths=["sci/a/*"], latest_only=True)]
        analysis.set_display_rows(session, 1, shown, "ann")
        assert analysis.get_display_rows(session, 1).rows == shown
        rows = analysis.rows_to_ask_for(session, 1, path="h_k/*")
        assert len(rows) == 1
        analysis.mark(session, rows, analysis.ASKED_FOR)
    with ctx.sessionmaker() as session:
        assert analysis.files_to_analyse(session, 1, CONFIG) == [ids[2], ids[5]]
        assert analysis.files_to_analyse(session, 1, CONFIG, asked_for=True) == [ids[2]]
    with ctx.write_session() as session:
        rows = analysis.rows_not_selected(session, 1, None)
        assert len(rows) == 3
        analysis.drop(session, rows)
        assert analysis.rows_not_selected(session, 1, None) == []


@pytest.mark.req("API-27")
def test_two_people_can_set_the_first_rows_at_once(ctx: AppContext) -> None:
    together = Barrier(2)

    def save(name: str) -> None:
        with ctx.write_session() as session:
            assert session.get(AnalysisRowSet, 1) is None  # each looked before the other saved
            together.wait(timeout=30)
            analysis.set_display_rows(session, 1, [AnalysisRow(name=name, paths=["a"])], name)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(save, ("ann", "bob")))
    with ctx.sessionmaker() as session:
        assert analysis.get_display_rows(session, 1).updated_by in ("ann", "bob")
