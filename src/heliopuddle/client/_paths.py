"""The client-side check of a storage location's ``paths`` before a write (CLI-19).

Shared by the client and the test fake. Pure: no I/O.
"""

from __future__ import annotations

from heliopuddle.client.errors import PathNotSelectedError
from heliopuddle.storage.path_settings import PathSettings


def check_selected(storage_location: str, paths: PathSettings, path: str) -> None:
    """Raise :class:`PathNotSelectedError` unless ``storage_location`` holds ``path``.

    Args:
        storage_location: the storage location's name.
        paths: its ``paths`` block (``project_subfolder``, ``include``, ``exclude``).
        path: the project path about to be written.

    Raises:
        PathNotSelectedError: ``paths`` does not select ``path``.
    """
    reason = paths.rejection(path)
    if reason is not None:
        raise PathNotSelectedError(storage_location, path, reason)
