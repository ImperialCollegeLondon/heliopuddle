"""The tables of file analysis (DB-11)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import inspect, text

from heliopuddle.server.database.engine import create_engine_for
from heliopuddle.server.database.migrate import downgrade_to, schema_diffs, upgrade_to_head

TABLES = {"file_analysis", "file_analysis_progress", "analysis_rows"}


@pytest.mark.req("DB-11")
def test_migration_up_and_down(tmp_path: Path) -> None:
    engine = create_engine_for(f"sqlite:///{tmp_path / 'hp.db'}")
    try:
        upgrade_to_head(engine)
        downgrade_to(engine, "0006")
        assert not TABLES & set(inspect(engine).get_table_names())
        upgrade_to_head(engine)
        assert schema_diffs(engine) == [] and set(inspect(engine).get_table_names()) >= TABLES
        with engine.begin() as conn:
            for sql in (
                "INSERT INTO project (name) VALUES ('demo')",
                "INSERT INTO series (project_id, series_key) VALUES (1, 'a')",
                "INSERT INTO file (project_id, path, name, series_id, size, hash, hash_algo,"
                " is_latest, ignored_from_all_rules, created_at, updated_at)"
                " VALUES (1, 'a', 'a', 1, 1, 'h', 'md5', 1, 0, '2026-01-01', '2026-01-01')",
                "INSERT INTO file_analysis (file_id, file_hash) VALUES (1, 'h')",
            ):
                conn.execute(text(sql))
            row = conn.execute(text("SELECT gap_count, indexed_date FROM file_analysis")).one()
            assert row[0] == 0 and row[1]
            conn.execute(text("DELETE FROM file"))
            assert conn.execute(text("SELECT count(*) FROM file_analysis")).scalar() == 0
    finally:
        engine.dispose()
