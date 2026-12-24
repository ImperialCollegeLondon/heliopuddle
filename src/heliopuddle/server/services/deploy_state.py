"""Database reads that deployments are built from (SVC-09, SVC-13).

Read-only: storage-location ids, effective rule switches and the storage
locations to index on start.
"""

from __future__ import annotations

from typing import NamedTuple

from heliopuddle.server.context import AppContext
from heliopuddle.server.schemas.indexing import IndexScope


def storage_location_ids(ctx: AppContext) -> dict[tuple[str, str], tuple[int, int]]:
    """Return the DB ids of every storage location, by ``(project, storage location)``.

    Read-only; config sync has created the rows.

    Args:
        ctx: the app context.
    """
    from sqlalchemy import select

    from heliopuddle.server.database.orm import Project, StorageLocation

    stmt = select(Project.name, StorageLocation.name, Project.id, StorageLocation.id).join(
        Project, StorageLocation.project_id == Project.id
    )
    with ctx.sessionmaker() as session:
        return {(p, sl): (pid, slid) for p, sl, pid, slid in session.execute(stmt).all()}


def rule_enablement(ctx: AppContext) -> dict[tuple[int, str], bool]:
    """Read effective YAML/DB rule enablement without resetting persistent switches."""
    from sqlalchemy import select

    from heliopuddle.server.database.orm import Project, RuleState

    with ctx.sessionmaker() as session:
        ids = dict(session.execute(select(Project.name, Project.id)).all())
        switches = {
            (state.project_id, state.rule_name): state.enabled
            for state in session.scalars(select(RuleState))
        }
    return {
        (ids[project], rule.name): rule.enabled and switches.get((ids[project], rule.name), True)
        for project, cfg in ctx.projects.items()
        for rule in cfg.rules
    }


class IndexTarget(NamedTuple):
    """A storage location to index as soon as the server has started."""

    project: str
    storage_location: str
    storage_location_id: int
    scope: IndexScope
    continues: str | None = None
    """The unfinished index to continue (``IndexPass.key``)."""


def storage_locations_to_index(ctx: AppContext) -> list[IndexTarget]:
    """Return the active storage locations never fully indexed, or with an unfinished index.

    The first have no ``index_progress`` row, or one without ``last_full_at``
    (a storage URL change deletes the row). The second were interrupted, for
    instance by the restart itself, or wait for their next run. Only projects
    in the loaded config count. Read-only.

    Args:
        ctx: the app context.
    """
    from sqlalchemy import or_, select

    from heliopuddle.server.database.orm import IndexProgress, Project, StorageLocation
    from heliopuddle.server.models.index import unfinished_pass

    progress = IndexProgress
    stmt = (
        select(
            Project.name,
            StorageLocation.name,
            StorageLocation.id,
            progress.last_full_at,
        )
        .join(Project, StorageLocation.project_id == Project.id)
        .outerjoin(progress, progress.storage_location_id == StorageLocation.id)
        .where(
            StorageLocation.active.is_(True),
            Project.name.in_(list(ctx.projects)),
            or_(progress.last_full_at.is_(None), progress.pass_started_at.is_not(None)),
        )
        .order_by(StorageLocation.id)
    )
    targets: list[IndexTarget] = []
    with ctx.sessionmaker() as session:
        for project, name, sl_id, last_full_at in session.execute(stmt).all():
            index_pass = unfinished_pass(session, sl_id)
            if index_pass is not None and (
                index_pass.scope == "all" or (last_full_at and ctx.projects[project].index.recent)
            ):
                scope, continues = index_pass.scope, index_pass.key
            else:
                scope, continues = "all", None
            targets.append(IndexTarget(project, name, sl_id, scope, continues))
    return targets
