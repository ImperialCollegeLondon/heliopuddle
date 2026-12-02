"""Which physical object a storage path names, for same-object checks (no I/O).

Two storage locations may reach one store through different fsspec instances
(other options such as ``auto_mkdir`` or credentials), so fsspec instance
equality does not say whether two paths are one object. Here a path is keyed
by its filesystem class, the options that pick the store
(:func:`heliopuddle.storage.backends.endpoint`) and its normalised path. Uses
only the generic fsspec API.
"""

from __future__ import annotations

import posixpath
from collections.abc import Mapping
from typing import Any

import fsspec
from fsspec.core import split_protocol

from heliopuddle.storage import backends

#: (filesystem class, endpoint, normalised path) of a storage path.
ObjectKey = tuple[type, tuple[str, ...], str]


def _normalise(path: str) -> str:
    return posixpath.normpath(path) if path else path


def object_key(fs: fsspec.AbstractFileSystem, path: str) -> ObjectKey:
    """The key of ``path`` (a full filesystem path) on ``fs``."""
    stripped = str(fs._strip_protocol(path))  # pyright: ignore[reportPrivateUsage]
    return (
        type(fs),
        backends.endpoint(tuple(fs.storage_args), fs.storage_options),
        _normalise(stripped),
    )


def same_object(
    fs_a: fsspec.AbstractFileSystem, path_a: str, fs_b: fsspec.AbstractFileSystem, path_b: str
) -> bool:
    """Whether two full filesystem paths name the same stored object."""
    return object_key(fs_a, path_a) == object_key(fs_b, path_b)


def root_key(url: str, storage_options: Mapping[str, Any]) -> ObjectKey | None:
    """The key of a storage location's root URL, without creating a filesystem.

    Args:
        url: a literal root URL (no placeholders).
        storage_options: the storage location's options.

    Returns:
        The key, or None when the protocol is unknown or its backend is not
        installed (nothing can be said).
    """
    protocol, _ = split_protocol(url)
    try:
        cls = fsspec.get_filesystem_class(protocol or backends.DEFAULT_PROTOCOL)
    except (ImportError, ValueError):
        return None
    options = {**cls._get_kwargs_from_urls(url), **storage_options}  # pyright: ignore[reportPrivateUsage]
    path = _normalise(str(cls._strip_protocol(url)))  # pyright: ignore[reportPrivateUsage]
    return cls, backends.endpoint((), options), path


def contains(outer: ObjectKey, inner: ObjectKey) -> bool:
    """Whether the root ``inner`` is ``outer`` itself or lies below it in the same store."""
    if outer[:2] != inner[:2]:
        return False
    base = outer[2].rstrip("/")
    return inner[2] == outer[2] or inner[2].startswith(base + "/")
