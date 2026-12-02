"""Which local storage roots the server may serve (STO-08, STO-24).

A storage location indexes and serves every file below its root, so a local
root decides which of the server's local files reach the web.

- **Allowed directories (STO-24).** A local root must be, or be inside, a
  directory listed in ``HELIOPUDDLE_ALLOWED_LOCAL_ROOTS`` or one of the
  default project's storage directories under the data directory. By default
  nothing else is allowed, so starting heliopuddle never exposes a local
  folder nobody opted in to. Symbolic links are resolved first.
- **Server state (STO-08).** A local root that is, or contains, the data
  directory would list the signing key (``auth_secret``), the databases and
  the embedded Prefect server's home, and any reader could then download them
  and forge tokens; one that contains the config directory would serve the
  project files and any credentials in them. This holds even when an allowed
  directory contains them.

- **Not this machine over SSH (STO-25).** An SSH-based root whose host is this
  machine (``localhost``, a loopback address in any spelling, this machine's
  own name or address) would serve the server's own files through the back
  door, whatever the allow-list says. rclone remotes get the same check when
  their config is read (``storage.rclone.config.refused_remotes``).

Such a storage location is incomplete: a literal one stops startup, one
configured through Prefect blocks reports the problem until it is fixed.
Roots that are not local (remote filesystems and object stores) are not
affected.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from heliopuddle.config.loader import DEFAULT_STORAGE_DIRS
from heliopuddle.settings import Settings
from heliopuddle.storage.backends import local_root, ssh_host
from heliopuddle.storage.credentials import register_problem_check, unregister_problem_check
from heliopuddle.storage.hosts import is_this_machine

_check: Any = None


def protected_root_problems(
    url: str, options: dict[str, Any], *, protected: dict[str, Path]
) -> list[str]:
    """Why ``url`` may not be a storage root: it is, or contains, a protected directory.

    Args:
        url: a resolved storage URL.
        options: its storage options.
        protected: directories to keep out of every root, by what they are.
    """
    root = local_root(url, options)
    if root is None:
        return []
    return [
        f"its root {root} contains the server's {what} ({path}), whose files must not be "
        "served; use a storage root outside it"
        for what, path in protected.items()
        if path == root or root in path.parents
    ]


def unlisted_root_problems(
    url: str, options: dict[str, Any], *, allowed: Iterable[Path]
) -> list[str]:
    """Why ``url`` may not be a storage root: it is local and in no allowed directory.

    Args:
        url: a resolved storage URL.
        options: its storage options.
        allowed: resolved directories local roots may be in or equal to.
    """
    root = local_root(url, options)
    if root is None or any(root == a or a in root.parents for a in allowed):
        return []
    return [
        f"its root {root} is a local directory that heliopuddle is not allowed to serve; "
        "add it, or a directory above it, to HELIOPUDDLE_ALLOWED_LOCAL_ROOTS "
        "(comma-separated absolute paths)"
    ]


def this_machine_problems(url: str, options: dict[str, Any]) -> list[str]:
    """Why ``url`` may not be a storage root: it reaches this machine over SSH.

    Args:
        url: a resolved storage URL.
        options: its storage options.
    """
    host = ssh_host(url, options)
    if host is None or not is_this_machine(host):
        return []
    return [
        f"its host {host!r} is this machine; heliopuddle does not reach its own files over "
        "SSH (use a local root listed in HELIOPUDDLE_ALLOWED_LOCAL_ROOTS instead)"
    ]


def install_protected_roots(settings: Settings) -> None:
    """Register the checks for this process's settings (idempotent)."""
    global _check
    data_dir = settings.data_dir.resolve()
    protected = {"data directory": data_dir, "config directory": settings.config_dir.resolve()}
    allowed = (
        *(p.resolve() for p in settings.local_roots_allowed),
        *(data_dir / name for name in DEFAULT_STORAGE_DIRS),
    )

    def check(url: str, options: dict[str, Any]) -> list[str]:
        return (
            protected_root_problems(url, options, protected=protected)
            or unlisted_root_problems(url, options, allowed=allowed)
            or this_machine_problems(url, options)
        )

    if _check is not None:
        unregister_problem_check(_check)
    _check = check
    register_problem_check(check)
