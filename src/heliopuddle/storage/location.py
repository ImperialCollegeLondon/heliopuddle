"""An fsspec-backed storage location. See docs/design/storage.md.

This module uses only the generic fsspec filesystem API. Anything that differs
per backend is in :mod:`heliopuddle.storage.backends`.
"""

from __future__ import annotations

import contextlib
import logging
import posixpath
from collections.abc import Callable, Iterator, Mapping
from typing import Any, BinaryIO

import fsspec
from fsspec.core import url_to_fs

from heliopuddle.storage import backends, nofollow
from heliopuddle.storage.hashing import md5_stream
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
    "normalise_project_subfolder",
    "parse_temp_path",
    "staging_path",
]


def listing_order(path: str) -> tuple[tuple[int, str], ...]:
    """Sort key of the order :meth:`StorageLocation.list_files` visits files in.

    The files of a directory come before its subdirectories, each by name.
    """
    *directories, name = path.split("/")
    return (*((1, part) for part in directories), (0, name))


def _wholly_before(directory: str, resume: tuple[tuple[int, str], ...] | None) -> bool:
    """Whether every file below ``directory`` comes before the ``resume`` position."""
    if resume is None:
        return False
    key = tuple((1, part) for part in directory.split("/"))
    return key < resume[: len(key)]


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


class StorageLocation(WritesMixin):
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

        Raises:
            FileNotFoundError: if it does not exist.
            SymlinkError: ``path`` is, or lies below, a symbolic link (STO-15).
        """
        self.refuse_symlink(path)
        info = self.fs.info(self.full_path(path))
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

    def check_root(self) -> None:
        """List the root, past any cache, to see whether the store answers.

        Raises:
            Exception: whatever the backend raises when it does not.
        """
        self.fs.invalidate_cache()
        backends.list_dir(self.fs, self._strip(self.root))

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

    def list_files(
        self,
        prefix: str = "",
        *,
        after: str = "",
        on_error: Callable[[str, Exception], None] | None = None,
    ) -> Iterator[ListEntry]:
        """Yield every file under ``prefix`` (recursively), with size, mtime and native md5.

        ``prefix`` is a relative directory *project* path (``""`` for the whole
        storage location); with a ``project_subfolder``, listed paths are project
        paths too, and a ``prefix`` outside it yields nothing. A prefix that
        does not exist yields nothing. Directories and directory marker
        objects are not yielded.

        The listing streams directory by directory, like ``fs.walk`` with
        ``detail=True`` (one ``fs.ls(detail=True)`` per directory): only the
        directories still to visit are held in memory and the whole tree is
        never built or sorted (SVC-17). Each directory's files, then its
        subdirectories, are visited in name order, so the order is
        deterministic. A directory that vanishes during the listing is
        skipped; any other listing error is raised, so an incomplete listing
        is never mistaken for removed files (``fs.walk`` itself silently
        omits subdirectories it fails to list, so it is not used). Links,
        FIFOs, sockets and devices are skipped on every backend (STO-15).

        A subdirectory whose project folder cannot hold a selected path
        (``paths.may_contain``: an exclude covers it, or no include reaches
        below it) is not descended into. Files are still yielded whether or
        not they are selected; the index filters and counts them.

        Args:
            prefix: the directory to list.
            after: continue an earlier listing: yield only the files that come
                later than this path (:func:`listing_order`; it need not
                exist any more). Directories that lie wholly before it are
                not listed again.
            on_error: called with the project path of a subdirectory that
                cannot be listed, and the error; the listing goes on without
                it. None (the default) raises the error. An error on
                ``prefix`` itself is always raised.
        """
        resume = listing_order(after) if after else None
        base = self.dir_path(prefix)
        if base is None:
            return  # the prefix is outside this storage location's project_subfolder
        root = self.root.rstrip("/") + "/" if self.root != "/" else "/"
        top = self._strip(base)
        pending = [top]
        while pending:
            path = pending.pop()
            try:
                listing = backends.list_dir(self.fs, path)
            except FileNotFoundError:
                continue
            except Exception as error:
                if on_error is None or path == top:
                    raise
                on_error(self._project_path(root, path), error)
                continue
            files: list[tuple[str, dict[str, Any]]] = []
            subdirs: list[str] = []
            for info in listing:
                if backends.is_special_entry(self.fs, info):
                    continue  # a link may point outside the root; FIFOs etc. are not files
                name = self._strip(str(info.get("name", "")))
                if info.get("type") == "directory":
                    if (
                        name
                        and name != path
                        and self._may_descend(root, name)
                        and not _wholly_before(self._project_path(root, name), resume)
                    ):
                        subdirs.append(name)
                else:
                    files.append((name, info))
            for _name, info in sorted(files, key=lambda f: f[0]):
                entry = self._list_entry(root, info)
                if entry is not None and (resume is None or listing_order(entry.path) > resume):
                    yield entry
            pending.extend(sorted(subdirs, reverse=True))  # popped in name order

    def _may_descend(self, root: str, directory: str) -> bool:
        """Whether the store directory ``directory`` can hold a selected project path."""
        if not self.paths.has_patterns:
            return True
        if not (directory + "/").startswith(root):
            return True  # not below the root: _list_entry decides
        return self.paths.may_contain(self._project_path(root, directory))

    def _project_path(self, root: str, directory: str) -> str:
        """The project path of the store directory ``directory`` (itself, if outside the root)."""
        probe = directory + "/"
        if not probe.startswith(root):
            return directory
        rel = probe[len(root) : -1]
        return f"{self.project_subfolder}/{rel}" if self.project_subfolder else rel

    def _strip(self, name: str) -> str:
        stripped = str(self.fs._strip_protocol(name))  # pyright: ignore[reportPrivateUsage]
        return stripped.rstrip("/") or stripped

    def _list_entry(self, root: str, info: dict[str, Any]) -> ListEntry | None:
        name = str(info.get("name", ""))
        if info.get("type") == "directory" or not name or name.endswith("/"):
            return None
        stripped = str(self.fs._strip_protocol(name))  # pyright: ignore[reportPrivateUsage]
        if not stripped.startswith(root):
            # Not addressable as a path below the root: never guess one.
            logger.warning("skipping listed object outside the root %r: %r", self.root, stripped)
            return None
        rel = stripped[len(root) :]
        if not rel:
            return None
        return ListEntry(
            path=f"{self.project_subfolder}/{rel}" if self.project_subfolder else rel,
            size=int(info.get("size") or 0),
            mtime=backends.info_mtime(info),
            md5=backends.native_md5(info),
        )

    def native_md5(self, path: str) -> str | None:
        """Return the backend's own md5 for ``path`` (hex), or None if it has none.

        Only an indexing shortcut: see :func:`heliopuddle.storage.backends.native_md5`.
        """
        return backends.native_md5(self.fs.info(self.full_path(path)))
