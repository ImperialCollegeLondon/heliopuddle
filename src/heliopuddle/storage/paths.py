"""Paths, temporary names and records of a storage location (no I/O).

Split out of :mod:`heliopuddle.storage.location`, which re-exports every name.
"""

from __future__ import annotations

import io
import re
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO, Literal

from heliopuddle.storage.redact import redact_text, redact_url

TEMP_SUFFIX = ".hp-tmp"

MAX_PATH_BYTES = 1024
"""The longest file path, in UTF-8 bytes (API-24)."""

MAX_SEGMENT_BYTES = 255
"""The longest path segment (file or folder name), in UTF-8 bytes (API-24)."""

# C0 and C1 control characters and the Unicode line and paragraph separators:
# they forge log lines, and NUL is refused by Postgres.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def path_problem(path: str) -> str | None:
    """Why ``path`` is not a valid relative store path, or None (STO-01, API-24).

    A path is ``/``-separated and relative, with no empty, ``.`` or ``..``
    segment, not a temporary name (``*.hp-tmp``), valid Unicode without control
    or line-separator characters, at most :data:`MAX_PATH_BYTES` long with no
    segment over :data:`MAX_SEGMENT_BYTES`. A message about length does not
    quote the path.
    """
    try:
        size = len(path.encode("utf-8"))
    except UnicodeEncodeError:
        return "path must be valid Unicode text"
    if size > MAX_PATH_BYTES:
        return f"path is {size} bytes long; at most {MAX_PATH_BYTES} are allowed"
    if _CONTROL.search(path):
        return f"path must not contain control or line-separator characters: {path!r}"
    if not path or path.startswith("/") or "\\" in path:
        return f"path must be relative and '/'-separated: {path!r}"
    segments = path.split("/")
    if any(part in {"", ".", ".."} for part in segments):
        return f"path must not contain empty, '.' or '..' segments: {path!r}"
    longest = max(len(part.encode("utf-8")) for part in segments)
    if longest > MAX_SEGMENT_BYTES:
        return f"a path segment is {longest} bytes long; at most {MAX_SEGMENT_BYTES} are allowed"
    if path.endswith(TEMP_SUFFIX):
        return f"path must not end with {TEMP_SUFFIX}: {path!r}"
    return None


_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"{device}{n}" for device in ("COM", "LPT") for n in "0123456789¹²³"}
)
"""Windows device names: ``con.txt`` names the console there, not a file."""


def alias_problem(path: str) -> str | None:
    """Why a new ``path`` could be another name for an existing object, or None (API-24).

    On case-insensitive or normalising storage (SMB, Windows, macOS) a name
    with a trailing dot or space, a Windows device name, or another Unicode
    normalisation of a name reaches an object of another name. New paths
    written through the API must therefore be in NFC with no segment ending in
    a dot or space and no device name (``CON``, ``NUL``, ``COM1``, ...). Objects
    already in a store keep their names: indexing does not apply this.
    """
    if unicodedata.normalize("NFC", path) != path:
        return f"path must be in Unicode normal form C (NFC): {path!r}"
    for segment in path.split("/"):
        if segment.endswith((".", " ")):
            return f"a path segment must not end with a dot or a space: {segment!r}"
        if segment.split(".", 1)[0].rstrip(" ").upper() in _RESERVED:
            return f"a path segment must not be a Windows device name: {segment!r}"
    return None


CreateRoot = bool | Literal["auto"]


class CheckedReader(io.RawIOBase):
    """Check operation ownership before and after each read from a binary source."""

    def __init__(self, source: BinaryIO, check: Callable[[], None]) -> None:
        self.source = source
        self.check = check

    def read(self, size: int = -1) -> bytes:
        self.check()
        data = self.source.read(size)
        self.check()
        return data


def staging_path(path: str, token: str) -> str:
    """Unique staging path for an operation: ``<path>.<token>.hp-tmp``."""
    return f"{path}.{token}{TEMP_SUFFIX}"


def backup_path(path: str, token: str) -> str:
    """Backup path used while publishing an overwrite: ``<path>.<token>.hp-old.hp-tmp``."""
    return f"{path}.{token}.hp-old{TEMP_SUFFIX}"


@dataclass(frozen=True)
class TempName:
    """A parsed ``<name>.<token>.hp-tmp`` or ``<name>.<token>.hp-old.hp-tmp`` file name.

    Attributes:
        name: the final name (or path) the temporary file belongs to.
        token: the operation token (a UUID) in the name.
        backup: True for a backup (``.hp-old.hp-tmp``), False for a staged file.
    """

    name: str
    token: str
    backup: bool


def parse_temp_path(path: str) -> TempName | None:
    """Parse a staging or backup path made by :func:`staging_path` or :func:`backup_path`.

    The token must be a canonical UUID, so a file such as
    ``data.dat.v2.<token>.hp-tmp`` is never read as a temporary file of
    ``data.dat``.

    Args:
        path: a relative path or a bare file name.

    Returns:
        The parts, or None if ``path`` does not have exactly that shape.
    """
    if not path.endswith(TEMP_SUFFIX):
        return None
    rest = path[: -len(TEMP_SUFFIX)]
    backup = rest.endswith(".hp-old")
    if backup:
        rest = rest[: -len(".hp-old")]
    name, dot, token = rest.rpartition(".")
    if not dot or not name:
        return None
    try:
        if str(uuid.UUID(token)) != token:
            return None
    except ValueError:
        return None
    return TempName(name, token, backup)


class SymlinkError(ValueError):
    """A path goes through a symbolic link, or is not a regular file (STO-15).

    A storage location never follows links, and never reads FIFOs, sockets or
    devices (a FIFO would block a reader forever).
    """


class StorageRootMissingError(FileNotFoundError):
    """The root of a storage location (its bucket, container, share or directory) is missing.

    Raised when the root does not exist and ``create_root`` does not allow
    creating it, or creating it did not work.
    """

    def __init__(self, url: str, reason: str | None = None) -> None:
        super().__init__(
            f"the root of storage location {redact_url(url)!r} does not exist: "
            + (
                redact_text(reason)
                if reason
                else "create the bucket, container, share or directory, or set create_root: true"
            )
        )
        self.url = redact_url(url)


@dataclass(frozen=True)
class ListEntry:
    """One file found by :meth:`StorageLocation.list_files`.

    Attributes:
        path: the relative, ``/``-separated project path (including the
            storage location's ``project_subfolder``, if any).
        size: size in bytes.
        mtime: modification time (timezone-aware), if the backend reports one.
        md5: the backend's own md5 (hex) if it reports one, else None.
    """

    path: str
    size: int
    mtime: datetime | None
    md5: str | None = None


@dataclass(frozen=True)
class FileInfo:
    """Size and modification time of a file in a storage location."""

    size: int
    mtime: datetime | None


class PathOutsideStorageLocation(FileNotFoundError, ValueError):
    """A project path that a storage location with a ``project_subfolder`` cannot hold (STO-23).

    Both a ``ValueError`` (an invalid path for this storage location) and a
    ``FileNotFoundError``: nothing can exist there, so code that treats "not
    found" as gone (index removals, deletes, reads that try the next copy)
    handles a copy left outside a changed prefix correctly.
    """


_GLOB_CHARS = frozenset("*?[]{}")


def normalise_project_subfolder(prefix: str | None) -> str:
    """Return a storage location's ``project_subfolder`` in canonical form (``""``: whole project).

    The prefix is the project folder that the storage location's root holds,
    e.g. ``upload_mirror`` or ``data/mirror``: relative, ``/``-separated, one
    or more plain segments. A trailing ``/`` is dropped.

    Raises:
        ValueError: an absolute path (a leading ``/``), a ``\\``, an empty, ``.`` or ``..``
            segment, or a glob character.
    """
    if not prefix:
        return ""
    if prefix.startswith("/") or "\\" in prefix:
        raise ValueError(f"project_subfolder must be a relative '/'-separated folder: {prefix!r}")
    text = prefix.strip("/")
    segments = text.split("/")
    if not text or any(seg in ("", ".", "..") for seg in segments):
        raise ValueError(f"project_subfolder has an empty, '.' or '..' segment: {prefix!r}")
    if _GLOB_CHARS & set(text):
        raise ValueError(f"project_subfolder may not contain glob characters: {prefix!r}")
    return text


def strip_project_subfolder(project_subfolder: str, path: str) -> str:
    """Map a normalised project ``path`` to its path within a storage location.

    Args:
        project_subfolder: the storage location's normalised ``project_subfolder``.
        path: a normalised relative project path.

    Raises:
        PathOutsideStorageLocation: ``path`` is not below ``project_subfolder``.
    """
    if not project_subfolder:
        return path
    if not path.startswith(project_subfolder + "/"):
        raise PathOutsideStorageLocation(
            f"path {path!r} is outside this storage location, which holds only "
            f"{project_subfolder + '/'!r}"
        )
    return path[len(project_subfolder) + 1 :]


def listing_scope(project_subfolder: str, prefix: str) -> str | None:
    """Where to list for the project listing ``prefix``, relative to the root.

    Returns ``""`` for the whole root, a relative folder within it, or None
    when ``prefix`` lies outside the storage location (nothing to list).
    """
    if not project_subfolder:
        return prefix
    if not prefix or project_subfolder == prefix or project_subfolder.startswith(prefix + "/"):
        return ""  # the listing covers the whole storage location
    if prefix.startswith(project_subfolder + "/"):
        return prefix[len(project_subfolder) + 1 :]
    return None


def storage_identity(url: str, project_subfolder: str, patterns_hash: str = "") -> str:
    """A storage location's identity for "did it change?" checks (STO-23, STO-26).

    The URL, plus any ``project_subfolder`` and file pattern hash, so an index
    started before either changed stops cleanly. With neither it is the URL alone.
    """
    identity = url.rstrip("/")
    if project_subfolder:
        identity += f" [project_subfolder={project_subfolder}]"
    if patterns_hash:
        identity += f" [patterns={patterns_hash}]"
    return identity
