"""Helpers shared by the ``/projects`` endpoints."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from heliopuddle.config import ProjectConfig, StorageLocationConfig
from heliopuddle.server.api.problems import public_problem
from heliopuddle.server.schemas import ProjectRead
from heliopuddle.server.services.index_status import index_status
from heliopuddle.storage.backends import server_only
from heliopuddle.storage.credentials import StorageLocationIncomplete, location_problems, resolve
from heliopuddle.storage.path_settings import PathSettings

if TYPE_CHECKING:
    from heliopuddle.server.context import AppContext
    from heliopuddle.server.database.orm import IndexProgress, StorageLocation


def _direct_access(
    url: str, cfg: StorageLocationConfig | None, project_subfolder: str = ""
) -> bool:
    """Whether clients may open the storage location themselves (not server-only, STO-05).

    Decided by the resolved URL, so a block resolving to a server-only backend
    is covered; while it cannot be resolved the answer is False. Never for a
    storage location with a ``project_subfolder`` (STO-23). Only the flag is
    returned, never the resolved credentials.
    """
    if project_subfolder:
        # A client released before project_subfolder (STO-23) would put files at
        # <root>/<project path>; only the server maps them.
        return False
    if cfg is None or not cfg.uses_blocks:
        return not server_only(cfg.url if cfg is not None else url)
    try:
        resolved, _ = resolve(cfg)
    except StorageLocationIncomplete:
        return False
    return not server_only(resolved)


def storage_location_read(
    ctx: AppContext,
    project: str,
    row: StorageLocation,
    progress: IndexProgress | None,
    *,
    include_url: bool = True,
    full_paths: bool = True,
) -> dict[str, Any]:
    """The fields of a storage location's API record (``url`` blank unless ``include_url``).

    ``index`` says what indexing is doing (SVC-34); its error texts may name the
    backend, so they too are left out unless ``include_url``.

    ``status`` and ``problems`` say whether its Prefect blocks resolve (STO-18);
    an inactive storage location (no ``cfg``) is ``ok``. Without
    ``full_paths`` the problems name files without their server paths.
    """
    cfg = ctx.storage_location_config(project, row.name) if row.active else None
    problems = location_problems(cfg) if cfg else []
    # An inactive storage location has no config: report what the DB recorded.
    paths = cfg.paths if cfg else PathSettings(project_subfolder=row.project_subfolder)
    if not full_paths:
        problems = [public_problem(p) for p in problems]
    return {
        "name": row.name,
        "url": row.url if include_url else "",
        "accept_external_changes": row.accept_external_changes,
        "active": row.active,
        "create_root": cfg.create_root if cfg else "auto",
        "quota": cfg.quota if cfg else None,
        "paths": paths.model_dump(mode="json"),
        "pruning_pending": row.file_patterns_hash != row.patterns_applied_hash,
        "status": "incomplete" if problems else "ok",
        "direct_access": _direct_access(row.url, cfg, paths.project_subfolder),
        "problems": problems,
        "index": index_status(
            progress,
            ctx.projects[project].index if cfg else None,
            ctx.settings,
            show_errors=include_url,
        ),
    }


def project_read(cfg: ProjectConfig) -> ProjectRead:
    """A project and the names of its storage locations."""
    return ProjectRead(name=cfg.project, storage_locations=[s.name for s in cfg.storage_locations])
