"""Pruning a storage location's copies that its file patterns no longer select (SVC-32).

Catalogue-only: nothing in any store is touched. Each prune is one guarded
write transaction under the series lock, as the removal and delete paths are.
See docs/design/indexing.md#prune-phase-pattern-changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from heliopuddle.server.database.orm import File, FileStorageLocation, StorageLocation
from heliopuddle.server.models import transitions
from heliopuddle.server.models.series import lock_series_by_id, recompute_latest
from heliopuddle.server.schemas import FileState

PruneOutcome = Literal["pruned", "file_removed", "skipped"]

_PRUNABLE = (FileState.AVAILABLE, FileState.UNKNOWN, FileState.MISSING, FileState.DELETED)
"""States a copy may be pruned in (``pending``, ``overwriting``, ``deleting``: in transition)."""


@dataclass(frozen=True)
class PruneCandidate:
    """A copy row the prune phase examines.

    Attributes:
        copy_id: the copy.
        generation: its generation when read (the revision the prune expects).
        path: its file's project path.
    """

    copy_id: int
    generation: int
    path: str


def patterns_unapplied(session: Session, storage_location_id: int) -> bool:
    """Whether the configured patterns differ from those the catalogue was pruned to."""
    row = session.execute(
        select(StorageLocation.file_patterns_hash, StorageLocation.patterns_applied_hash).where(
            StorageLocation.id == storage_location_id
        )
    ).one_or_none()
    return row is not None and row[0] != row[1]


def set_patterns_applied(session: Session, storage_location_id: int, patterns_hash: str) -> bool:
    """Record that the catalogue is pruned to ``patterns_hash``, if it is still the configured one.

    Args:
        session: a session in a write transaction; the caller commits.
        storage_location_id: the storage location.
        patterns_hash: the hash the prune phase started with.

    Returns:
        True if it was recorded; False if the configured hash changed meanwhile.
    """
    row = session.get(
        StorageLocation, storage_location_id, with_for_update=True, populate_existing=True
    )
    if row is None or row.file_patterns_hash != patterns_hash:
        return False
    row.patterns_applied_hash = patterns_hash
    return True


def prune_candidates(
    session: Session, storage_location_id: int, *, after_id: int = 0, limit: int = 1000
) -> list[PruneCandidate]:
    """Return one keyset page (by copy id) of the storage location's copy rows, any state."""
    fsl = FileStorageLocation
    rows = session.execute(
        select(fsl.id, fsl.generation, File.path)
        .join(File, File.id == fsl.file_id)
        .where(fsl.storage_location_id == storage_location_id, fsl.id > after_id)
        .order_by(fsl.id)
        .limit(limit)
    ).all()
    return [PruneCandidate(copy_id, generation, path) for copy_id, generation, path in rows]


def prune_copy(session: Session, copy_id: int, *, generation: int) -> PruneOutcome:
    """Hard-delete one copy row, and its file row if that was the file's last copy.

    The copy is skipped (left for the next full index) if its generation
    changed, it has an operation token, it is ``pending``, ``overwriting`` or
    ``deleting``, or another copy names it as its ``move_destination_id``. A
    file left with no copy rows at all is deleted too (soft-deleted history
    rows included), after its series stops pointing at it. The series' latest
    version is recomputed, all under the series lock.

    Args:
        session: a session in a write transaction; the caller commits.
        copy_id: the copy.
        generation: the copy's generation when it was selected.

    Returns:
        ``pruned`` (the copy row went), ``file_removed`` (the file row went too)
        or ``skipped``.
    """
    try:
        copy = transitions.lock_copy(
            session, copy_id, generation=generation, states=_PRUNABLE, require_live=False
        )
    except (transitions.StaleOperation, transitions.CopyBusy):
        return "skipped"
    fsl = FileStorageLocation
    if session.scalar(select(fsl.id).where(fsl.move_destination_id == copy_id).limit(1)):
        return "skipped"  # a move's source delete may still re-check this copy
    file = session.get_one(File, copy.file_id)
    series = lock_series_by_id(session, file.series_id)
    file_id = file.id
    session.expunge(copy)
    session.execute(delete(fsl).where(fsl.id == copy_id))
    others = session.scalar(select(fsl.id).where(fsl.file_id == file_id).limit(1))
    if others is None:
        if series.latest_file_id == file_id:
            series.latest_file_id = None
        session.flush()
        session.expunge(file)
        session.execute(delete(File).where(File.id == file_id))
    recompute_latest(session, series)
    return "pruned" if others is not None else "file_removed"
