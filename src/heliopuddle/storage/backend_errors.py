"""Errors of particular backends that mean the same as a built-in one.

Part of what :mod:`heliopuddle.storage.backends` knows.
"""

from __future__ import annotations

import errno
from collections.abc import Iterator
from contextlib import contextmanager

_NT_NOT_FOUND = frozenset({0xC000000F, 0xC0000034, 0xC000003A, 0xC0000225})
"""NTSTATUS codes for a file or folder that is not there (smbclient's ``ntstatus``)."""


@contextmanager
def translate_not_found() -> Iterator[None]:
    """Raise ``FileNotFoundError`` for a backend's own way to say so.

    smbclient raises an ``OSError`` that is not a ``FileNotFoundError``. A
    missing share or server is something else and passes unchanged.
    """
    try:
        yield
    except FileNotFoundError:
        raise
    except OSError as error:
        if error.errno == errno.ENOENT or getattr(error, "ntstatus", None) in _NT_NOT_FOUND:
            raise FileNotFoundError(errno.ENOENT, str(error)) from error
        raise
