"""Project configuration: storage locations, index and reconcile settings, the project."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from heliopuddle.config.models.analysis import FileAnalysisConfig
from heliopuddle.config.models.common import NAME_PATTERN, Size, validate_cron
from heliopuddle.config.models.rules import RuleConfig, RuleSpec
from heliopuddle.config.models.versioning import DEFAULT_VERSION_RULES, VersionRule
from heliopuddle.config.placeholders import (
    BLOCK_NAME_PATTERN,
    check_placeholders,
    display_text,
    has_placeholders,
    is_whole_placeholder,
)
from heliopuddle.durations import Duration
from heliopuddle.storage.backends import FIRST_LOCATION_SERVER_ONLY, server_only
from heliopuddle.storage.identity import ObjectKey, contains, root_key
from heliopuddle.storage.path_settings import PathSettings
from heliopuddle.storage.paths import storage_identity


class StorageLocationConfig(BaseModel):
    """One storage location of a project.

    Exactly one of ``url`` and ``block`` (a Prefect RemoteFileSystem block,
    STO-19) is set. ``url`` and every string of ``storage_options`` may hold
    ``{{ prefect.blocks.secret.<name> }}`` placeholders (STO-18), and
    ``storage_options`` may be one such placeholder; they are resolved lazily
    by :mod:`heliopuddle.storage.credentials`.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=NAME_PATTERN)
    url: str | None = Field(
        default=None,
        min_length=1,
        description="fsspec URL of the root, e.g. file:///data or <protocol>://bucket/prefix",
    )
    block: str | None = Field(
        default=None,
        pattern=BLOCK_NAME_PATTERN,
        description="Prefect RemoteFileSystem block giving the URL (basepath) and "
        "storage options (settings), instead of url",
    )
    storage_options: dict[str, Any] | str = Field(
        default_factory=dict,
        description="fsspec options, or one {{ prefect.blocks.secret.<name> }} placeholder "
        "whose JSON value is the mapping",
    )
    accept_external_changes: bool = True
    create_root: bool | Literal["auto"] = Field(
        default="auto",
        description="Create a missing root (true), never (false), or auto: create it except "
        "on object stores, whose bucket or container must already exist",
    )
    quota: Size | None = Field(default=None, gt=0, description="Optional indexed-size quota")
    paths: PathSettings = Field(
        default_factory=PathSettings,
        description="Which project paths this storage location holds: project_subfolder, "
        "include and exclude (STO-23, STO-26)",
    )

    #: Where the storage location was configured, e.g. ``proj.yaml: storage_locations.0``;
    #: set by the loader, used to name the field in credential problems.
    _origin: str | None = PrivateAttr(default=None)
    #: Whether this is the project's first storage location (set by ProjectConfig).
    _first: bool = PrivateAttr(default=False)

    @model_validator(mode="before")
    @classmethod
    def _moved_path_prefix(cls, data: Any) -> Any:
        """Name the new key for a config written before M7A (DEP-07)."""
        if isinstance(data, dict) and "path_prefix" in data:
            raise ValueError(
                "path_prefix has moved: write it as paths: {project_subfolder: <folder>}"
            )
        return data

    @field_validator("url")
    @classmethod
    def _url_placeholders(cls, v: str | None) -> str | None:
        if v is not None:
            check_placeholders(v, "url")
        return v

    @field_validator("storage_options")
    @classmethod
    def _options_placeholders(cls, v: dict[str, Any] | str) -> dict[str, Any] | str:
        if isinstance(v, str) and not is_whole_placeholder(v):
            raise ValueError(
                "must be a mapping, or a single {{ prefect.blocks.secret.<name> }} placeholder"
            )
        check_placeholders(v, "storage_options")
        return v

    @model_validator(mode="after")
    def _url_or_block(self) -> StorageLocationConfig:
        if (self.url is None) == (self.block is None):
            raise ValueError(f"storage location {self.name!r}: set exactly one of url and block")
        return self

    @property
    def display_url(self) -> str:
        """The configured URL (placeholders unresolved), or ``prefect-block:<name>``.

        Escaped braces (``{{{{``, ``}}}}``) are shown as the braces they stand for.
        Safe for logs and messages; it is also the storage location's ``url`` in the DB.
        """
        return display_text(self.url) if self.url is not None else f"prefect-block:{self.block}"

    @property
    def project_subfolder(self) -> str:
        """The project folder this storage location's root holds (``paths.project_subfolder``)."""
        return self.paths.project_subfolder

    @property
    def identity(self) -> str:
        """What must not change under a running index: URL, ``project_subfolder``, patterns.

        Compared with :func:`heliopuddle.server.models.storage_identity` of the
        DB row, so a prefix change (STO-23) stops an index started before it.
        """
        return storage_identity(self.display_url, self.project_subfolder, self.paths.patterns_hash)

    @property
    def uses_blocks(self) -> bool:
        """Whether resolving this storage location needs Prefect blocks."""
        return self.block is not None or has_placeholders(self.url, self.storage_options)

    @property
    def needs_services(self) -> bool:
        """Whether using this storage location needs Prefect (blocks or a config lock)."""
        return self.uses_blocks or server_only(self.url)

    @property
    def origin(self) -> str:
        """Where this storage location is configured, for messages."""
        return self._origin or f"storage location {self.name!r}"

    @property
    def is_first(self) -> bool:
        """Whether this is its project's first storage location (the upload target)."""
        return self._first

    def set_origin(self, origin: str) -> None:
        """Record where this storage location is configured (``<file>: storage_locations.<i>``)."""
        self._origin = origin


_PREFIX_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
_PREFIX_PROBE_DATE = datetime(2000, 1, 2, 3, 4, 5, tzinfo=UTC)


_RENAMED_INDEX_KEYS = {
    "full_schedule": "use index.schedule",
    "incremental_schedule": "use index.schedule (every index now also finds what changed), "
    "or index.recent to look at recent folders more often",
    "incremental_prefixes": "use index.recent.folders",
    "incremental_lookback": "use index.recent.lookback",
    "incremental_overlap": "remove it",
    "batch_size": "remove it",
    "batch": "remove it; HELIOPUDDLE_INDEX_MAX_RUN_TIME limits every index run",
    "retrigger": "remove it",
    "pause_between_runs": "remove it",
    "lock_timeout": "remove it",
}
"""``index:`` keys of releases up to 0.3, and what replaces each."""


MAX_RECENT_FOLDERS = 500


class RecentIndexConfig(BaseModel):
    """``index.recent``: index only the recent folders, more often than everything."""

    model_config = ConfigDict(extra="forbid")

    folders: list[str] = Field(
        min_length=1, description="strftime templates such as science/{date:%Y/%m/%d}"
    )
    schedule: str | None = Field(default=None, description="Cron (UTC)")
    lookback: Duration = Field(
        default=timedelta(days=2), ge=timedelta(), description="How many days back to look"
    )

    @field_validator("schedule")
    @classmethod
    def _cron(cls, v: str | None) -> str | None:
        return validate_cron(v)

    @field_validator("folders")
    @classmethod
    def _folders(cls, v: list[str]) -> list[str]:
        for template in v:
            for placeholder in _PREFIX_PLACEHOLDER.findall(template):
                if not placeholder.startswith("date:") or len(placeholder) == len("date:"):
                    raise ValueError(
                        f"{template!r}: only {{date:<strftime>}} placeholders are allowed"
                    )
            if template.startswith("/") or ".." in template.split("/"):
                raise ValueError(f"{template!r}: must be a relative path")
            # Format it once now (format syntax and strftime), so a template
            # the indexer would fail on is rejected at load time (DEP-12).
            try:
                probe = template.format(date=_PREFIX_PROBE_DATE)
            except (ValueError, KeyError, IndexError, AttributeError) as e:
                raise ValueError(f"{template!r}: invalid template: {e}") from None
            if probe.startswith("/") or ".." in probe.split("/"):
                raise ValueError(f"{template!r}: must expand to a relative path, got {probe!r}")
        return v

    @model_validator(mode="after")
    def _few_enough(self) -> Self:
        folders = len(self.folders) * (self.lookback.days + 1)
        if folders > MAX_RECENT_FOLDERS:
            raise ValueError(
                f"{len(self.folders)} folder(s) for {self.lookback.days} days are {folders} "
                f"folders to look at, more than {MAX_RECENT_FOLDERS}: use a shorter lookback "
                "(index.schedule indexes everything)"
            )
        return self


class IndexConfig(BaseModel):
    """Project ``index:`` settings. See docs/design/indexing.md."""

    model_config = ConfigDict(extra="forbid")

    schedule: str | None = Field(default=None, description="Cron (UTC); omit for on demand only")
    recent: RecentIndexConfig | None = Field(
        default=None, description="Also index only the recent folders, on their own schedule"
    )
    settle_time: Duration = Field(
        default=timedelta(seconds=60), description="Leave files modified more recently than this"
    )
    reverify_after: Duration = Field(
        default=timedelta(hours=1), description="Re-check copies left pending or deleting this long"
    )

    @model_validator(mode="before")
    @classmethod
    def _renamed(cls, data: Any) -> Any:
        old = [k for k in _RENAMED_INDEX_KEYS if isinstance(data, dict) and k in data]
        if old:
            advice = "; ".join(f"index.{key}: {_RENAMED_INDEX_KEYS[key]}" for key in old)
            raise ValueError(f"settings of an earlier release: {advice}")
        return data

    @field_validator("schedule")
    @classmethod
    def _cron(cls, v: str | None) -> str | None:
        return validate_cron(v)


class ReconcileConfig(BaseModel):
    """Project ``reconcile:`` settings (M5). See docs/design/rules.md#reconcile-m5."""

    model_config = ConfigDict(extra="forbid")

    schedule: str | None = Field(default=None, description="Cron for scheduled reconciles")
    verify: bool = Field(default=False, description="Re-hash available copies (scheduled runs)")
    rules: list[str] | None = Field(
        default=None, description="Rules to reconcile (scheduled runs); None means all"
    )
    max_rule_passes: int = Field(default=3, ge=1, description="Rule passes to reach a fixed point")
    max_failures: int = Field(default=5, ge=1, description="File failures before a pass stops")

    @field_validator("schedule")
    @classmethod
    def _cron(cls, v: str | None) -> str | None:
        return validate_cron(v)


def _refuse_overlapping_roots(locations: list[StorageLocationConfig]) -> None:
    """Refuse two storage locations whose roots are equal or nested in one store (STO-23).

    Their files would be one physical object under two names (e.g. a root at
    ``/data`` and one at ``/data/upload_mirror`` with ``project_subfolder:
    upload_mirror``), so a move between them would delete the file. Only
    literal URLs are checked; a root resolved from a Prefect block or
    placeholder is known only when used, where the transfer refuses the same
    object.

    Raises:
        ValueError: naming the two storage locations.
    """
    roots: list[tuple[str, ObjectKey]] = []
    for location in locations:
        if (
            location.url is None
            or location.uses_blocks
            or not isinstance(location.storage_options, dict)
        ):
            continue
        key = root_key(location.url, location.storage_options)
        if key is None:
            continue
        for name, other in roots:
            if contains(other, key) or contains(key, other):
                raise ValueError(
                    f"storage locations {name!r} and {location.name!r} overlap: one root is "
                    "the other or lies inside it, so their files would be the same objects "
                    "under two names; give each storage location its own root (STO-23)"
                )
        roots.append((location.name, key))


class ProjectConfig(BaseModel):
    """A project: a named set of files stored in one or more storage locations."""

    model_config = ConfigDict(extra="allow")

    project: str = Field(pattern=NAME_PATTERN)
    storage_locations: list[StorageLocationConfig] = Field(min_length=1)
    index: IndexConfig = Field(default_factory=IndexConfig)
    versioning: list[VersionRule] = Field(
        default_factory=lambda: list(DEFAULT_VERSION_RULES),
        description="Version rules; first match wins. Unset: one default number rule "
        "for names like file_v12.csv; [] turns versioning off",
    )
    rules: list[RuleConfig] = Field(default_factory=list)
    reconcile: ReconcileConfig = Field(default_factory=ReconcileConfig)
    file_analysis: FileAnalysisConfig | None = Field(
        default=None, description="Find gaps and bad data in data files; unset: not analysed"
    )

    @field_validator("storage_locations")
    @classmethod
    def _unique_names(cls, v: list[StorageLocationConfig]) -> list[StorageLocationConfig]:
        names = [s.name for s in v]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"duplicate storage location names: {', '.join(dupes)}")
        for index, location in enumerate(v):
            location._first = index == 0  # pyright: ignore[reportPrivateUsage]
        if v and server_only(v[0].url):
            raise ValueError(f"storage location {v[0].name!r}: {FIRST_LOCATION_SERVER_ONLY}")
        _refuse_overlapping_roots(v)
        return v

    @field_validator("rules")
    @classmethod
    def _unique_rules(cls, rules: list[RuleConfig]) -> list[RuleConfig]:
        names = [rule.name for rule in rules]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"duplicate rule names: {', '.join(duplicates)}")
        return rules

    @model_validator(mode="after")
    def _known_extras(self) -> ProjectConfig:
        unknown = set((self.model_extra or {}).keys())
        if unknown:
            raise ValueError(f"unknown keys: {', '.join(sorted(unknown))}")
        for index, rule in enumerate(self.rules):
            try:
                self.validate_rule(rule)
            except ValueError as error:
                raise ValueError(f"rules.{index}: {error}") from error
        self.check_rule_names(self.reconcile.rules, field="reconcile.rules")
        return self

    def check_rule_names(self, names: list[str] | None, *, field: str = "rules") -> None:
        """Check that every name in ``names`` is a configured rule of this project.

        Raises:
            ValueError: naming the unknown rules.
        """
        unknown = sorted(set(names or ()) - {rule.name for rule in self.rules})
        if unknown:
            raise ValueError(f"{field}: unknown rule(s): {', '.join(unknown)}")

    def validate_rule(self, spec: RuleSpec) -> None:
        """Validate a configured or one-off rule's storage-location references.

        Raises:
            ValueError: if the source or destination is not in this project.
        """
        names = {location.name for location in self.storage_locations}
        if spec.source not in names:
            raise ValueError(f"source storage location {spec.source!r} does not exist")
        if spec.destination is not None and spec.destination not in names:
            raise ValueError(f"destination storage location {spec.destination!r} does not exist")

    def rule(self, name: str) -> RuleConfig:
        """Return a configured rule by name.

        Raises:
            KeyError: if this project has no rule with that name.
        """
        for rule in self.rules:
            if rule.name == name:
                return rule
        raise KeyError(name)

    def storage_location(self, name: str | None = None) -> StorageLocationConfig:
        """Return the named storage location, or the first one when ``name`` is None.

        Raises:
            KeyError: if there is no storage location with that name.
        """
        if name is None:
            return self.storage_locations[0]
        for s in self.storage_locations:
            if s.name == name:
                return s
        raise KeyError(name)
