"""From saved progress to what people see (SVC-34)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from heliopuddle.config.models import IndexConfig
from heliopuddle.server.database.engine import create_engine_for
from heliopuddle.server.database.migrate import downgrade_to, schema_diffs, upgrade_to_head
from heliopuddle.server.database.orm import IndexProgress
from heliopuddle.server.services.index_status import index_status, next_time
from heliopuddle.settings import Settings

pytestmark = pytest.mark.req("SVC-34")

NOW = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
SETTINGS = Settings(prefect_ui_url="http://prefect")


def _row(**values: Any) -> IndexProgress:
    base: dict[str, Any] = {
        "pass_scope": "all",
        "pass_started_at": NOW,
        "phase": "files",
        "cursor": "a",
        "runs": 1,
        "counts": {"listed": 30},
        "status": "running",
        "updated_at": NOW,
        "expected_files": 100,
    }
    return IndexProgress(storage_location_id=1, **(base | values))


def _state(row: IndexProgress | None, **kwargs: Any) -> Any:
    return index_status(row, IndexConfig(), SETTINGS, now=NOW, **kwargs)


@pytest.mark.parametrize(
    ("values", "state"),
    [
        ({}, "running"),
        ({"status": "waiting"}, "waiting"),
        ({"updated_at": NOW - timedelta(minutes=6)}, "stalled"),
        ({"status": "waiting", "updated_at": NOW - timedelta(minutes=6)}, "stalled"),
        ({"status": "failed", "updated_at": NOW - timedelta(days=6)}, "failed"),
        ({"status": "finished", "pass_started_at": None}, "finished"),
        # Rows written before 0006 have no status.
        ({"status": None, "pass_started_at": None, "last_full_at": NOW}, "finished"),
        ({"status": None, "pass_started_at": None}, "never"),
    ],
)
def test_state(values: dict[str, Any], state: str) -> None:
    assert _state(_row(**values)).state == state
    assert _state(None).state == "never"


@pytest.mark.parametrize(
    ("values", "percent"),
    [
        ({}, 30),
        ({"counts": {"listed": 250}}, 99),  # it grew since the last index
        ({"phase": "prune"}, 0),
        ({"phase": "removals"}, 99),
        ({"expected_files": None}, None),
        ({"expected_files": None, "phase": "removals"}, None),
        ({"pass_scope": "recent", "phase": "removals"}, None),
        ({"pass_scope": "recent"}, None),
    ],
)
def test_percent(values: dict[str, Any], percent: int | None) -> None:
    assert _state(_row(**values)).percent == percent


def test_position_is_a_path_only_while_files_are_checked() -> None:
    assert _state(_row()).position == "a"
    assert _state(_row(phase="removals", cursor="1234")).position is None


def test_errors_are_withheld_from_those_who_may_not_see_the_backend() -> None:
    result = {
        "started_at": NOW.isoformat(),
        "finished_at": NOW.isoformat(),
        "counts": {"failed": 1},
        "problems": [{"path": "p", "error": "//server/share"}],
    }
    row = _row(
        status="failed",
        error="//server/share is down",
        problems=[{"path": "q", "error": "//server/share"}],
        last_result=result,
    )
    assert "//server" in _state(row).model_dump_json()
    hidden = _state(row, show_errors=False)
    assert "//server" not in hidden.model_dump_json()
    assert (hidden.problems[0].path, hidden.last.problems[0].path) == ("q", "p")


def test_schedule_and_next_time() -> None:
    config = IndexConfig.model_validate(
        {"schedule": "0 3 * * *", "recent": {"folders": ["x"], "schedule": "0 * * * *"}}
    )
    status = index_status(None, config, SETTINGS, now=NOW)
    assert status.next_at == datetime(2026, 5, 2, 3, 0, tzinfo=UTC)
    assert (status.recent_schedule, status.recent_folders) == ("0 * * * *", ["x"])
    assert next_time(None, NOW) is None
    assert next_time("not a cron", NOW) is None
    # Rather nothing than a wrong time, where Prefect reads a cron differently.
    assert next_time("30 0 3 * * *", NOW) is None
    assert next_time("0 3 */2 * 1", NOW) is None


@pytest.mark.req("DB-10")
def test_migration_keeps_an_unfinished_listing(tmp_path: Path) -> None:
    engine = create_engine_for(f"sqlite:///{tmp_path / 'hp.db'}")
    try:
        upgrade_to_head(engine)
        downgrade_to(engine, "0005")
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO project (name) VALUES ('demo')"))
            for i, cursor in enumerate(("a/b.dat", "//removals/7", None), start=1):
                conn.execute(
                    text(
                        "INSERT INTO storage_location (project_id, name, url, project_subfolder,"
                        " file_patterns_hash, patterns_applied_hash, accept_external_changes,"
                        " active) VALUES (1, :n, 'file:///x', '', '', '', 1, 1)"
                    ),
                    {"n": f"s{i}"},
                )
                conn.execute(
                    text(
                        "INSERT INTO index_progress (storage_location_id, last_full_at,"
                        " full_started_at, full_cursor_path, incremental_cursor_id)"
                        " VALUES (:i, '2026-01-01', '2026-01-02', :c, 5)"
                    ),
                    {"i": i, "c": cursor},
                )
        upgrade_to_head(engine)
        assert schema_diffs(engine) == []
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT cursor, pass_scope, phase, status, pass_started_at IS NULL, runs,"
                    " last_full_at IS NULL FROM index_progress ORDER BY storage_location_id"
                )
            ).all()
        assert [tuple(r) for r in rows] == [
            ("a/b.dat", "all", "files", "waiting", 0, 0, 0),
            (None, None, None, None, 1, 0, 0),
            (None, None, None, None, 1, 0, 0),
        ]
        downgrade_to(engine, "0005")
        with engine.connect() as conn:
            kept = conn.execute(
                text("SELECT last_full_at, full_started_at, full_cursor_path FROM index_progress")
            ).all()
        assert [tuple(r)[1:] for r in kept] == [(None, None)] * 3 and all(r[0] for r in kept)
    finally:
        engine.dispose()
