"""Run one function on a local file in a child process with limits.

Readers of binary formats decompress inside native code: a file of a few
kilobytes can expand to gigabytes, and a broken one can crash the process. So
they run in a child process whose address space may grow by at most
``memory`` bytes beyond what it uses once its libraries are loaded
(``RLIMIT_AS``, where the OS supports it) and which is killed after
``timeout`` seconds.

Children are forked from a ``forkserver`` that has already imported the
readers (``spawn`` where there is no fork), so each costs a fork, not an
interpreter start, and never forks a multi-threaded server.
"""

from __future__ import annotations

import errno
import functools
import importlib
import logging
import multiprocessing as mp
import os
import sys
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from multiprocessing.connection import Connection
from typing import Any, Literal

logger = logging.getLogger(__name__)

_context_lock = threading.Lock()
_context: Any = None


@dataclass(frozen=True)
class Limits:
    """What a child may use.

    Attributes:
        memory: bytes it may allocate beyond its own baseline.
        timeout: seconds before it is killed.
        background: True runs it at the lowest CPU priority.
    """

    memory: int
    timeout: float
    background: bool = False


class LimitExceeded(Exception):
    """The child was stopped: it took too long or needed too much memory."""

    def __init__(self, limit: Literal["memory", "time"]) -> None:
        super().__init__(limit)
        self.limit: Literal["memory", "time"] = limit


class ChildFailed(Exception):
    """The function raised; ``name`` and ``text`` describe its error."""

    def __init__(self, name: str, text: str) -> None:
        super().__init__(text)
        self.name = name
        self.text = text


def _mp_context(preload: Sequence[str]) -> Any:
    """The process context: a forkserver with ``preload`` imported (by its first user), or spawn."""
    global _context
    with _context_lock:
        if _context is None:
            if "forkserver" in mp.get_all_start_methods():
                _context = mp.get_context("forkserver")
                _context.set_forkserver_preload([*preload, *_main_module()])
            else:  # pragma: no cover - Windows
                _context = mp.get_context("spawn")
        return _context


def _main_module() -> list[str]:
    """The module this process was started with (``python -m``), if any.

    Every child runs it again, as multiprocessing does. In a flow run that is Prefect's engine:
    importing it once for all children saves each most of a second.
    """
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    return [] if spec is None or spec.name.endswith("__main__") else [spec.name]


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
            "The memory for reading files is not limited on this system (it needs Linux and "
            "/proc/self/statm); only the time is"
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


def _child(
    conn: Connection,
    target: str,
    path: str,
    root: str | None,
    args: tuple[Any, ...],
    limits: Limits,
    temporary: str,
) -> None:
    """Child process: open the file, apply the limits, call the function, send the result back.

    With ``root``, the file is opened below it without following links and the
    function gets ``/dev/fd/N``, so a link swapped in after the server's check
    cannot point it elsewhere (STO-15).
    """
    try:
        if limits.background and hasattr(os, "nice"):
            os.nice(19)
        # Libraries unpack files here; the parent removes it even if this process is killed.
        tempfile.tempdir = temporary
        module, _, name = target.partition(":")
        function = getattr(importlib.import_module(module), name)
        if root is not None:
            from heliopuddle.storage.nofollow import open_below

            opened = open_below(root, os.path.relpath(path, root))  # kept open while reading
            path = f"/dev/fd/{opened.fileno()}"
        _limit_memory(limits.memory)
        conn.send(("ok", function(path, *args)))
    except MemoryError:
        conn.send(("memory", None))
    except BaseException as error:  # reported to the parent
        if _is_out_of_memory(error):
            conn.send(("memory", None))
        else:
            conn.send(("error", (type(error).__name__, str(error))))
    finally:
        conn.close()


def _is_out_of_memory(error: BaseException) -> bool:
    return (
        type(error).__name__ in ("ArrowMemoryError", "OutOfMemoryError", "_ArrayMemoryError")
        or getattr(error, "errno", None) == errno.ENOMEM
        or "can't start new thread" in str(error)
    )


def run_limited(
    target: str,
    path: str,
    *args: Any,
    limits: Limits,
    root: str | None = None,
    preload: Sequence[str] = (),
) -> Any:
    """Call ``target(path, *args)`` in a limited child process and return its result.

    Args:
        target: ``module:function``; the function and its result must pickle.
        path: a local path of the file.
        *args: further arguments of the function.
        limits: what the child may use.
        root: the storage root ``path`` lies below; the child opens it without
            following links (STO-15).
        preload: modules the first caller in this process has imported once
            for every child.

    Raises:
        LimitExceeded: a limit stopped it.
        ChildFailed: the function raised.
    """
    _warn_if_unlimited()
    ctx = _mp_context(preload)
    with tempfile.TemporaryDirectory(prefix="hp-child-", ignore_cleanup_errors=True) as temporary:
        status, value = _answer(ctx, (target, path, root, args, limits, temporary), limits)
    if status == "ok":
        return value
    if status == "memory":
        raise LimitExceeded("memory")
    raise ChildFailed(*value)


def _answer(ctx: Any, arguments: tuple[Any, ...], limits: Limits) -> tuple[str, Any]:
    """Run the child and return what it sent."""
    parent, child = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_child, args=(child, *arguments), daemon=True)
    process.start()
    child.close()
    try:
        if not parent.poll(limits.timeout):
            raise LimitExceeded("time")
        try:
            return parent.recv()
        except EOFError:  # the child died without answering (killed for memory)
            raise LimitExceeded("memory") from None
    finally:
        parent.close()
        if process.is_alive():
            process.kill()
        process.join()
