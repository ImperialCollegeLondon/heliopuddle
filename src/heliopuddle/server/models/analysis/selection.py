"""Which files are to be analysed: the new and changed ones (ANA-07).

There is no queue. A file is to be analysed while its ``file_analysis`` row is
missing, was made from other content (``file_hash``) or with other settings
(``config_hash``). So nothing is lost when a run stops, and nothing is done
twice.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any, cast

from sqlalchemy import and_, case, delete, exists, not_, or_, select, update
from sqlalchemy.orm import Session

from heliopuddle.config.models import FileAnalysisConfig
from heliopuddle.globs import LIKE_ESCAPE, glob_match, like_escape, literal_prefix
from heliopuddle.server.database.orm import (
    File,
    FileAnalysis,
    FileStorageLocation,
    StorageLocation,
)
from heliopuddle.server.schemas import FileState

ASKED_FOR = "asked for"
"""``config_hash`` of a file that a person wants analysed again: before all others."""
OLD_SETTINGS = "old settings"
"""``config_hash`` of a file whose settings changed since."""
ANALYSER_VERSION = 1
"""Raise it when the analyser finds something else in the same file: all are analysed again."""
_BATCH = 500


def config_hash(config: FileAnalysisConfig, path: str) -> str:
    """Identify every setting that decides the analysis of the file at ``path``.

    It covers the first pattern that matches and the globs before it. So a
    changed pattern re-analyses its own files, and those of later patterns
    only if its glob changed.
    """
    pattern = config.pattern_for(path)
    index = config.file_patterns.index(pattern) if pattern else len(config.file_patterns)
    return _hash_at(config, index)


def _hash_at(config: FileAnalysisConfig, index: int) -> str:
    patterns = config.file_patterns
    settings: dict[str, Any] = {
        "version": ANALYSER_VERSION,
        "globs": [p.pattern for p in patterns[: index + 1]],
        "pattern": patterns[index].model_dump() if index < len(patterns) else None,
        "threshold": config.default_gap_threshold_seconds,
        "sentinel": config.nan_sentinel,
    }
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()


def files_to_analyse(
    session: Session,
    project_id: int,
    config: FileAnalysisConfig,
    *,
    file_ids: Collection[int] | None = None,
    storage_locations: Collection[str] | None = None,
    failed_before: datetime | None = None,
    skip: Collection[int] = (),
    limit: int | None = None,
) -> list[int]:
    """The ids of the files to analyse.

    Those a person asked for come first, then the newest, and last the ones
    that could not be read before.

    Args:
        session: an open session.
        project_id: the project.
        config: its ``file_analysis:`` settings.
        file_ids: only look at these files.
        storage_locations: only files with a copy in one of these.
        failed_before: leave out files that could not be read since then.
        skip: files to leave out.
        limit: return at most this many.
    """
    current = [_hash_at(config, i) for i in range(len(config.file_patterns) + 1)]
    stale = or_(
        FileAnalysis.id.is_(None),
        FileAnalysis.file_hash != File.hash,
        FileAnalysis.config_hash.is_(None),
        FileAnalysis.config_hash.not_in(current),
    )
    copies = select(FileStorageLocation.id).where(
        FileStorageLocation.file_id == File.id, FileStorageLocation.state == FileState.AVAILABLE
    )
    if storage_locations is not None:
        copies = copies.join(StorageLocation).where(StorageLocation.name.in_(storage_locations))
    # Without a config_hash the file could not be read.
    unreadable = and_(FileAnalysis.id.is_not(None), FileAnalysis.config_hash.is_(None))
    order = case((unreadable, 2), (FileAnalysis.config_hash == ASKED_FOR, 0), else_=1)
    query = (
        select(File.id, File.path)
        .outerjoin(FileAnalysis, FileAnalysis.file_id == File.id)
        .where(File.project_id == project_id, File.deleted_at.is_(None), File.hash != "")
        .where(stale, exists(copies), _path_condition(config.paths_to_match))
        .order_by(order, File.id.desc())
    )
    if file_ids is not None:
        query = query.where(File.id.in_(list(file_ids)))
    if failed_before is not None:
        query = query.where(
            or_(
                FileAnalysis.id.is_(None),
                not_(unreadable),
                FileAnalysis.file_hash != File.hash,
                FileAnalysis.indexed_date < failed_before,
            )
        )
    found: list[int] = []
    for file_id, path in session.execute(query.execution_options(yield_per=1000)):
        if len(found) == limit:
            break
        if file_id not in skip and config.selects(path):
            found.append(file_id)
    return found


def _path_condition(globs: Sequence[str]) -> Any:
    """Narrow the paths in SQL by the start of each glob; the globs decide in Python."""
    starts = {like_escape(literal_prefix(glob)) + "%" for glob in globs}
    return or_(*(File.path.like(start, escape=LIKE_ESCAPE) for start in sorted(starts)))


def unknown_files(session: Session, project_id: int, file_ids: Collection[int]) -> list[int]:
    """Those of ``file_ids`` that are no live file of the project."""
    live = select(File.id).where(File.project_id == project_id, File.deleted_at.is_(None))
    found = session.scalars(live.where(File.id.in_(list(file_ids))))
    return sorted(set(file_ids) - set(found))


def forget(
    session: Session,
    project_id: int,
    *,
    file_ids: Collection[int] | None = None,
    path: str | None = None,
) -> int:
    """Have files analysed again that did not change, before all others.

    What was found stays until then.

    Args:
        session: a session in a write transaction; the caller commits.
        project_id: the project.
        file_ids: these files.
        path: and those matching this glob.

    Returns:
        How many files are to be analysed again.
    """
    rows = session.execute(
        select(FileAnalysis.id, File.id, File.path)
        .join(File, File.id == FileAnalysis.file_id)
        .where(File.project_id == project_id, File.deleted_at.is_(None))
    )
    wanted = set(file_ids or ())
    ids = [
        row_id
        for row_id, file_id, file_path in rows
        if file_id in wanted or (path is not None and glob_match(file_path, path))
    ]
    for start in range(0, len(ids), _BATCH):
        batch = FileAnalysis.id.in_(ids[start : start + _BATCH])
        session.execute(update(FileAnalysis).where(batch).values(config_hash=ASKED_FOR))
    return len(ids)


def mark_old_settings(session: Session, project_id: int, config: FileAnalysisConfig) -> int:
    """Mark the analyses made with other settings than now, so that they show as out of date."""
    current = [_hash_at(config, i) for i in range(len(config.file_patterns) + 1)]
    files = select(File.id).where(File.project_id == project_id)
    marked = session.execute(
        update(FileAnalysis)
        .where(FileAnalysis.file_id.in_(files))
        .where(FileAnalysis.config_hash.not_in([*current, ASKED_FOR, OLD_SETTINGS]))
        .values(config_hash=OLD_SETTINGS)
        .execution_options(synchronize_session=False)
    )
    return cast(Any, marked).rowcount


def drop_unselected(session: Session, project_id: int, config: FileAnalysisConfig | None) -> int:
    """Delete the analyses of live files that the config no longer selects (None: all)."""
    rows = session.execute(
        select(FileAnalysis.id, File.path)
        .join(File, File.id == FileAnalysis.file_id)
        .where(File.project_id == project_id, File.deleted_at.is_(None))
    )
    ids = [row_id for row_id, path in rows if config is None or not config.selects(path)]
    for start in range(0, len(ids), _BATCH):
        session.execute(
            delete(FileAnalysis).where(FileAnalysis.id.in_(ids[start : start + _BATCH]))
        )
    return len(ids)
