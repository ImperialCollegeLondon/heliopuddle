"""Everything hp knows about particular fsspec backends. See docs/design/storage.md.

hp stores files through the generic fsspec filesystem API (``open``, ``info``,
``find``, ``exists``, ``rm``, ``mv``, ``makedirs``), so any fsspec backend can
be a storage location. A few facts cannot be had from that API and differ per
backend; this module holds all of them, so supporting a new backend never
needs a change anywhere else (at most a line here):

1. **Which protocols are object stores** (:data:`OBJECT_STORE_PROTOCOLS`). On
   object stores directories are implicit, so only the bucket or container
   (the first path segment of the root) has to exist (:func:`root_anchor`),
   and a missing one is not created by default.
2. **How to read a backend-reported md5** from ``info`` metadata
   (:func:`native_md5`), used only as an indexing shortcut.
3. **Which ``info`` keys hold a modification time** (:func:`info_mtime`).
4. **Whether ``mv`` replaces an existing destination** (:func:`move_replaces`),
   used by the overwrite publish step.
5. **How to write so that a failed source never commits** (:func:`begin_write`,
   :func:`finish_write`, :func:`abort_write`). Buffered object-store writers
   (``fsspec.spec.AbstractBufferedFile``) only publish an object when they are
   closed, so their commit is deferred and a failed write is discarded instead
   of closed. Other file objects write in place, so the caller removes a
   partial new file.
6. **Native free space** (:func:`free_space`), including remote volume queries.
7. **Safe same-filesystem copies** (:func:`same_filesystem`), based on the
   connection identity and an implemented generic copy operation.
8. **Whether a path is a local file path** (:func:`local_path`), for readers
   that need a real file (file previews of CDF files).
9. **An md5 the backend vouches for** (:func:`verified_md5`): hp's ``rclone``
   filesystem remembers the md5 of objects it wrote and verified with the
   provider's own hash, so reading them back can be skipped.
10. **How long to wait for a busy backend** (:func:`wait_limit`): only the
    rclone backend waits (for a config's lock); the server bounds that wait
    per API request and answers ``503`` on
    :class:`~heliopuddle.storage.busy.StorageBusyError`.
11. **Which options pick the store** a path is in (:func:`endpoint`), so two
    storage locations naming one object are told apart from two stores
    (:mod:`heliopuddle.storage.identity`).

hp's own ``rclone`` filesystem (``heliopuddle/storage/rclone/``) is a backend
package like the others; it answers the free-space and verified-md5 questions
itself through the ``hp_free_space`` and ``hp_verified_md5`` methods.

No other module in ``heliopuddle`` may name a protocol, a backend package or a
backend's metadata key; ``tests/unit/test_backends.py`` scans the source tree
to enforce this.
"""

from __future__ import annotations

import base64
import binascii
import os
import shutil
import stat
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, cast
from urllib.parse import urlsplit

import fsspec
from fsspec.core import split_protocol
from fsspec.implementations.local import LocalFileSystem
from fsspec.registry import known_implementations

from heliopuddle.storage.busy import wait_limit, wait_per_call
from heliopuddle.storage.writes import abort_write, begin_write, finish_write, is_deferred

__all__ = [
    "DEFAULT_PROTOCOL",
    "NON_REPLACING_MOVE_PROTOCOLS",
    "OBJECT_STORE_PROTOCOLS",
    "abort_write",
    "begin_write",
    "endpoint",
    "finish_write",
    "free_space",
    "info_mtime",
    "is_deferred",
    "is_object_store",
    "is_special_entry",
    "list_dir",
    "local_path",
    "local_root",
    "move_replaces",
    "native_md5",
    "root_anchor",
    "same_filesystem",
    "ssh_host",
    "unsafe_path",
    "verified_md5",
    "wait_limit",
    "wait_per_call",
]

# hp's rclone:// filesystem. Also declared as an ``fsspec.specs`` entry point;
# registered here by import path (nothing is imported until it is used) so it
# resolves even in an environment installed before the entry point existed.
# Older fsspec releases already list entry points in known_implementations and
# refuse a second registration, so register only when the name is unknown.
if "rclone" not in known_implementations:
    fsspec.register_implementation(
        "rclone", "heliopuddle.storage.rclone.fs.RcloneFileSystem", clobber=False
    )


#: fsspec protocols of object stores (S3 and S3-compatible, GCS, Azure Blob and
#: ADLS, Alibaba OSS, Cloudflare R2).
OBJECT_STORE_PROTOCOLS: frozenset[str] = frozenset(
    {"s3", "s3a", "gs", "gcs", "az", "abfs", "abfss", "adl", "oss", "r2"}
)

# info keys that hold a modification time, in order of preference: generic
# ``mtime`` (local, SFTP, SMB, memory, GCS), Azure ``last_modified``, S3
# ``LastModified``, then a creation time where nothing else is reported.
_MTIME_KEYS = ("mtime", "last_modified", "LastModified", "updated", "created")

_HEX = frozenset("0123456789abcdef")


def _protocols(protocols: str | tuple[str, ...] | list[str]) -> tuple[str, ...]:
    return (protocols,) if isinstance(protocols, str) else tuple(protocols)


def is_object_store(protocols: str | tuple[str, ...] | list[str]) -> bool:
    """Return True if any of ``protocols`` (``fs.protocol``) is an object store.

    Args:
        protocols: a protocol name or a filesystem's tuple of protocol names.
    """
    return any(p.lower() in OBJECT_STORE_PROTOCOLS for p in _protocols(protocols))


SERVER_ONLY_PROTOCOLS: frozenset[str] = frozenset({"rclone"})
"""Backends only the server reaches (STO-05): never a project's first storage
location, and clients transfer through the API (``direct_access: false``)."""


FIRST_LOCATION_SERVER_ONLY = (
    "the first storage location receives uploads and cannot be an rclone storage "
    "location; list it after another storage location (STO-05)"
)
"""Why a project's first storage location cannot be :func:`server_only`."""


def server_only(url: str | None) -> bool:
    """Whether the storage location at ``url`` is reached only by the server.

    Args:
        url: the storage location URL (None for one not yet resolved).
    """
    if not url or "://" not in url:
        return False
    return url.split("://", 1)[0].lower() in SERVER_ONLY_PROTOCOLS


NON_REPLACING_MOVE_PROTOCOLS: frozenset[str] = frozenset({"smb"})
"""Backends whose rename does not replace an existing destination.

fsspec's SFTP (``sftp``/``ssh``) is not one: its ``mv`` is OpenSSH's
``posix-rename``, which replaces the destination atomically.
"""


def move_replaces(protocols: str | tuple[str, ...] | list[str]) -> bool:
    """Whether ``fs.mv(src, dst)`` replaces an existing ``dst`` on this backend.

    Object stores (a move is copy then delete), local/memory filesystems and
    fsspec's SFTP (``posix-rename@openssh.com``) replace; SMB renames fail
    when the destination exists, so the overwrite publish step backs up the
    original first (docs/design/operations.md).
    """
    return not any(p in NON_REPLACING_MOVE_PROTOCOLS for p in _protocols(protocols))


def free_space(fs: fsspec.AbstractFileSystem, path: str) -> int | None:
    """Return native bytes available to this connection, or None when unlimited.

    Local storage uses ``disk_usage`` on the nearest existing ancestor. SMB's
    volume query respects the caller's server-side quota; SFTP uses OpenSSH's
    ``statvfs`` extension and its unprivileged available-block count. Object
    stores and unknown protocols have no native limit. A supported backend's
    query failure is raised, never mistaken for unlimited space.

    Args:
        fs: the connected filesystem.
        path: a filesystem path (normally the storage location root).
    """
    own_answer = getattr(fs, "hp_free_space", None)
    if callable(own_answer):  # the rclone filesystem: operations/about, or None
        return cast(int | None, own_answer(path))
    protocols = set(_protocols(fs.protocol))
    if protocols & {"file", "local"}:
        current = Path(path).absolute()
        while True:
            try:
                return shutil.disk_usage(current).free
            except FileNotFoundError:
                if current == current.parent:
                    raise
                current = current.parent
    if "smb" in protocols:
        import smbclient

        connection: Any = fs
        share_path = path.lstrip("/\\").replace("/", "\\")
        unc = f"\\\\{connection.host}\\{share_path}"
        volume = smbclient.stat_volume(unc, port=connection.port or 445)
        return int(volume.caller_available_size)
    if protocols & {"sftp", "ssh"}:
        from paramiko.sftp import CMD_EXTENDED, CMD_EXTENDED_REPLY

        connection = fs
        kind, message = connection.ftp._request(CMD_EXTENDED, "statvfs@openssh.com", path)
        if kind != CMD_EXTENDED_REPLY or len(message.get_remainder()) < 11 * 8:
            raise OSError("invalid statvfs@openssh.com response")
        block_size, fragment_size, _blocks, _free, available = (
            message.get_int64() for _ in range(5)
        )
        return int((fragment_size or block_size) * available)
    return None


def verified_md5(fs: fsspec.AbstractFileSystem, path: str) -> str | None:
    """Return an md5 of ``path`` the filesystem vouches for without a read, else None.

    Only a filesystem with ``hp_verified_md5`` (the rclone one) has any: the
    md5 hp computed while writing an object it then verified with the
    provider's own hash (or size, per its ``verify`` setting), still matching.
    Anything else returns None and the caller reads the content.

    Args:
        fs: the connected filesystem.
        path: a filesystem path on ``fs``.
    """
    own_answer = getattr(fs, "hp_verified_md5", None)
    if not callable(own_answer):
        return None
    return cast(str | None, own_answer(path))


def local_path(fs: fsspec.AbstractFileSystem, path: str) -> str | None:
    """Return a local file path for ``path`` on ``fs``, or None when it has none.

    Only the local filesystem has one; every remote filesystem (and the
    in-memory one) returns None, so a caller that needs a real file copies the
    content first.

    Args:
        fs: the connected filesystem.
        path: a filesystem path on ``fs`` (no protocol).
    """
    if set(_protocols(fs.protocol)) & {"file", "local"}:
        return str(Path(path))
    return None


def local_root(url: str, options: Mapping[str, Any]) -> Path | None:
    """The absolute local directory of a storage root URL, or None when it is not local.

    Args:
        url: a resolved storage URL (``file://…`` or a bare path for the local
            filesystem).
        options: its storage options (unused; any local filesystem is local).
    """
    del options
    protocol, _ = split_protocol(url)
    if (protocol or DEFAULT_PROTOCOL) not in {"file", "local"}:
        return None
    return Path(LocalFileSystem._strip_protocol(url)).resolve()  # pyright: ignore[reportPrivateUsage]


def ssh_host(url: str, options: Mapping[str, Any]) -> str | None:
    """The host an SFTP (``sftp://``, ``ssh://``) root connects to; None for other backends.

    ``storage_options["host"]`` wins over the URL's host, as in fsspec.
    """
    if split_protocol(url)[0] not in {"sftp", "ssh"}:
        return None
    return str(options.get("host") or urlsplit(url).hostname or "")


def list_dir(fs: fsspec.AbstractFileSystem, path: str) -> list[dict[str, Any]]:
    """``fs.ls(path, detail=True)``, with each SFTP entry's ``mode`` (its own, not a target's)."""
    if not set(_protocols(fs.protocol)) & {"sftp", "ssh"}:
        return cast(list[dict[str, Any]], fs.ls(path, detail=True))
    decode = fs._decode_stat  # type: ignore[attr-defined]  # pyright: ignore
    return [{**decode(st, path), "mode": st.st_mode} for st in fs.ftp.listdir_iter(path)]  # type: ignore[attr-defined]  # pyright: ignore


def is_special_entry(fs: fsspec.AbstractFileSystem, info: Mapping[str, Any]) -> bool:
    """Whether a :func:`list_dir` entry is anything but a plain file or directory.

    Symbolic links (local and SFTP), FIFOs, sockets and devices are never
    indexed, read or followed (STO-15). Object stores have only files.
    """
    if info.get("type") not in ("file", "directory"):
        return True
    if local_path(fs, "") is not None and info.get("islink"):
        return True
    mode = info.get("mode")
    return isinstance(mode, int) and not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))


def unsafe_path(fs: fsspec.AbstractFileSystem, root: str, path: str) -> str | None:
    """Why ``path`` must not be used, or None: a link below ``root``, or not a plain file.

    Each component below the root is examined without following it (local
    ``lstat``; SFTP ``lstat`` over the connection, one round trip each); the
    last must be a regular file or directory, if it exists. The root itself
    may be a link (an operator's choice). Backends without links return None.

    Args:
        fs: the connected filesystem.
        root: the storage location's root, a filesystem path on ``fs``.
        path: a filesystem path on ``fs`` at or below ``root``.
    """
    if local_path(fs, "") is not None:
        lstat, base = os.lstat, Path(root)
    elif set(_protocols(fs.protocol)) & {"sftp", "ssh"}:
        lstat, base = fs.ftp.lstat, PurePosixPath(root)  # type: ignore[attr-defined]  # pyright: ignore
    else:
        return None
    try:
        parts = PurePosixPath(path).relative_to(PurePosixPath(root)).parts
    except ValueError:
        return "is not below the root"
    for index, part in enumerate(parts):
        base = base / part
        try:
            mode = lstat(str(base)).st_mode
        except OSError:
            return None  # missing (or unreadable): the operation itself reports it
        if stat.S_ISLNK(mode):
            return "goes through a symbolic link"
        if index == len(parts) - 1 and not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            return "is not a regular file"
    return None


def same_filesystem(
    source_fs: fsspec.AbstractFileSystem, destination_fs: fsspec.AbstractFileSystem
) -> bool:
    """Whether generic ``fs.copy`` can safely address both filesystem paths.

    Require the same implementation and fsspec connection identity, not merely
    the same protocol (two accounts or servers must stream). Also require an
    implemented ``copy`` or ``cp_file``; SFTP's inherited implementation has no
    server-side copy and therefore streams even on one connection.
    """
    cls = type(source_fs)
    if cls is not type(destination_fs):
        return False
    base = fsspec.AbstractFileSystem
    if cls.copy is base.copy and cls.cp_file is base.cp_file:
        return False
    if source_fs is destination_fs:
        return True
    identity = getattr(source_fs, "_fs_token_", None)
    return identity is not None and identity == getattr(destination_fs, "_fs_token_", None)


#: Storage options that pick the server, account or rclone config a path is
#: resolved on (SFTP/SMB host and port, S3 endpoint, Azure account, rclone
#: config). Every other option (credentials, caching, ``auto_mkdir``) leaves
#: a path naming the same object.
_ENDPOINT_OPTIONS = (
    "host",
    "port",
    "endpoint_url",
    "account_name",
    "account_url",
    "connection_string",
    "config_file",
    "config_block",
)

#: fsspec's protocol for a URL without one (a bare local path).
DEFAULT_PROTOCOL = "file"


def endpoint(storage_args: tuple[Any, ...], options: Mapping[str, Any]) -> tuple[str, ...]:
    """The part of a filesystem's arguments that picks which store a path is in.

    Args:
        storage_args: positional filesystem arguments (``fs.storage_args``).
        options: storage options, with any taken from the URL
            (``fs.storage_options``).
    """
    nested = options.get("client_kwargs")
    nested = nested if isinstance(nested, Mapping) else {}
    picked = (options.get(k, cast(Mapping[str, Any], nested).get(k)) for k in _ENDPOINT_OPTIONS)
    return tuple(repr(v) for v in (*storage_args, *picked))


def root_anchor(protocols: str | tuple[str, ...] | list[str], root: str) -> str:
    """The part of a storage location root that must already exist.

    On an object store only the bucket or container (the first path segment)
    exists as such; prefixes below it are implicit. Everywhere else the whole
    root directory must exist.

    Args:
        protocols: the filesystem's protocol(s).
        root: the root path as fsspec strips it (no protocol).
    """
    if is_object_store(protocols):
        return root.strip("/").split("/", 1)[0]
    return root


def _md5_hex(value: Any) -> str | None:
    """Normalise an md5 given as 16 raw bytes, 32 hex digits or base64, else None."""
    if isinstance(value, bytes | bytearray):
        return bytes(value).hex() if len(value) == 16 else None
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().strip('"')
    if len(text) == 32 and set(text.lower()) <= _HEX:
        return text.lower()
    try:
        raw = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error):
        return None
    return raw.hex() if len(raw) == 16 else None


def native_md5(info: Mapping[str, Any]) -> str | None:
    """Return a backend-reported md5 from fsspec ``info`` metadata as lowercase hex.

    Recognised, in order:

    - a generic ``md5`` key (hex or base64);
    - Azure ``content_md5`` or ``content_settings.content_md5`` (raw bytes,
      base64 or hex; present only for single-shot uploads);
    - GCS ``md5Hash`` (base64; absent for composite objects);
    - an S3 single-part upload's ``ETag`` (32 hex digits; multipart ETags
      contain ``-`` and are not md5s), only when the info looks like an S3
      listing (it has ``StorageClass``).

    The result is metadata any writer can set, so it is only an indexing
    shortcut: verify and accept always read the content.

    Args:
        info: an ``fs.info`` result or a ``fs.find(..., detail=True)`` value.

    Returns:
        The md5 as 32 lowercase hex digits, or None if the backend reports none.
    """
    settings = info.get("content_settings")
    if isinstance(settings, Mapping):
        nested: Any = settings.get("content_md5")  # pyright: ignore[reportUnknownMemberType]
    else:
        nested = getattr(settings, "content_md5", None)
    for value in (info.get("md5"), info.get("content_md5"), nested, info.get("md5Hash")):
        digest = _md5_hex(value)
        if digest is not None:
            return digest
    etag = str(info.get("ETag") or "").strip().strip('"').lower()
    if "StorageClass" in info and len(etag) == 32 and set(etag) <= _HEX:
        return etag
    return None


def info_mtime(info: Mapping[str, Any]) -> datetime | None:
    """Return the modification time from fsspec ``info`` metadata, timezone-aware.

    Accepts a ``datetime`` (naive means UTC), a POSIX timestamp or an ISO 8601
    string, under the first of the known time keys that is present.

    Args:
        info: an ``fs.info`` result or a ``fs.find(..., detail=True)`` value.

    Returns:
        The time, or None if the backend reports none.
    """
    for key in _MTIME_KEYS:
        value = info.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=UTC)
        if isinstance(value, int | float):
            return datetime.fromtimestamp(value, UTC)
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                continue
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None
