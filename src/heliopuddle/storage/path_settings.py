"""Which project paths a storage location holds: subfolder and file patterns (STO-23, STO-26).

Pure code (no I/O, nothing from the server) so the client can run the same
check before it writes. Globs are hp's own (:mod:`heliopuddle.globs`).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from heliopuddle.globs import MAX_GLOB_LENGTH, glob_match_tree, literal_prefix
from heliopuddle.storage.paths import normalise_project_subfolder, parse_temp_path


def _check_glob(glob: str, field: str) -> str:
    """Return ``glob`` if it is a valid path glob, else raise ``ValueError`` naming it."""
    if not isinstance(glob, str) or not glob:
        raise ValueError(f"{field}: a glob must be a non-empty string, got {glob!r}")
    if len(glob) > MAX_GLOB_LENGTH:
        raise ValueError(f"{field}: glob is {len(glob)} characters; at most {MAX_GLOB_LENGTH}")
    if glob.startswith("/") or "\\" in glob:
        raise ValueError(f"{field}: glob must be relative and '/'-separated: {glob!r}")
    body = glob[:-1] if glob.endswith("/") else glob
    if any(seg in ("", ".", "..") for seg in body.split("/")):
        raise ValueError(f"{field}: glob has an empty, '.' or '..' segment: {glob!r}")
    return glob


class PathSettings(BaseModel):
    """The project paths a storage location can hold.

    Attributes:
        project_subfolder: the project folder the root holds (``""``: the whole project).
        include: globs of which paths are held (None: every path; ``[]`` is refused).
        exclude: globs of paths that are never held; they override ``include``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    project_subfolder: str = Field(
        default="",
        description="The project folder this storage location's root holds, e.g. "
        "upload_mirror: the project path upload_mirror/x.csv is stored at <root>/x.csv and "
        "paths outside it cannot have a copy here (STO-23). Empty: the whole project",
    )
    include: tuple[str, ...] | None = Field(
        default=None,
        description="Globs of the project paths held here; omit for every path. "
        "A glob naming a folder covers everything below it",
    )
    exclude: tuple[str, ...] = Field(
        default=(),
        description="Globs of project paths never held here; they override include",
    )

    @field_validator("project_subfolder")
    @classmethod
    def _subfolder(cls, v: str) -> str:
        return normalise_project_subfolder(v)

    @field_validator("include")
    @classmethod
    def _include(cls, v: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if v is None:
            return None
        if not v:
            raise ValueError(
                "include: [] would exclude every file; omit include to select everything"
            )
        return tuple(_check_glob(g, "include") for g in v)

    @field_validator("exclude")
    @classmethod
    def _exclude(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_check_glob(g, "exclude") for g in v)

    @property
    def has_patterns(self) -> bool:
        """Whether ``include`` or ``exclude`` limit the paths."""
        return self.include is not None or bool(self.exclude)

    @property
    def patterns_hash(self) -> str:
        """A stable hash of the patterns (``""`` without any); the subfolder is not part of it."""
        if not self.has_patterns:
            return ""
        canonical: dict[str, Any] = {
            "include": None if self.include is None else sorted(set(self.include)),
            "exclude": sorted(set(self.exclude)),
        }
        text = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()

    @property
    def patterns_only(self) -> PathSettings:
        """The same ``include`` and ``exclude`` over the whole project (no ``project_subfolder``).

        For the checks that judge a copy by its patterns alone: a subfolder change has
        its own reset (STO-23).
        """
        return self.model_copy(update={"project_subfolder": ""})

    def _subfolder_allows(self, path: str) -> bool:
        sub = self.project_subfolder
        return not sub or path.startswith(sub + "/")

    def _subject(self, path: str) -> str:
        """The path to match: a staging file stands for the file it will become."""
        temp = parse_temp_path(path)
        return temp.name if temp is not None else path

    def rejection(self, path: str) -> str | None:
        """Why this storage location does not hold project ``path``, or None if it does."""
        subject = self._subject(path)
        if not self._subfolder_allows(subject):
            return f"outside project_subfolder {self.project_subfolder!r}"
        if self.include is not None and not any(glob_match_tree(subject, g) for g in self.include):
            return f"matches no include glob ({', '.join(self.include)})"
        for glob in self.exclude:
            if glob_match_tree(subject, glob):
                return f"matches exclude glob {glob!r}"
        return None

    def selects(self, path: str) -> bool:
        """Whether this storage location holds project ``path`` (a staging path as its file)."""
        return self.rejection(path) is None

    def _folder_in_scope(self, folder: str) -> bool:
        sub = self.project_subfolder
        if not sub or not folder:
            return True
        return folder == sub or folder.startswith(sub + "/") or sub.startswith(folder + "/")

    def may_contain(self, folder: str) -> bool:
        """Whether some path below project ``folder`` could be selected (for listing pruning).

        Conservative: False only when no path below ``folder`` (no trailing
        slash, ``""`` for the root) can be selected.
        """
        if not self._folder_in_scope(folder):
            return False
        if not folder:
            return True
        if any(glob_match_tree(folder, g) for g in self.exclude):
            return False
        if self.include is None:
            return True
        for glob in self.include:
            prefix = literal_prefix(glob)
            if (
                glob_match_tree(folder, glob)
                or prefix.startswith(folder + "/")
                or (folder + "/").startswith(prefix)
            ):
                return True
        return False


class PathSettingsRecord(PathSettings):
    """:class:`PathSettings` as an API record: unknown keys are ignored.

    The client parses the server's storage-location record with this, so a
    newer server that adds a key under ``paths`` does not break an older
    client. The configuration keeps the strict :class:`PathSettings`.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)
