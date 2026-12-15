"""Migration 0005: ``path_prefix`` becomes ``project_subfolder`` and the pattern hashes (DB-09)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import inspect, text

from heliopuddle.server.database.engine import create_engine_for
from heliopuddle.server.database.migrate import downgrade_to, schema_diffs, upgrade_to_head


def _columns(engine) -> set[str]:  # type: ignore[no-untyped-def]
    return {c["name"] for c in inspect(engine).get_columns("storage_location")}


@pytest.mark.req("DB-09")
def test_upgrade_keeps_the_subfolder_and_downgrade_restores_path_prefix(tmp_path: Path) -> None:
    engine = create_engine_for(f"sqlite:///{tmp_path / 'hp.db'}")
    try:
        upgrade_to_head(engine)
        downgrade_to(engine, "0004")
        assert "path_prefix" in _columns(engine)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO project (name) VALUES ('demo')"))
            conn.execute(
                text(
                    "INSERT INTO storage_location (project_id, name, url, path_prefix,"
                    " accept_external_changes, active) VALUES (1, 'a', 'file:///x', 'mirror', 1, 1)"
                )
            )
        upgrade_to_head(engine)
        cols = _columns(engine)
        assert {"project_subfolder", "file_patterns_hash", "patterns_applied_hash"} <= cols
        assert "path_prefix" not in cols
        assert schema_diffs(engine) == []
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT project_subfolder, file_patterns_hash, patterns_applied_hash"
                    " FROM storage_location"
                )
            ).one()
        assert tuple(row) == ("mirror", "", "")
        downgrade_to(engine, "0004")
        cols = _columns(engine)
        assert "path_prefix" in cols and "file_patterns_hash" not in cols
        with engine.connect() as conn:
            assert conn.execute(text("SELECT path_prefix FROM storage_location")).scalar() == (
                "mirror"
            )
    finally:
        engine.dispose()
