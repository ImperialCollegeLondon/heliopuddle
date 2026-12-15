"""Pruning copies that changed file patterns no longer select, on a real Postgres (SVC-32)."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from heliopuddle.config import ProjectConfig
from heliopuddle.server import models
from heliopuddle.server.database.engine import create_engine_for, make_sessionmaker
from heliopuddle.server.database.migrate import upgrade_to_head
from heliopuddle.server.database.orm import File, FileStorageLocation, IndexProgress, Series
from heliopuddle.server.database.orm import StorageLocation as StorageRow
from heliopuddle.server.models import index as index_db
from heliopuddle.server.schemas import FileState


def _config(**paths: object) -> ProjectConfig:
    return ProjectConfig.model_validate(
        {
            "project": "p",
            "storage_locations": [{"name": "primary", "url": "file:///s", "paths": paths}],
        }
    )


@pytest.mark.req("SVC-32")
def test_prune_hard_deletes_copies_and_files_and_flips_latest_on_postgres(
    postgres_url: str,
) -> None:
    upgrade_to_head(postgres_url)
    engine = create_engine_for(postgres_url)
    sessions = make_sessionmaker(engine)
    try:
        with sessions.begin() as s:
            models.sync_config(s, {"p": _config()})
        with sessions.begin() as s:
            for name in ("a_v1.dat", "a_v2.dat", "solo_v1.dat"):
                models.register_file(
                    s,
                    project="p",
                    storage_location="primary",
                    path=f"d/{name}",
                    hash="0" * 32,
                    size=1,
                )
            s.add(IndexProgress(storage_location_id=1))
        with sessions.begin() as s:
            for copy in s.scalars(select(FileStorageLocation)):
                copy.state = FileState.AVAILABLE
            models.recompute_latest(s, models.lock_series_by_id(s, 1))
            models.recompute_latest(s, models.lock_series_by_id(s, 2))
        with sessions() as s:
            latest = {f.path: f.is_latest for f in s.scalars(select(File))}
            assert latest["d/a_v2.dat"] and not latest["d/a_v1.dat"]

        # Changing the patterns in config drops index progress and records the new hash.
        with sessions.begin() as s:
            models.sync_config(s, {"p": _config(exclude=["**/a_v2.dat", "**/solo*"])})
        with sessions() as s:
            row = s.scalars(select(StorageRow)).one()
            assert row.file_patterns_hash and row.patterns_applied_hash == ""
            assert s.get(IndexProgress, row.id) is None
            assert index_db.patterns_unapplied(s, row.id)
            page = index_db.prune_candidates(s, row.id)
        assert len(page) == 3

        outcomes = {}
        for candidate in page:
            if "a_v2" in candidate.path or "solo" in candidate.path:
                with sessions.begin() as s:
                    outcomes[candidate.path] = index_db.prune_copy(
                        s, candidate.copy_id, generation=candidate.generation
                    )
        assert outcomes == {"d/a_v2.dat": "file_removed", "d/solo_v1.dat": "file_removed"}

        with sessions() as s:
            assert set(s.scalars(select(File.path))) == {"d/a_v1.dat"}
            assert s.scalars(select(FileStorageLocation)).all().__len__() == 1
            kept = s.scalars(select(File)).one()
            assert kept.is_latest
            series = {x.id: x.latest_file_id for x in s.scalars(select(Series))}
            assert series[kept.series_id] == kept.id
            assert list(series.values()).count(None) == 1  # the emptied series
        with sessions.begin() as s:
            row = s.scalars(select(StorageRow)).one()
            assert index_db.set_patterns_applied(s, row.id, row.file_patterns_hash)
        with sessions() as s:
            assert not index_db.patterns_unapplied(s, s.scalars(select(StorageRow)).one().id)
    finally:
        engine.dispose()
