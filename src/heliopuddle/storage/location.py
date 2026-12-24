"""An fsspec-backed storage location. See docs/design/storage.md.

This module uses only the generic fsspec filesystem API. Anything that differs
per backend is in :mod:`heliopuddle.storage.backends`.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import posixpath
from collections.abc import Mapping
from typing import Any, BinaryIO

import fsspec
from fsspec.core import url_to_fs

from heliopuddle.storage import backends, nofollow
from heliopuddle.storage.backend_errors import translate_not_found
from heliopuddle.storage.hashing import md5_stream
from heliopuddle.storage.location_listing import ListingMixin, listing_order
from heliopuddle.storage.location_writes import WritesMixin
from heliopuddle.storage.path_settings import PathSettings
from heliopuddle.storage.paths import (
    TEMP_SUFFIX,
    CheckedReader,
    CreateRoot,
    FileInfo,
    ListEntry,
    PathOutsideStorageLocation,
    StorageRootMissingError,
    SymlinkError,
    TempName,
    backup_path,
    listing_scope,
    normalise_project_subfolder,
    parse_temp_path,
    staging_path,
    strip_project_subfolder,
)

logger = logging.getLogger(__name__)

__all__ = [
    "TEMP_SUFFIX",
    "CheckedReader",
    "CreateRoot",
    "FileInfo",
    "ListEntry",
    "PathOutsideStorageLocation",
    "StorageLocation",
    "StorageRootMissingError",
    "SymlinkError",
    "TempName",
    "backup_path",
    "listing_order",
    "normalise_project_subfolder",
    "parse_temp_path",
    "staging_path",
]


def _relative(path: str) -> str:
    """Validate and normalise a relative ``/``-separated project path (``""`` for ``.``).

    Only a whole ``..`` segment escapes: a name such as ``..data`` is ordinary.

    Raises:
        ValueError: if ``path`` is empty, absolute, uses ``\\`` or escapes the root.
    """
    if not path or path.startswith("/") or "\\" in path:
        raise ValueError(f"path must be relative and '/'-separated: {path!r}")
    normalised = posixpath.normpath(path)
    if normalised == ".." or normalised.startswith("../"):
        raise ValueError(f"path escapes the storage location root: {path!r}")
    return "" if normalised == "." else normalised


class StorageLocation(ListingMixin, WritesMixin):
    """A root URL plus storage options, addressed with relative ``/`` paths.

    Args:
        url: fsspec URL of the root, e.g. ``file:///data`` or
            ``<protocol>://bucket/prefix``.
        storage_options: passed to the fsspec filesystem.
        create_root: create a missing root (True), never create it (False),
            or choose per backend (``"auto"``: create it except on object
            stores, whose bucket or container must already exist).
        project_subfolder: the project folder this storage location's root holds
            (STO-23), e.g. ``upload_mirror``; ``""`` for the whole project.
            Every path argument and every listed path is a project path:
            ``upload_mirror/x.csv`` is stored at ``<root>/x.csv``, and a path
            outside the prefix raises :class:`PathOutsideStorageLocation`.
        paths: the whole :class:`~heliopuddle.storage.path_settings.PathSettings`
            (``project_subfolder`` and file patterns, STO-26); when given, it
            replaces ``project_subfolder``. :meth:`selects` answers it and
            :meth:`list_files` never descends into a folder that cannot hold a
            selected path.

    Raises:
        ValueError: if ``create_root`` is not True, False or ``"auto"``, or
            ``project_subfolder`` is not a plain relative folder.
    """

    def __init__(
        self,
        url: str,
        storage_options: Mapping[str, Any] | None = None,
        create_root: CreateRoot = "auto",
        project_subfolder: str = "",
        paths: PathSettings | None = None,
    ) -> None:
        if not (isinstance(create_root, bool) or create_root == "auto"):
            raise ValueError(f"create_root must be true, false or auto: {create_root!r}")
        self.paths = paths or PathSettings(project_subfolder=project_subfolder)
        self.project_subfolder = self.paths.project_subfolder
        self.url = url
        self.storage_options = dict(storage_options or {})
        fs, root = url_to_fs(url, **self.storage_options)
        self.fs: fsspec.AbstractFileSystem = fs
        self.root = root.rstrip("/") or "/"
        self.create_root: CreateRoot = create_root

    @property
    def protocol(self) -> str:
        """The filesystem's primary protocol, e.g. ``file``."""
        protocol = self.fs.protocol
        return protocol if isinstance(protocol, str) else protocol[0]

    def full_path(self, path: str) -> str:
        """Return the filesystem path of a relative project path.

        Raises:
            ValueError: if ``path`` is absolute, empty or escapes the root.
            PathOutsideStorageLocation: ``path`` is outside the ``project_subfolder``.
        """
        normalised = _relative(path)
        if not normalised:
            raise ValueError(f"path escapes the storage location root: {path!r}")
        return self._join(strip_project_subfolder(self.project_subfolder, normalised))

    def _join(self, rel: str) -> str:
        """The filesystem path of ``rel``, a validated path relative to the root (``""``: root)."""
        if not rel:
            return self.root
        return posixpath.join(self.root, rel) if self.root != "/" else "/" + rel

    def dir_path(self, directory: str) -> str | None:
        """The filesystem path of a project folder, or None if it is outside this location.

        Unlike :meth:`full_path`, the ``project_subfolder`` folder itself and its
        parents map to the root (a listing there sees the whole storage
        location), and ``""`` is the whole project.

        Raises:
            ValueError: if ``directory`` is absolute or escapes the root.
        """
        folder = "" if not directory.strip("/") else _relative(directory.rstrip("/"))
        scope = listing_scope(self.project_subfolder, folder)
        return None if scope is None else self._join(scope)

    def selects(self, path: str) -> bool:
        """Whether this storage location holds project ``path`` (``paths.selects``, STO-26)."""
        return self.paths.selects(path)

    def covers(self, path: str) -> bool:
        """Whether the project ``path`` can have a copy here (inside the ``project_subfolder``)."""
        try:
            self.full_path(path)
        except ValueError:
            return False
        return True

    def refuse_symlink(self, path: str) -> None:
        """Raise :class:`SymlinkError` if ``path`` is, or lies below, a link, or is not a file.

        A FIFO, socket or device is refused like a link (STO-15).
        """
        reason = backends.unsafe_path(self.fs, self.root, self.full_path(path))
        if reason is not None:
            raise SymlinkError(f"path {reason}: {path!r}")

    def exists(self, path: str) -> bool:
        """Return True if ``path`` exists (False outside the ``project_subfolder``: nothing can).

        Raises:
            SymlinkError: ``path`` is, or lies below, a symbolic link (STO-15).
        """
        try:
            full = self.full_path(path)
        except PathOutsideStorageLocation:
            return False  # invalid paths still raise ValueError
        self.refuse_symlink(path)
        return self.fs.exists(full)

    def info(self, path: str) -> FileInfo:
        """Return the size and modification time of ``path``.

        Asks the store, never a cached listing.

        Raises:
            FileNotFoundError: if it does not exist.
            IsADirectoryError: it is a directory.
            SymlinkError: ``path`` is, or lies below, a symbolic link (STO-15).
        """
        self.refuse_symlink(path)
        full = self.full_path(path)
        self.fs.invalidate_cache(posixpath.dirname(full))
        with translate_not_found():
            info = self.fs.info(full)
        if info.get("type") == "directory":
            raise IsADirectoryError(errno.EISDIR, "is a directory", path)
        return FileInfo(size=int(info["size"]), mtime=backends.info_mtime(info))

    def free_space(self, *, quota: int | None = None, indexed_size: int = 0) -> int | None:
        """Return the smaller native/quota free space, or None when unlimited.

        Args:
            quota: optional configured byte limit.
            indexed_size: indexed bytes in non-deleted copies in this storage location.
        """
        native = backends.free_space(self.fs, self.root)
        if quota is None:
            return native
        remaining = max(0, quota - indexed_size)
        return remaining if native is None else min(native, remaining)

    def open_read(self, path: str) -> BinaryIO:
        """Open ``path`` for binary reading.

        Raises:
            SymlinkError: ``path`` is, or lies below, a symbolic link (STO-15).
        """
        self.refuse_symlink(path)
        full = self.full_path(path)
        if (local := self._local()) is not None:
            return nofollow.open_below(local, posixpath.relpath(full, self.root))
        with translate_not_found():
            return self.fs.open(full, "rb")  # type: ignore[return-value]

    def md5(self, path: str) -> str:
        """Return the hex md5 of ``path`` by hashing its content (never a stored md5).

        Only a backend that verified hp's own write with the provider's hash
        (:func:`~heliopuddle.storage.backends.verified_md5`) skips the read.
        """
        known = backends.verified_md5(self.fs, self.full_path(path))
        if known is not None:
            return known
        with self.open_read(path) as f:
            return md5_stream(f)

    def root_exists(self) -> bool:
        """Return True if the storage location's root exists.

        On object stores only the bucket or container has to exist (prefixes
        are implicit); elsewhere the root directory itself.
        """
        return bool(self.fs.exists(backends.root_anchor(self.fs.protocol, self.root)))

    def check_root(self) -> bool:
        """List the root, past any cache, to see whether the store answers.

        Returns:
            Whether there is anything in it. An empty root may be the mount
            point of a file system that is not mounted.

        Raises:
            StorageRootMissingError: the root is not there.
            Exception: whatever the backend raises when it does not answer.
        """
        self.fs.invalidate_cache()
        root = self._strip(self.root)
        try:
            listing = backends.list_dir(self.fs, root)
        except FileNotFoundError:
            self.require_root()
            return False  # an object store without an object below the root
        return any(self._strip(str(info.get("name", ""))) != root for info in listing)

    def require_root(self) -> None:
        """Raise :class:`StorageRootMissingError` if the root does not exist."""
        if not self.root_exists():
            raise StorageRootMissingError(self.url)

    @property
    def may_create_root(self) -> bool:
        """True if a missing root is created: ``create_root`` True, or auto off object stores."""
        if self.create_root == "auto":
            return not backends.is_object_store(self.fs.protocol)
        return bool(self.create_root)

    def ensure_root(self) -> None:
        """Make sure the root exists, creating it if ``create_root`` allows (STO-08).

        The root is created with the generic ``fs.mkdir(anchor, create_parents=True)``
        on its anchor (:func:`heliopuddle.storage.backends.root_anchor`): the
        root directory itself, or on an object store the bucket or container.

        Raises:
            StorageRootMissingError: the root is missing and may not be created,
                or creating it failed.
        """
        if self.root_exists():
            return
        if not self.may_create_root:
            raise StorageRootMissingError(self.url)
        anchor = backends.root_anchor(self.fs.protocol, self.root)
        try:
            with contextlib.suppress(FileExistsError):
                self.fs.mkdir(anchor, create_parents=True)
        except Exception as e:
            raise StorageRootMissingError(
                self.url, f"creating it failed: {type(e).__name__}: {e}"
            ) from e
        with contextlib.suppress(Exception):
            self.fs.invalidate_cache()
        if not self.root_exists():
            raise StorageRootMissingError(self.url, "creating it did not take effect")

    def native_md5(self, path: str) -> str | None:
        """Return the backend's own md5 for ``path`` (hex), or None if it has none.

        Only an indexing shortcut: see :func:`heliopuddle.storage.backends.native_md5`.
        """
        return backends.native_md5(self.fs.info(self.full_path(path)))
