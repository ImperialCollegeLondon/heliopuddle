"""rclone config sources, and merging rclone's changes back into them (STO-20).

A storage location's ``storage_options`` name exactly one config source:
``config_block`` (a stored block, read and written through the registered
block store) or ``config_file`` (an ``rclone.conf`` on this machine). A
session copies its config into a private temp config; the keys rclone changes
there (a refreshed OAuth token) are merged back into the source as it is
then (:func:`changed_keys`, :func:`apply_changes`), so edits made to the
source meanwhile are kept.
"""

from __future__ import annotations

import configparser
import contextlib
import hashlib
import os
import re
import tempfile
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from heliopuddle.storage.hosts import is_this_machine
from heliopuddle.storage.rclone.errors import RcloneConfigError, RcloneUnavailable

__all__ = [
    "BlockStore",
    "Changes",
    "ConfigSource",
    "Sections",
    "apply_changes",
    "changed_keys",
    "load_config",
    "parse_sections",
    "refused_remotes",
    "render_sections",
    "save_config",
    "set_local_path_check",
    "source_from_options",
]

Sections = dict[str, dict[str, str]]
#: ``{remote: {key: new value, or None when rclone removed the key}}``.
Changes = dict[str, dict[str, str | None]]

VERIFY_MODES = ("auto", "native", "content", "size")


class BlockStore(Protocol):
    """Where ``config_block`` configs live (the server registers Prefect blocks)."""

    def load(self, name: str) -> str:
        """Return the rclone config text of block ``name``; raise ``LookupError`` if missing."""
        ...

    def save(self, name: str, contents: str) -> None:
        """Replace the rclone config text of block ``name``."""
        ...


@dataclass(frozen=True)
class ConfigSource:
    """One rclone config: a block name or an absolute file path.

    Attributes:
        kind: ``"block"`` or ``"file"``.
        name: the block name, or the absolute path of the config file.
    """

    kind: Literal["block", "file"]
    name: str

    @property
    def lock_name(self) -> str:
        """The name of this config's lock: ``rclone:<block>`` or ``rclone:file:<sha256[:12]>``.

        Lock (concurrency limit) names cannot contain ``/``, so a file is named
        by a hash of its absolute path.
        """
        if self.kind == "block":
            return f"rclone:{self.name}"
        return f"rclone:file:{hashlib.sha256(self.name.encode()).hexdigest()[:12]}"

    def describe(self) -> str:
        """A human-readable name for messages (never the contents)."""
        return (
            f"config block {self.name!r}" if self.kind == "block" else f"config file {self.name!r}"
        )


def source_from_options(options: Mapping[str, Any]) -> ConfigSource:
    """Return the config source named by an rclone storage location's ``storage_options``.

    Raises:
        RcloneConfigError: not exactly one of ``config_block`` and ``config_file``.
    """
    block = options.get("config_block")
    path = options.get("config_file")
    if bool(block) == bool(path):
        raise RcloneConfigError(
            "an rclone storage location needs exactly one of storage_options "
            "config_block and config_file"
        )
    if block:
        return ConfigSource("block", str(block))
    # Canonical: symlinks and ".." resolved, so every spelling of one file
    # shares one lock and two rcds never refresh the same token.
    return ConfigSource("file", str(Path(str(path)).expanduser().resolve()))


def load_config(source: ConfigSource, store: BlockStore | None) -> str:
    """Read the config text of ``source``.

    Raises:
        RcloneUnavailable: the block or file does not exist, or no block store
            is registered for a ``config_block``.
    """
    if source.kind == "file":
        try:
            return Path(source.name).read_text()
        except FileNotFoundError:
            raise RcloneUnavailable(f"rclone {source.describe()} does not exist") from None
    if store is None:
        raise RcloneUnavailable(
            f"rclone {source.describe()} cannot be read: no config block store is registered"
        )
    try:
        return store.load(source.name)
    except LookupError:
        raise RcloneUnavailable(f"rclone {source.describe()} does not exist") from None


def save_config(source: ConfigSource, store: BlockStore | None, text: str) -> None:
    """Write ``text`` back to ``source`` (a file is replaced atomically, keeping its mode)."""
    if source.kind == "block":
        if store is None:  # load_config needed one, so this cannot happen
            raise RcloneUnavailable(f"rclone {source.describe()}: no block store")
        store.save(source.name, text)
        return
    target = Path(source.name)
    try:
        mode = target.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = 0o600
    fd, tmp = tempfile.mkstemp(prefix=".hp-rclone-", dir=target.parent)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def parse_sections(text: str, where: str = "config") -> Sections:
    """Parse rclone config text into ``{remote: {key: value}}`` (keys keep their case).

    Raises:
        RcloneConfigError: the text is not a valid config (the message never
            quotes its contents).
    """
    parser = configparser.ConfigParser(
        interpolation=None, default_section="\x00hp-none", strict=True
    )
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    try:
        parser.read_string(text)
    except configparser.DuplicateSectionError as e:
        raise RcloneConfigError(f"rclone {where} defines remote {e.section!r} twice") from None
    except configparser.Error as e:
        raise RcloneConfigError(
            f"rclone {where} is not a valid config ({type(e).__name__})"
        ) from None
    return {name: dict(parser[name]) for name in parser.sections()}


def _true(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "t", "true")  # rclone's booleans


#: Remote types that reach a server by host, and the key that names it: on this
#: machine they would serve its files outside the local-root allow-list (STO-25).
_HOST_KEYS = {"sftp": "host", "ftp": "host", "smb": "host", "hdfs": "namenode"}
_URL_TYPES = frozenset({"webdav", "http"})


def _host_reason(kind: str, values: Mapping[str, str]) -> str | None:
    """Why a remote that connects to a host is refused: none, or this machine."""
    if kind in _HOST_KEYS:
        host = values.get(_HOST_KEYS[kind], "").strip().rsplit(":", 1)[0]
    else:
        host = urlsplit(values.get("url", "").strip()).hostname or ""
    if not host:
        return f"has no {_HOST_KEYS.get(kind, 'url')} set, so rclone would connect to this machine"
    if is_this_machine(host):
        return f"connects to this machine ({host})"
    return None


_UNION_MODE = re.compile(r":(?:ro|nc|writeback)$")

_local_check: Callable[[str], str | None] | None = None


def set_local_path_check(check: Callable[[str], str | None] | None) -> None:
    """Install the check of an absolute local path a remote wraps (STO-24, STO-08).

    The server installs the local-root rules (``HELIOPUDDLE_ALLOWED_LOCAL_ROOTS``
    and its own state); with none installed, absolute paths are not refused.
    """
    global _local_check
    _local_check = check


def _local_reason(path: str) -> str:
    """Why the local path ``path`` a remote wraps is refused, or ``""``."""
    if not path.startswith("/"):
        return (
            f"uses the local path {path!r}, which is relative to wherever rclone runs; "
            "use an absolute path"
        )
    problem = _local_check(path) if _local_check is not None else None
    return f"uses the local path {path!r}: {problem}" if problem else ""


def _own_reason(values: Mapping[str, str]) -> str | None:
    """Why one remote's own settings are refused (STO-15, STO-24, STO-25), or None."""
    kind = values.get("type", "").strip().lower()
    if kind == "local" and "path" in values:  # a local path a wrapper uses
        return _local_reason(values["path"]) or None
    if kind == "local":
        return (
            "is a local remote, whose paths depend on where rclone runs; wrap an absolute "
            "path in an alias remote, or use a file:// storage location"
        )
    if kind == "sftp" and values.get("ssh", "").strip():
        return "sets ssh, an external SSH command, which heliopuddle does not run"
    if kind in _HOST_KEYS or kind in _URL_TYPES:
        reason = _host_reason(kind, values)
        if reason:
            return reason
    if kind == "sftp" and not _true(values.get("skip_links")):
        return (
            "does not set skip_links = true, so it would follow symbolic links and read "
            "FIFOs and devices; add skip_links = true to it"
        )
    return None


def _wrapped(values: Mapping[str, str]) -> Iterator[tuple[str | None, dict[str, str]]]:
    """The remotes a wrapper (alias, crypt, union, ...) uses: ``(name, overrides)``.

    An inline remote (``:sftp,host=x:path``) has no name; its settings are the
    overrides, with its type.
    """
    specs = [values.get("remote", "").strip(), *values.get("upstreams", "").split()]
    for spec in specs:
        spec = spec.strip("'\"")
        head = spec.split(":", 1)[0]
        if not spec.startswith(":") and "=" in head.split(",", 1)[0]:
            spec = spec.split("=", 1)[1]  # combine: dir=remote:path (not remote,key=value:)
        if not spec:
            continue
        head = spec.split(":", 1)[0]
        if ":" not in spec or any(c in head for c in "/\\~") or head.startswith("."):
            # A path on this machine, not a remote (a union's :ro/:nc/:writeback dropped).
            yield None, {"type": "local", "path": _UNION_MODE.sub("", spec)}
            continue
        inline = spec.startswith(":")
        name, *params = spec[1 if inline else 0 :].split(":", 1)[0].split(",")
        overrides = dict(p.split("=", 1) for p in params if "=" in p)
        overrides = {k.strip(): v.strip().strip("'\"") for k, v in overrides.items()}
        if inline:
            path = _UNION_MODE.sub("", spec[1:].split(":", 1)[1]) if spec.count(":") > 1 else ""
            yield None, {"type": name, "path": path, **overrides}
        else:
            yield name, overrides


def refused_remotes(sections: Sections) -> dict[str, str]:
    """Remotes heliopuddle refuses to use, with the reason (STO-15, STO-24, STO-25).

    A local remote, or a wrapper of a local path; an SFTP, FTP, SMB, HDFS,
    WebDAV or HTTP remote with no host or whose host is this machine; an SFTP
    remote that runs an external ``ssh`` command or that does not set
    ``skip_links = true``; and any remote that wraps one, directly or inline.
    """
    refused: dict[str, str] = {}

    def reason(name: str) -> str | None:
        own = _own_reason(sections[name])
        if own:
            return own
        for target, overrides in _wrapped(sections[name]):
            if target is None:
                inline = _own_reason(overrides)
                if inline:
                    return f"uses an inline remote that {inline}"
            elif target in refused:
                return f"uses remote {target!r}, which is refused: {refused[target]}"
            elif target in sections:
                merged = _own_reason({**sections[target], **overrides})
                if merged:
                    return f"uses remote {target!r} with settings that {merged}"
        return None

    changed = True
    while changed:
        changed = False
        for name in sections:
            if name not in refused and (why := reason(name)):
                refused[name] = f"rclone remote {name!r} {why}"
                changed = True
    return refused


def render_sections(sections: Sections) -> str:
    """Config text for ``sections`` (comments of the original are not kept)."""
    blocks = []
    for name, values in sections.items():
        lines = [f"[{name}]", *(f"{k} = {v}" for k, v in values.items())]
        blocks.append("\n".join(lines) + "\n")
    return "\n".join(blocks)


def changed_keys(base: Sections, final: Sections) -> Changes:
    """The keys rclone set, changed or removed in each remote of ``base``.

    A remote that vanished from ``final``, or one rclone added, is ignored.
    """
    changes: Changes = {}
    for name, values in base.items():
        new = final.get(name)
        if new is None:
            continue
        diff: dict[str, str | None] = {k: v for k, v in new.items() if values.get(k) != v}
        diff |= {k: None for k in values if k not in new}
        if diff:
            changes[name] = diff
    return changes


def apply_changes(
    base: Sections, changes: Changes, current: Sections
) -> tuple[Sections, list[str]]:
    """Apply rclone's ``changes`` (made from ``base``) to the source as it is now.

    A key is changed only where ``current`` still has ``base``'s value: a key
    also edited in the source since ``base`` keeps the source's value, and a
    remote removed from the source stays removed.

    Returns:
        The merged sections, and the ``remote.key`` names (or remotes) whose
        change was not applied because the source changed them too.
    """
    merged = {name: dict(values) for name, values in current.items()}
    conflicts: list[str] = []
    for name, diff in changes.items():
        if name not in merged:
            conflicts.append(name)
            continue
        section = merged[name]
        for key, value in diff.items():
            if section.get(key) != base[name].get(key):
                if section.get(key) != value:
                    conflicts.append(f"{name}.{key}")
                continue
            if value is None:
                section.pop(key, None)
            else:
                section[key] = value
    return merged, conflicts
