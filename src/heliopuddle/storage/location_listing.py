"""Listing a :class:`~heliopuddle.storage.location.StorageLocation`, in an order one can resume.

Split out of :mod:`heliopuddle.storage.location`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from typing import Any

import fsspec

from heliopuddle.storage import backends
from heliopuddle.storage.path_settings import PathSettings
from heliopuddle.storage.paths import ListEntry

__all__ = ["ListingMixin", "listing_order"]

logger = logging.getLogger(__name__)

Failed = Callable[[str, Exception], None]
Position = tuple[tuple[int, str], ...]


def listing_order(path: str) -> Position:
    """Sort key of the order :meth:`StorageLocation.list_files` visits files in.

    The files of a directory come before its subdirectories, each by name.
    """
    *directories, name = path.split("/")
    return (*((1, part) for part in directories), (0, name))


def _wholly_before(directory: str, resume: Position | None) -> bool:
    """Whether every file below ``directory`` comes before the ``resume`` position."""
    if resume is None:
        return False
    key = tuple((1, part) for part in directory.split("/"))
    return key < resume[: len(key)]


def _not_text(path: str) -> ValueError | None:
    """The error for a name that is not valid text (bytes that are not UTF-8), or None."""
    try:
        path.encode()
    except UnicodeEncodeError:
        return ValueError("the name is not valid UTF-8, so it cannot be recorded; rename it")
    return None


class ListingMixin:
    """The listing half of a storage location (see ``StorageLocation``)."""

    fs: fsspec.AbstractFileSystem
    root: str
    paths: PathSettings
    project_subfolder: str

    def dir_path(self, directory: str) -> str | None:  # pragma: no cover - StorageLocation's
        raise NotImplementedError

    def require_root(self) -> None:  # pragma: no cover - StorageLocation's
        raise NotImplementedError

    def list_files(
        self,
        prefix: str = "",
        *,
        after: str = "",
        on_error: Callable[[str, Exception], None] | None = None,
        on_folder: Callable[[str], None] | None = None,
    ) -> Iterator[ListEntry]:
        """Yield every file under ``prefix`` (recursively), with size, mtime and native md5.

        ``prefix`` is a relative directory *project* path (``""`` for the whole
        storage location); with a ``project_subfolder``, listed paths are project
        paths too, and a ``prefix`` outside it yields nothing. A prefix that
        does not exist yields nothing, but a missing root is an error: its
        files are not gone, it is probably not mounted. Directories and directory marker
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
            on_error: called with the project path of a directory that cannot
                be listed, or of an entry that cannot be used (its name is not
                valid text, or its time not a time), and the error; the listing
                goes on without it. None (the default) raises the error. An
                error on the root itself is always raised.
            on_folder: called before a directory is listed with its project path
                and a final ``/``, which works as ``after`` to continue there.
                Not called for the root and for what ``after`` has passed.

        Raises:
            StorageRootMissingError: the root does not exist.
        """
        resume = listing_order(after) if after else None
        base = self.dir_path(prefix)
        if base is None:
            return  # the prefix is outside this storage location's project_subfolder

        def failed(path: str, error: Exception) -> None:
            if on_error is None:
                raise error
            on_error(path.encode("utf-8", "backslashreplace").decode(), error)

        pending = [self._strip(base)]
        while pending:
            path = pending.pop()
            files: list[tuple[str, dict[str, Any]]] = []
            subdirs: list[str] = []
            if on_folder is not None:
                self._tell_folder(path, resume, on_folder)
            for info in self._list_dir(path, failed):
                if backends.is_special_entry(self.fs, info):
                    continue  # a link may point outside the root; FIFOs etc. are not files
                name = self._strip(str(info.get("name", "")))
                if info.get("type") != "directory":
                    files.append((name, info))
                elif name and name != path and self._descend(name, resume, failed):
                    subdirs.append(name)
            for entry in self._entries(files, failed):
                if resume is None or listing_order(entry.path) > resume:
                    yield entry
            pending.extend(sorted(subdirs, reverse=True))  # popped in name order

    def _tell_folder(
        self, path: str, resume: Position | None, on_folder: Callable[[str], None]
    ) -> None:
        """Say that the store directory ``path`` is next, unless it is where the listing began."""
        position = self._project_path(path) + "/"
        if path != self._strip(self.root) and (resume is None or listing_order(position) > resume):
            on_folder(position)

    def _entries(
        self, files: list[tuple[str, dict[str, Any]]], failed: Failed
    ) -> Iterator[ListEntry]:
        """The files of one directory, in name order; those that cannot be used have ``failed``."""
        for name, info in sorted(files, key=lambda f: f[0]):
            try:
                entry = self._list_entry(info)
            except Exception as error:
                failed(self._project_path(name), error)
                continue
            if entry is not None:
                yield entry

    def _list_dir(self, path: str, failed: Failed) -> list[dict[str, Any]]:
        """The entries of the store directory ``path``; none if it vanished or ``failed``."""
        is_root = path == self._strip(self.root)
        try:
            return backends.list_dir(self.fs, path)
        except FileNotFoundError:
            if is_root:
                self.require_root()
        except Exception as error:
            if is_root:
                raise
            failed(self._project_path(path), error)
        return []

    def _descend(self, name: str, resume: Position | None, failed: Failed) -> bool:
        """Whether to list the store directory ``name``."""
        if not self._may_descend(name):
            return False
        directory = self._project_path(name)
        if (error := _not_text(directory)) is not None:
            failed(directory, error)
            return False
        return not _wholly_before(directory, resume)

    @property
    def _root_prefix(self) -> str:
        return self.root.rstrip("/") + "/" if self.root != "/" else "/"

    def _may_descend(self, directory: str) -> bool:
        """Whether the store directory ``directory`` can hold a selected project path."""
        if not self.paths.has_patterns:
            return True
        if not (directory + "/").startswith(self._root_prefix):
            return True  # not below the root: _list_entry decides
        return self.paths.may_contain(self._project_path(directory))

    def _project_path(self, directory: str) -> str:
        """The project path of the store directory ``directory`` (itself, if outside the root)."""
        root = self._root_prefix
        probe = directory + "/"
        if not probe.startswith(root):
            return directory
        rel = probe[len(root) : -1]
        return f"{self.project_subfolder}/{rel}" if self.project_subfolder else rel

    def _strip(self, name: str) -> str:
        stripped = str(self.fs._strip_protocol(name))  # pyright: ignore[reportPrivateUsage]
        return stripped.rstrip("/") or stripped

    def _list_entry(self, info: dict[str, Any]) -> ListEntry | None:
        root = self._root_prefix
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
        path = f"{self.project_subfolder}/{rel}" if self.project_subfolder else rel
        if (error := _not_text(path)) is not None:
            if not self.paths.selects(path):
                return None
            raise error
        return ListEntry(
            path=path,
            size=int(info.get("size") or 0),
            mtime=backends.info_mtime(info),
            md5=backends.native_md5(info),
        )
