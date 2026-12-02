"""Removing a local file without following symbolic links (STO-15).

Checking a path for links and then removing it leaves a window in which a
directory on the path can be swapped for a link to somewhere outside the
storage location. :func:`unlink_below` closes it: it opens each directory
below the root relative to the one before, refusing links (``O_NOFOLLOW``),
and removes the last component relative to the final directory, so the file
removed is always the one inside the root.
"""

from __future__ import annotations

import os
import stat
from pathlib import PurePosixPath

from heliopuddle.storage.paths import SymlinkError

__all__ = ["SUPPORTED", "unlink_below"]

SUPPORTED = (
    hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
    and {os.open, os.stat, os.unlink} <= os.supports_dir_fd
)
"""Whether this platform can open and remove relative to a directory (not Windows)."""

_DIRECTORY = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)


def _is_link(name: str, dir_fd: int) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except FileNotFoundError:
        return False


def unlink_below(root: str, relative: str) -> None:
    """Remove the file ``relative`` below the local directory ``root``, following no links.

    ``root`` itself may be a link (an operator's choice); nothing below it is
    followed.

    Args:
        root: the storage location's local root directory.
        relative: a validated relative path below it.

    Raises:
        SymlinkError: a component of ``relative`` is a symbolic link.
        FileNotFoundError: the file or a directory on its path is missing.
    """
    *directories, name = PurePosixPath(relative).parts
    fd = os.open(root, _DIRECTORY)
    try:
        for part in directories:
            try:
                child = os.open(part, _DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError:
                if _is_link(part, fd):
                    raise SymlinkError(f"path goes through a symbolic link: {relative!r}") from None
                raise
            os.close(fd)
            fd = child
        if _is_link(name, fd):
            raise SymlinkError(f"path goes through a symbolic link: {relative!r}")
        # unlinkat never follows the last component: a link swapped in now is
        # removed itself, never its target.
        os.unlink(name, dir_fd=fd)
    finally:
        os.close(fd)
