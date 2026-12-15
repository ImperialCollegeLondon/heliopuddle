"""Projects and storage locations in the DB, synced from config (DB-03)."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from heliopuddle.config import ProjectConfig
from heliopuddle.config.models import StorageLocationConfig
from heliopuddle.server.database.orm import IndexProgress, Project, RuleState, StorageLocation
from heliopuddle.storage.paths import storage_identity

logger = logging.getLogger(__name__)


def sync_config(session: Session, projects: Mapping[str, ProjectConfig]) -> None:
    """Upsert projects and storage locations from config, by name.

    Storage locations no longer in a project's config are set ``active=False``
    (rows are never deleted) and are reactivated when they return. ``url`` and
    ``accept_external_changes`` follow the config. Projects missing from config
    are left as they are.

    A changed ``url`` or ``project_subfolder`` (or both) logs a warning and resets
    the storage location's copies for a re-check
    (:func:`heliopuddle.server.models.index.reset_observations`, SVC-12); a
    changed ``url`` also clears its ``resolved_root``, and a changed
    ``project_subfolder`` also drops the watermark of every rule into it, so its
    next run is full (STO-23).

    A changed hash of the ``paths`` ``include``/``exclude`` patterns is stored in
    ``file_patterns_hash``; for an existing storage location it also drops its
    index progress (not its copy observations, so adoption runs an
    ``index_full``, which prunes first) and the watermark of every rule into
    it (SVC-32).

    Args:
        session: an open session; the caller commits.
        projects: loaded project configs keyed by name.
    """
    for name, cfg in projects.items():
        project = get_project(session, name)
        if project is None:
            project = Project(name=name)
            session.add(project)
            session.flush()
        existing = {loc.name: loc for loc in list_storage_locations(session, name)}
        configured = set()
        for loc_cfg in cfg.storage_locations:
            configured.add(loc_cfg.name)
            row = existing.get(loc_cfg.name)
            if row is None:
                # A new storage location has no copies to prune: its patterns start applied.
                row = StorageLocation(
                    project_id=project.id,
                    name=loc_cfg.name,
                    patterns_applied_hash=loc_cfg.paths.patterns_hash,
                )
                session.add(row)
            else:
                _note_moved(session, row, cfg, project.id, loc_cfg)
                _note_patterns_changed(session, row, cfg, project.id, loc_cfg)
            row.file_patterns_hash = loc_cfg.paths.patterns_hash
            row.url = loc_cfg.display_url
            row.project_subfolder = loc_cfg.project_subfolder
            row.accept_external_changes = loc_cfg.accept_external_changes
            row.active = True
        for loc_name, row in existing.items():
            if loc_name not in configured:
                row.active = False
    session.flush()


def row_identity(row: StorageLocation) -> str:
    """A stored storage location's identity, comparable with ``StorageLocationConfig.identity``.

    URL, ``project_subfolder`` and pattern hash: with no patterns it is what it was before
    patterns existed (STO-23, STO-26).
    """
    return storage_identity(row.url, row.project_subfolder, row.file_patterns_hash)


def _note_patterns_changed(
    session: Session,
    row: StorageLocation,
    cfg: ProjectConfig,
    project_id: int,
    loc_cfg: StorageLocationConfig,
) -> None:
    """Drop index progress and rule watermarks when the file patterns changed (SVC-32).

    Copy observations are kept: the adoption run that follows (a storage
    location never fully indexed) prunes first, then lists and adopts.
    """
    if row.file_patterns_hash == loc_cfg.paths.patterns_hash:
        return
    # Same lock as the index checkpoint writers: no run can save progress past this.
    session.refresh(row, with_for_update={"key_share": True})
    session.execute(delete(IndexProgress).where(IndexProgress.storage_location_id == row.id))
    _restart_rules_into(session, project_id, cfg, loc_cfg.name)
    logger.info(
        "The file patterns of storage location %r of project %r changed: index progress is "
        "dropped and the next full index (an adoption run, submitted on start) prunes copies "
        "that are no longer selected and adopts newly included files. Nothing in the store "
        "is touched.",
        row.name,
        cfg.project,
    )


def _restart_rules_into(
    session: Session, project_id: int, cfg: ProjectConfig, destination: str
) -> None:
    """Forget the incremental watermark of every rule copying or moving into ``destination``.

    Its ``project_subfolder`` or file patterns changed (STO-23, SVC-32), so files that
    were never candidates may now be: the next run is a full one rather than one that only looks
    at files changed since the old watermark.
    """
    names = [r.name for r in cfg.rules if r.destination == destination]
    if names:
        session.execute(
            update(RuleState)
            .where(RuleState.project_id == project_id, RuleState.rule_name.in_(names))
            .values(watermark_at=None, watermark_id=None)
        )


def _note_moved(
    session: Session,
    row: StorageLocation,
    cfg: ProjectConfig,
    project_id: int,
    loc_cfg: StorageLocationConfig,
) -> None:
    """Reset a storage location whose URL or ``project_subfolder`` changed in config.

    A new URL is "the disk moved, with its data" (SVC-12); a new prefix moves
    every copy's place in the store and also restarts the rules into it
    (STO-23). Both are checked, so changing both at once does both.
    """
    url_changed = row.url.rstrip("/") != loc_cfg.display_url.rstrip("/")
    prefix_changed = row.project_subfolder != loc_cfg.project_subfolder
    if not (url_changed or prefix_changed):
        return
    what = " and ".join(
        part
        for part, changed in (("URL", url_changed), ("project_subfolder", prefix_changed))
        if changed
    )
    old = storage_identity(row.url, row.project_subfolder)
    new = storage_identity(loc_cfg.display_url, loc_cfg.project_subfolder)
    storage_location_moved(session, row, cfg.project, old, new, what=what)
    if url_changed:
        # The root recorded for the old URL is forgotten, so the first open
        # under the new one records its root instead of resetting again.
        row.resolved_root = None
    if prefix_changed:
        _restart_rules_into(session, project_id, cfg, loc_cfg.name)


def storage_location_moved(
    session: Session,
    row: StorageLocation,
    project: str,
    old: str,
    new: str,
    *,
    what: str = "root",
) -> None:
    """Reset a storage location whose root moved from ``old`` to ``new`` (SVC-12, STO-19).

    Used for a changed configured ``url`` or ``project_subfolder`` (STO-23: every
    copy's place in the store moves) and for a block-configured storage
    location whose resolved root changed. Copies become pending re-check
    (hash and size kept, observations cleared, generation bumped) and index
    progress is dropped. ``old`` and ``new`` carry no credentials.

    Args:
        session: a session in a write transaction; the caller commits.
        row: the storage location row.
        project: project name, for the log.
        old: the previous root (with any ``project_subfolder``), for the log.
        new: the new root (with any ``project_subfolder``), for the log.
        what: what changed, for the log (``URL``, ``project_subfolder``, both, or ``root``).
    """
    from heliopuddle.server.models.index import reset_observations

    # Match the index checkpoint lock, without blocking new FK references on
    # Postgres (FOR NO KEY UPDATE): a reset cannot miss a concurrent first insert.
    session.refresh(row, with_for_update={"key_share": True})
    count = reset_observations(session, row.id)
    logger.warning(
        "The %s of storage location %r of project %r changed from %s to %s. hp assumes the "
        "data moved with it: %d copies are now pending re-check (hash and size kept, "
        "observations cleared) and index progress is reset, so the next full index (an "
        "adoption run, submitted on start for a changed url and at once for a moved block "
        "root) re-checks every copy against the new root: same content becomes available, "
        "different content unknown, absent copies deleted or missing.",
        what,
        row.name,
        project,
        old,
        new,
        count,
    )


def get_project(session: Session, name: str) -> Project | None:
    """Return the project named ``name``, or None."""
    return session.scalar(select(Project).where(Project.name == name))


def list_storage_locations(session: Session, project: str) -> Sequence[StorageLocation]:
    """Return a project's storage locations (active and inactive), in creation order."""
    return session.scalars(
        select(StorageLocation)
        .join(Project)
        .where(Project.name == project)
        .order_by(StorageLocation.id)
    ).all()


def get_storage_location(session: Session, project: str, name: str) -> StorageLocation | None:
    """Return a project's storage location by name, or None."""
    return session.scalar(
        select(StorageLocation)
        .join(Project)
        .where(Project.name == project, StorageLocation.name == name)
    )


def get_index_progress(
    session: Session, storage_location_ids: Sequence[int]
) -> dict[int, IndexProgress]:
    """Return the index watermarks of some storage locations, keyed by storage location id.

    Storage locations never indexed have no entry.
    """
    if not storage_location_ids:
        return {}
    rows = session.scalars(
        select(IndexProgress).where(IndexProgress.storage_location_id.in_(storage_location_ids))
    )
    return {row.storage_location_id: row for row in rows}
