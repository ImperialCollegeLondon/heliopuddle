"""Run a binary-format preview (CDF, Parquet) in a child process with limits.

CDF and Parquet readers decompress inside native code: cdflib inflates a
compressed CDF's whole body in memory, and Arrow a whole Parquet page, before
anything is cut to the preview's 100 rows. A file of a few kilobytes can
therefore expand to gigabytes. So these readers run in a child process whose
address space may grow by at most ``memory`` bytes beyond what it uses once
its libraries are loaded (``RLIMIT_AS``, where the OS supports it), which is
killed after ``timeout`` seconds, and of which at most :data:`MAX_CONCURRENT`
run at once. A preview over either limit is reported as ``too_large``; the
server process itself never holds the decompressed data.

Children are forked from a ``forkserver`` that has already imported the
readers (``spawn`` where there is no fork), so each preview costs a fork, not
an interpreter start, and never forks the multi-threaded server itself.
"""

from __future__ import annotations

import functools
import logging
import multiprocessing as mp
import os
import sys
import threading
from multiprocessing.connection import Connection
from typing import Any, Literal

from heliopuddle.preview.cells import Content

logger = logging.getLogger(__name__)

MAX_CONCURRENT = 2
"""Binary previews running at once; others wait their turn."""

Reader = Literal["cdf", "parquet"]

_PRELOAD = ["heliopuddle.preview.cdf", "heliopuddle.preview.parquet"]
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)
_context_lock = threading.Lock()
_context: Any = None


def _mp_context() -> Any:
    """The process context: a forkserver with the readers preloaded, else spawn."""
    global _context
    with _context_lock:
        if _context is None:
            if "forkserver" in mp.get_all_start_methods():
                _context = mp.get_context("forkserver")
                _context.set_forkserver_preload(_PRELOAD)
            else:  # pragma: no cover - Windows
                _context = mp.get_context("spawn")
        return _context


def _address_space() -> int | None:
    """This process's virtual size in bytes (Linux), or None where unknown."""
    try:
        with open("/proc/self/statm") as statm:
            pages = int(statm.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return pages * os.sysconf("SC_PAGE_SIZE")


@functools.cache
def _warn_if_unlimited() -> None:
    """Say once when the memory cap cannot be applied here (only the timeout then bounds)."""
    if sys.platform != "linux" or _address_space() is None:
        logger.warning(
            "Preview memory is not limited on this system (HELIOPUDDLE_PREVIEW_MEMORY needs "
            "Linux and /proc/self/statm); only HELIOPUDDLE_PREVIEW_TIMEOUT bounds a preview"
        )


def _limit_memory(memory: int) -> None:
    """Cap this process's address space at its current size plus ``memory``."""
    if sys.platform != "linux":  # RLIMIT_AS is not enforced elsewhere
        return
    import resource

    current = _address_space()
    if current is not None:
        cap = current + memory
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))


def _child(conn: Connection, reader: Reader, path: str, memory: int, root: str | None) -> None:
    """Child process: open the file, apply the limit, read the preview, send it back.

    With ``root``, the file is opened below it without following links and the
    reader gets ``/dev/fd/N``, so a link swapped in after the server's check
    cannot point it elsewhere (STO-15).
    """
    try:
        if reader == "cdf":
            from heliopuddle.preview.cdf import preview_cdf as run
        else:
            from heliopuddle.preview.parquet import preview_parquet_path as run
        if root is not None:
            from heliopuddle.storage.nofollow import open_below

            opened = open_below(root, os.path.relpath(path, root))  # kept open while reading
            path = f"/dev/fd/{opened.fileno()}"
        _limit_memory(memory)
        conn.send(("ok", run(path)))
    except MemoryError:
        conn.send(("memory", None))
    except BaseException as error:  # reported to the parent as a parse failure
        if type(error).__name__ in ("ArrowMemoryError", "OutOfMemoryError"):
            conn.send(("memory", None))
        else:
            conn.send(("error", (type(error).__name__, str(error))))
    finally:
        conn.close()


class PreviewFailed(Exception):
    """The reader raised; ``name`` and ``text`` describe its error."""

    def __init__(self, name: str, text: str) -> None:
        super().__init__(text)
        self.name = name
        self.text = text


def too_large(reason: str) -> Content:
    """The ``too_large`` content for a preview stopped by a limit."""
    return Content(kind="too_large", message=f"This file is too large to preview: {reason}.")


BUSY = "Too many previews are being made; try again shortly."
"""The message of a preview refused because every slot stayed busy (never cached)."""


def is_transient(content_kind: str, message: str | None) -> bool:
    """Whether a preview result says only that it could not be made now (do not cache it)."""
    return content_kind == "too_large" and (
        message == BUSY or "took longer than" in (message or "")
    )


def run_sandboxed(
    reader: Reader, path: str, *, memory: int, timeout: float, root: str | None = None
) -> Content:
    """Read a CDF or Parquet preview of a local file in a limited child process.

    Args:
        reader: which reader to run.
        path: a local path of the file.
        memory: bytes the child may allocate beyond its own baseline.
        timeout: seconds before the child is killed; also the longest wait for
            a free slot (then :data:`BUSY`), so waiting requests cannot hold
            every server thread.
        root: the storage root ``path`` lies below; the child opens it without
            following links (STO-15).

    Returns:
        The preview content, or ``too_large`` content when a limit stopped it.

    Raises:
        PreviewFailed: the reader raised (the file is not of that format).
    """
    _warn_if_unlimited()
    if not _slots.acquire(timeout=timeout):
        return Content(kind="too_large", message=BUSY)
    try:
        return _run(reader, path, memory, timeout, root)
    finally:
        _slots.release()


def _run(reader: Reader, path: str, memory: int, timeout: float, root: str | None) -> Content:
    """Run one sandboxed read; the caller holds a slot."""
    ctx = _mp_context()
    parent, child = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_child, args=(child, reader, path, memory, root), daemon=True)
    process.start()
    child.close()
    try:
        if not parent.poll(timeout):
            return too_large(f"reading it took longer than {timeout:g} s")
        try:
            status, value = parent.recv()
        except EOFError:  # the child died without answering (killed for memory)
            return too_large("reading it needed more memory than previews may use")
    finally:
        parent.close()
        if process.is_alive():
            process.kill()
        process.join()
    if status == "ok":
        return value
    if status == "memory":
        return too_large("reading it needed more memory than previews may use")
    name, text = value
    raise PreviewFailed(name, text)
