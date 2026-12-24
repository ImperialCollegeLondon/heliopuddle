"""Which files are to be analysed: the new and changed ones (ANA-07).

There is no queue. A file is to be analysed while its ``file_analysis`` row is
missing, was made from other content (``file_hash``) or with other settings
(``config_hash``). So nothing is lost when a run stops, and nothing is done
twice.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterator, Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, delete, exists, not_, or_, select, update
from sqlalchemy.orm import Session, selectinload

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


def _current(config: FileAnalysisConfig) -> list[str]:
    """Every ``config_hash`` that a file can have with the settings of now."""
    return [_hash_at(config, i) for i in range(len(config.file_patterns) + 1)]


def files_to_analyse(
    session: Session,
    project_id: int,
    config: FileAnalysisConfig,
    *,
    file_ids: Collection[int] | None = None,
    storage_locations: Collection[str] | None = None,
    failed_before: datetime | None = None,
    skip: Collection[int] = (),
    asked_for: bool = False,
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
        asked_for: only those that a person asked for.
        limit: return at most this many.
    """
    current = _current(config)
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
    if asked_for:
        asked = select(FileAnalysis.file_id).where(FileAnalysis.config_hash == ASKED_FOR)
        query = query.where(File.id.in_(asked))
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


def as_indexed(file: File) -> str:
    """What the index knows of a file's content: this changes whenever the index sees a change."""
    copies = sorted(
        (copy.storage_location_id, str(copy.state), copy.size or 0, str(copy.mtime))
        for copy in file.copies
    )
    return hashlib.sha256(repr((file.hash, copies)).encode()).hexdigest()[:12]


def still_as_indexed(session: Session, seen: Mapping[int, str]) -> dict[int, str]:
    """Those of ``seen`` (file id to :func:`as_indexed`) that were not indexed anew since."""
    ids, same = sorted(seen), {}
    for start in range(0, len(ids), 500):
        query = select(File).where(File.id.in_(ids[start : start + 500]))
        for file in session.scalars(query.options(selectinload(File.copies))):
            if as_indexed(file) == seen[file.id]:
                same[file.id] = seen[file.id]
    return same


def _path_condition(globs: Sequence[str]) -> Any:
    """Narrow the paths in SQL by the start of each glob; the globs decide in Python."""
    starts = {like_escape(literal_prefix(glob)) + "%" for glob in globs}
    return or_(*(File.path.like(start, escape=LIKE_ESCAPE) for start in sorted(starts)))


def unknown_files(session: Session, project_id: int, file_ids: Collection[int]) -> list[int]:
    """Those of ``file_ids`` that are no live file of the project."""
    live = select(File.id).where(File.project_id == project_id, File.deleted_at.is_(None))
    found = session.scalars(live.where(File.id.in_(list(file_ids))))
    return sorted(set(file_ids) - set(found))


def rows_to_ask_for(
    session: Session, project_id: int, *, file_ids: Collection[int] = (), path: str | None = None
) -> list[int]:
    """The analyses of these live files, and of those matching the glob, by row id."""
    wanted = set(file_ids)
    return [
        row_id
        for row_id, file_id, file_path in _rows(session, project_id)
        if file_id in wanted or (path is not None and glob_match(file_path, path))
    ]


def rows_with_old_settings(
    session: Session, project_id: int, config: FileAnalysisConfig
) -> list[int]:
    """The analyses made with other settings than now, except those marked already."""
    marked = [*_current(config), ASKED_FOR, OLD_SETTINGS]
    query = select(FileAnalysis.id).join(File, File.id == FileAnalysis.file_id)
    query = query.where(File.project_id == project_id, FileAnalysis.config_hash.not_in(marked))
    return list(session.scalars(query))


def rows_not_selected(
    session: Session, project_id: int, config: FileAnalysisConfig | None
) -> list[int]:
    """The analyses of live files that the config no longer selects (None: all)."""
    rows = _rows(session, project_id)
    return [row_id for row_id, _, path in rows if config is None or not config.selects(path)]


def _rows(session: Session, project_id: int) -> Iterator[tuple[int, int, str]]:
    query = (
        select(FileAnalysis.id, File.id, File.path)
        .join(File, File.id == FileAnalysis.file_id)
        .where(File.project_id == project_id, File.deleted_at.is_(None))
    )
    for row in session.execute(query.execution_options(yield_per=1000)):
        yield row[0], row[1], row[2]


def mark(session: Session, rows: Collection[int], why: str) -> None:
    """Have these files analysed again: ``why`` is ``ASKED_FOR`` (first) or ``OLD_SETTINGS``.

    What was found stays until then.
    """
    query = update(FileAnalysis).where(FileAnalysis.id.in_(rows)).values(config_hash=why)
    session.execute(query.execution_options(synchronize_session=False))


def drop(session: Session, rows: Collection[int]) -> None:
    """Delete these analyses."""
    query = delete(FileAnalysis).where(FileAnalysis.id.in_(rows))
    session.execute(query.execution_options(synchronize_session=False))
