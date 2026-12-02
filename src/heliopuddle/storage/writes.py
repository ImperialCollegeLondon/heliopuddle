"""Deferred writes: nothing is published before the write is finished.

Generic fsspec only (``AbstractBufferedFile``, the object-store writers); see
:mod:`heliopuddle.storage.backends`, which re-exports these.
"""

from __future__ import annotations

import contextlib
from typing import IO, Any, cast

import fsspec
from fsspec.spec import AbstractBufferedFile

__all__ = ["abort_write", "begin_write", "finish_write", "is_deferred"]


def begin_write(fs: fsspec.AbstractFileSystem, full_path: str) -> IO[bytes]:
    """Open ``full_path`` for writing so that nothing is published before :func:`finish_write`.

    A buffered writer (``AbstractBufferedFile``: the object-store writers) has
    its ``autocommit`` turned off before any byte is written, so the object
    appears only when :func:`finish_write` commits it. Any other file object
    (local, memory and file-share backends) writes in place at ``full_path``; it is not
    opened with ``autocommit=False`` because those backends would then write
    to a temporary name of their own choosing, outside hp's ``.hp-tmp``
    convention.

    Args:
        fs: the filesystem.
        full_path: the filesystem path to write.

    Returns:
        The open binary file object.
    """
    fobj = fs.open(full_path, "wb")
    if isinstance(fobj, AbstractBufferedFile):
        fobj.autocommit = False
    return cast(IO[bytes], fobj)


def is_deferred(fobj: IO[bytes]) -> bool:
    """True if ``fobj`` publishes nothing until :func:`finish_write` (see :func:`begin_write`)."""
    return isinstance(fobj, AbstractBufferedFile) and not fobj.autocommit


def finish_write(fobj: IO[bytes]) -> None:
    """Close ``fobj`` and commit it if its commit was deferred by :func:`begin_write`.

    Raises:
        Exception: whatever the backend raises while flushing or committing;
            the caller then calls :func:`abort_write`.
    """
    deferred = is_deferred(fobj)
    fobj.close()
    if deferred:
        cast(AbstractBufferedFile, fobj).commit()


def abort_write(fobj: IO[bytes]) -> None:
    """Abandon a write whose source or commit failed, without publishing it. Never raises.

    For a buffered writer: ``discard()`` (aborts a multipart or resumable
    upload where the backend has one), then the file object is marked closed
    and its buffer dropped, so neither ``close()`` nor its finaliser can
    commit. Blocks staged by a backend without a ``discard`` are never
    committed and expire on the service side. Any other file object is
    closed to release its handle; the partial file it wrote in place is the
    caller's to remove.

    Args:
        fobj: the file object returned by :func:`begin_write`.
    """
    if isinstance(fobj, AbstractBufferedFile):
        buffered: Any = fobj
        with contextlib.suppress(Exception):
            buffered.discard()
        # Disarm: close() and __del__ commit only a file that is not closed.
        buffered.closed = True
        buffered.buffer = None
        return
    with contextlib.suppress(Exception):
        fobj.close()
