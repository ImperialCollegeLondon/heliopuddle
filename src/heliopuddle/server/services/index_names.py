"""Names shared by the index deployment, the runs API and the runtime (SVC-09, SVC-13)."""

from __future__ import annotations

from heliopuddle.server.schemas.indexing import IndexScope

INDEX_FLOW = "index_storage_location"
INDEX_DEPLOYMENT_NAME = "index-storage-location"
INDEX_DEPLOYMENT = f"{INDEX_FLOW}/{INDEX_DEPLOYMENT_NAME}"
"""The one index deployment, as used by ``run_deployment``."""

OLD_INDEX_FLOWS = ("index_full", "index_incremental")
"""Flows of releases up to 0.3, which had two deployments per storage location."""

SYSTEM_USER = "heliopuddle:index"
"""``created_by``/``updated_by`` for rows written by the indexer."""


def index_schedule_slug(
    project_id: int, storage_location_id: int, project: str, storage_location: str, scope: str
) -> str:
    """Return a schedule's slug, e.g. ``p1-sl2-demo-primary-all`` (SVC-13).

    The ids make it unique (``alpha-beta``/``primary`` and
    ``alpha``/``beta-primary`` differ); the names keep it readable.
    """
    return f"p{project_id}-sl{storage_location_id}-{project}-{storage_location}-{scope}"


def index_parameters(
    project: str, storage_location: str, scope: IndexScope = "all", continues: str | None = None
) -> dict[str, str]:
    """Return the flow parameters of an index run."""
    parameters = {"project": project, "storage_location": storage_location, "scope": scope}
    return parameters | ({"continues": continues} if continues else {})


def storage_location_lock(project: str, storage_location: str) -> str:
    """Return the concurrency limit name for a storage location."""
    return f"storage-location:{project}:{storage_location}"
