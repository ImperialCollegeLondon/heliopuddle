"""Helpers for the index tests that use storage location file patterns (SVC-31, SVC-32)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import File, FileStorageLocation
from heliopuddle.server.database.orm import StorageLocation as StorageRow
from heliopuddle.storage.path_settings import PathSettings


def set_paths(ctx: AppContext, location: str = "primary", **paths: Any) -> None:
    """Change a storage location's ``paths`` in config and sync it, as a restart would."""
    cfg = ctx.storage_location_config("demo", location)
    assert cfg is not None
    cfg.paths = PathSettings(**paths)
    ctx.sync_config()


def file_paths(ctx: AppContext) -> set[str]:
    """Paths of every file row (soft-deleted ones included)."""
    with ctx.sessionmaker() as session:
        return set(session.scalars(select(File.path)))


def copy_paths(ctx: AppContext, location: str = "primary") -> set[str]:
    """Paths of every copy row of a storage location."""
    with ctx.sessionmaker() as session:
        return set(
            session.scalars(
                select(File.path)
                .join(FileStorageLocation, FileStorageLocation.file_id == File.id)
                .join(StorageRow, StorageRow.id == FileStorageLocation.storage_location_id)
                .where(StorageRow.name == location)
            )
        )


def hashes(ctx: AppContext, location: str = "primary") -> tuple[str, str]:
    """``(file_patterns_hash, patterns_applied_hash)`` of a storage location."""
    with ctx.sessionmaker() as session:
        row = session.scalars(select(StorageRow).where(StorageRow.name == location)).one()
        return row.file_patterns_hash, row.patterns_applied_hash
