"""Local file operations that never follow a symbolic link below the root (STO-15).

Checking a path for links and then using it leaves a window in which a
directory on the path can be swapped for a link to somewhere outside the
storage location. These functions close it: they open each directory below
the root relative to the one before, refusing links (``O_NOFOLLOW``), and act
on the last component relative to the final directory (``openat``,
``unlinkat``, ``renameat``), so the file used is always the one inside the
root. The root itself may be a link (an operator's choice).
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import stat
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import BinaryIO, cast

from heliopuddle.storage.paths import SymlinkError

__all__ = ["SUPPORTED", "open_below", "rename_below", "unlink_below"]

SUPPORTED = (
    hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
    and {os.open, os.stat, os.unlink, os.mkdir, os.rename} <= os.supports_dir_fd
)
"""Whether this platform can open and change files relative to a directory (not Windows)."""

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIRECTORY = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _CLOEXEC
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _refused(relative: str, reason: str = "goes through a symbolic link") -> SymlinkError:
    return SymlinkError(f"path {reason}: {relative!r}")


def _is_link(name: str, dir_fd: int) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except FileNotFoundError:
        return False


@contextlib.contextmanager
def _parent(root: str, relative: str, *, create: bool = False) -> Iterator[tuple[int, str]]:
    """The directory fd of ``relative``'s parent, walked without following links, and its name.

    Args:
        root: the local root directory.
        relative: a validated relative path below it.
        create: create missing directories on the way (for a write).

    Raises:
        SymlinkError: a directory on the way is a symbolic link.
        FileNotFoundError: one is missing (and ``create`` is false).
    """
    *directories, name = PurePosixPath(relative).parts
    fd = os.open(root, _DIRECTORY)
    try:
        for part in directories:
            try:
                child = os.open(part, _DIRECTORY | _NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o777, dir_fd=fd)
                child = os.open(part, _DIRECTORY | _NOFOLLOW, dir_fd=fd)
            except OSError:
                if _is_link(part, fd):
                    raise _refused(relative) from None
                raise
            os.close(fd)
            fd = child
        yield fd, name
    finally:
        os.close(fd)


def open_below(root: str, relative: str, *, write: bool = False) -> BinaryIO:
    """Open the regular file ``relative`` below ``root`` for binary reading or writing.

    A write creates the file (and missing directories) or truncates it.
    Nothing below ``root`` is followed, and anything but a regular file (a
    FIFO, socket or device) is refused without blocking.

    Raises:
        SymlinkError: a component is a symbolic link, or the file is not a regular file.
        FileNotFoundError: (reading) the file or a directory on its path is missing.
    """
    flags = (os.O_WRONLY | os.O_CREAT | os.O_TRUNC) if write else os.O_RDONLY
    flags |= _NOFOLLOW | os.O_NONBLOCK | _CLOEXEC
    with _parent(root, relative, create=write) as (dir_fd, name):
        try:
            fd = os.open(name, flags, 0o666, dir_fd=dir_fd)
        except OSError:
            if _is_link(name, dir_fd):
                raise _refused(relative) from None
            if write and stat.S_ISFIFO(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
                raise _refused(relative, "is not a regular file") from None
            raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _refused(relative, "is not a regular file")
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
    except BaseException:
        os.close(fd)
        raise
    return cast(BinaryIO, os.fdopen(fd, "wb" if write else "rb"))


def unlink_below(root: str, relative: str) -> None:
    """Remove the file ``relative`` below the local directory ``root``, following no links.

    Raises:
        SymlinkError: a component of ``relative`` is a symbolic link.
        FileNotFoundError: the file or a directory on its path is missing.
    """
    with _parent(root, relative) as (fd, name):
        if _is_link(name, fd):
            raise _refused(relative)
        # unlinkat never follows the last component: a link swapped in now is
        # removed itself, never its target.
        os.unlink(name, dir_fd=fd)


def rename_below(root: str, source: str, destination: str) -> None:
    """Rename ``source`` to ``destination`` (both below ``root``), following no links.

    An existing destination file is replaced, as ``fs.mv`` does locally.

    Raises:
        SymlinkError: a component of either path is a symbolic link.
        FileNotFoundError: the source or a directory on either path is missing.
    """
    with (
        _parent(root, source) as (src_fd, src_name),
        _parent(root, destination, create=True) as (dst_fd, dst_name),
    ):
        if _is_link(src_name, src_fd) or _is_link(dst_name, dst_fd):
            raise _refused(source if _is_link(src_name, src_fd) else destination)
        # renameat never follows either last component.
        os.rename(src_name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
