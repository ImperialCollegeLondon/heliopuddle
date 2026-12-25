"""Run submission schemas.

This module must not import SQLAlchemy or anything from ``heliopuddle.server``
other than the schema modules: the client imports it.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from heliopuddle.config.models import RuleSpec
from heliopuddle.globs import MAX_GLOB_LENGTH
from heliopuddle.server.schemas.indexing import IndexScope


class RunRequest(BaseModel):
    """The index variant of ``POST /projects/{p}/runs``."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["index"]
    storage_location: str | None = Field(
        default=None, description="Defaults to the project's first storage location"
    )
    scope: IndexScope = Field(
        default="all",
        description="all: the whole storage location; recent: only the index.recent folders",
    )

    @model_validator(mode="before")
    @classmethod
    def _without_mode(cls, data: Any) -> Any:
        """Accept clients up to 0.3, which always send ``mode``: every index is a full one now."""
        if isinstance(data, dict) and data.get("mode") in ("full", "incremental"):
            return {key: value for key, value in data.items() if key != "mode"}
        return data


class RuleRunRequest(BaseModel):
    """Run a configured rule without overriding its validated configuration."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["rule"]
    rule: str = Field(min_length=1)
    mode: Literal["full", "incremental"] = "incremental"
    dry_run: bool = False


class RuleOnceRunRequest(BaseModel):
    """Run one complete, unsaved specification as a single full batch."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["rule_once"]
    spec: RuleSpec


class ReconcileRunRequest(BaseModel):
    """Reconcile the project (M5): index, optional verify, then rules to a fixed point."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["reconcile"]
    verify: bool = Field(default=False, description="Also re-hash every available copy")
    rules: list[str] | None = Field(
        default=None, description="Only these rules in the rule phase; None means all"
    )


class AnalysisRunRequest(BaseModel):
    """Analyse the files that are new or changed; with ``file_ids`` or ``path``, those again too."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["analysis"]
    file_ids: list[int] | None = Field(
        default=None, max_length=1000, description="Analyse these files again, changed or not"
    )
    path: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_GLOB_LENGTH,
        description="Analyse the files matching this path glob again, changed or not",
    )


RunSubmission = Annotated[
    RunRequest | RuleRunRequest | RuleOnceRunRequest | ReconcileRunRequest | AnalysisRunRequest,
    Field(discriminator="kind"),
]


class RunInfo(BaseModel):
    """A submitted Prefect flow run."""

    flow_run_id: str
    flow_run_url: str | None = None
    deployment: str
