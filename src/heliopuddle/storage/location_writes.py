"""Writes, moves and removals of a :class:`~heliopuddle.storage.location.StorageLocation`.

Split out of :mod:`heliopuddle.storage.location`. On a local root every one of
them works relative to directories opened without following links
(:mod:`heliopuddle.storage.nofollow`), so a link planted or swapped in below
the root never redirects them outside it (STO-15).
"""

from __future__ import annotations

import contextlib
import posixpath
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, cast

import fsspec

from heliopuddle.storage import backends, nofollow
from heliopuddle.storage.backend_errors import translate_not_found
from heliopuddle.storage.hashing import CHUNK_SIZE
from heliopuddle.storage.paths import StorageRootMissingError, staging_path

__all__ = ["WritesMixin"]


class WritesMixin:
    """The writing half of a storage location (see ``StorageLocation``)."""

    fs: fsspec.AbstractFileSystem
    root: str
    url: str

    def full_path(self, path: str) -> str:  # pragma: no cover - StorageLocation's
        raise NotImplementedError

    def refuse_symlink(self, path: str) -> None:  # pragma: no cover - StorageLocation's
        raise NotImplementedError

    def ensure_root(self) -> None:  # pragma: no cover - StorageLocation's
        raise NotImplementedError

    def exists(self, path: str) -> bool:  # pragma: no cover - StorageLocation's
        raise NotImplementedError

    def root_exists(self) -> bool:  # pragma: no cover - StorageLocation's
        raise NotImplementedError

    def write(
        self,
        path: str,
        source: BinaryIO | str | Path,
        *,
        check: Callable[[], None] | None = None,
    ) -> None:
        """Write ``source`` (a local file path or a binary stream) straight to ``path``.

        The caller names the path: the final path of a new file (under an
        upload reservation) or a staging path (:meth:`write_staged`). The root
        is checked first and created if ``create_root`` allows
        (:meth:`ensure_root`); missing parent directories below it are created.

        A failure part-way (the source raises, or flushing or committing
        fails) never publishes partial bytes where the backend defers its
        commit (the buffered object-store writers): the write is discarded
        (:func:`heliopuddle.storage.backends.abort_write`), so an existing
        object at ``path`` is left as it was. On other backends the file is
        written in place, and a partial file this call created is removed.

        Args:
            path: relative destination path.
            source: a local path or readable binary stream.
            check: optional ownership guard, called before commit and before
                removing a partial object. A refused guard never removes a
                newer owner's object.

        Raises:
            StorageRootMissingError: the root does not exist and may not be created.
            SymlinkError: ``path`` is, or lies below, a symbolic link (STO-15).
        """
        target = self.full_path(path)
        self.refuse_symlink(path)
        # Checked on every write, before makedirs, which could otherwise create it.
        self.ensure_root()
        try:
            if self._local() is None:  # a local write creates its directories itself
                with contextlib.suppress(FileExistsError):
                    self.fs.makedirs(posixpath.dirname(target), exist_ok=True)
            existed = self._exists_or_unknown(target)
            if isinstance(source, str | Path):
                with open(source, "rb") as src:
                    self._write_to(target, src, existed, check)
            else:
                self._write_to(target, source, existed, check)
        except BaseException as exc:
            if isinstance(exc, Exception) and not self._root_still_exists():
                raise StorageRootMissingError(self.url) from exc
            raise

    def _exists_or_unknown(self, target: str) -> bool:
        """``fs.exists(target)``; True when it cannot be told, so nothing is removed later."""
        try:
            return bool(self.fs.exists(target))
        except Exception:
            return True

    def _write_to(
        self,
        target: str,
        source: BinaryIO,
        existed: bool,
        check: Callable[[], None] | None = None,
    ) -> None:
        """Copy ``source`` to ``target``; on any failure abort and clean up, then re-raise.

        A local target is opened without following links (STO-15).
        """
        local = self._local()
        out = (
            nofollow.open_below(local, posixpath.relpath(target, self.root), write=True)
            if local is not None
            else backends.begin_write(self.fs, target)
        )
        deferred = backends.is_deferred(out)
        try:
            shutil.copyfileobj(source, cast(BinaryIO, out), CHUNK_SIZE)
            if check is not None:
                check()
            backends.finish_write(out)
        except BaseException:
            backends.abort_write(out)
            if not existed and not deferred:
                with contextlib.suppress(Exception):
                    if check is not None:
                        check()
                    self._remove(target)
            raise

    def write_staged(self, path: str, token: str, source: BinaryIO | str | Path) -> str:
        """Write ``source`` to the unique staging path of ``path`` for ``token`` (STO-11).

        The staging path is :func:`staging_path` (``<path>.<token>.hp-tmp``),
        so concurrent attempts never share a file. On failure only this
        attempt's staging object is removed; no other ``*.hp-tmp`` name is
        touched, and the final ``path`` is never touched at all.

        Args:
            path: the final relative path.
            token: the operation's token (unique per attempt).
            source: a local file path or a binary stream.

        Returns:
            The relative staging path written.

        Raises:
            StorageRootMissingError: the root does not exist and may not be created.
        """
        staged = staging_path(path, token)
        try:
            self.write(staged, source)
        except BaseException:
            with contextlib.suppress(Exception):
                if self.exists(staged):
                    self.rm(staged)
            raise
        return staged

    @property
    def move_replaces(self) -> bool:
        """Whether :meth:`move` replaces an existing destination on this backend.

        See :func:`heliopuddle.storage.backends.move_replaces`.
        """
        return backends.move_replaces(self.fs.protocol)

    def move(self, src: str, dst: str) -> None:
        """Move ``src`` to ``dst`` (generic ``fs.mv``) within this storage location.

        Whether an existing ``dst`` is replaced depends on the backend
        (:attr:`move_replaces`); where it is not, the move fails and ``dst``
        keeps its content.
        """
        self.refuse_symlink(src)
        self.refuse_symlink(dst)
        source, target = self.full_path(src), self.full_path(dst)
        if (local := self._local()) is not None:  # never through a link (STO-15)
            relative = posixpath.relpath
            nofollow.rename_below(local, relative(source, self.root), relative(target, self.root))
            return
        self.fs.mv(source, target)

    def _root_still_exists(self) -> bool:
        try:
            return self.root_exists()
        except Exception:
            return True  # cannot tell: report the original error

    def rm(self, path: str) -> None:
        """Delete the file ``path``, never through a symbolic link.

        On a local root the file is removed relative to its directory, opened
        component by component without following links, so a directory swapped
        for a link after the check cannot redirect the delete (STO-15).

        Raises:
            SymlinkError: ``path`` is, or lies below, a symbolic link.
            FileNotFoundError: it does not exist.
        """
        full = self.full_path(path)
        self.refuse_symlink(path)
        self._remove(full)

    def _remove(self, full: str) -> None:
        """Remove the filesystem path ``full``; locally relative to its directory (STO-15)."""
        if (local := self._local()) is not None:
            nofollow.unlink_below(local, posixpath.relpath(full, self.root))
            return
        with translate_not_found():
            self.fs.rm(full)

    def _local(self) -> str | None:
        """The local root, when files can be used below it without following links."""
        return backends.local_path(self.fs, self.root) if nofollow.SUPPORTED else None
