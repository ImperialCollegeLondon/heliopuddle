"""Which local storage roots the server may serve (STO-08, STO-24).

A storage location indexes and serves every file below its root, so a local
root decides which of the server's local files reach the web.

- **Allowed directories (STO-24).** A local root must be, or be inside, a
  directory listed in ``HELIOPUDDLE_ALLOWED_LOCAL_ROOTS`` or one of the
  default project's storage directories under the data directory. By default
  nothing else is allowed, so starting heliopuddle never exposes a local
  folder nobody opted in to. Symbolic links are resolved first.
- **Server state (STO-08).** A local root that is, contains or lies inside the
  data directory (except the default project's storage there) would serve the
  signing key (``auth_secret``), the databases and the embedded Prefect
  server's home (its block secrets), and any reader could then download them
  and forge tokens; one that overlaps the config directory would serve the
  project files and any credentials in them, and one that contains an SQLite
  database kept elsewhere would serve that. This holds even when an allowed
  directory contains them.
- **Not this machine through a file service (STO-25).** An SSH, FTP or SMB
  root with no host, or whose host is this machine (``localhost``, a loopback
  address in any spelling, this machine's own name or address), would serve
  the server's own files through the back door, whatever the allow-list says.
  rclone remotes get the same check when their config is read
  (``storage.rclone.config.refused_remotes``).
- **No wrappers (STO-24, STO-25).** A chained or wrapping URL (``a::b``, caches,
  ``dir``, ``reference``, archives) reaches a filesystem no other check sees.

Such a storage location is incomplete: a literal one stops startup, one
configured through Prefect blocks reports the problem until it is fixed.
Roots that are not local (remote filesystems and object stores) are not
affected.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from sqlalchemy import make_url

from heliopuddle.config.loader import DEFAULT_STORAGE_DIRS
from heliopuddle.settings import Settings
from heliopuddle.storage.backends import local_root, service_host, wraps_another
from heliopuddle.storage.credentials import register_problem_check, unregister_problem_check
from heliopuddle.storage.hosts import is_this_machine

_check: Any = None
_local_check: Callable[[str], str | None] | None = None


def local_path_problem(path: str) -> str | None:
    """Why the absolute local ``path`` may not be served (STO-08, STO-24), or None.

    The rules of a local storage root, for a local path an rclone remote wraps;
    None until :func:`install_protected_roots` has run.
    """
    return _local_check(path) if _local_check is not None else None


def protected_root_problems(
    url: str,
    options: dict[str, Any],
    *,
    protected: dict[str, Path],
    exempt: Iterable[Path] = (),
) -> list[str]:
    """Why ``url`` may not be a storage root: it overlaps a protected path.

    A root that is, contains, or lies inside a protected directory (or
    contains a protected file) would serve it, except a root at or below an
    ``exempt`` directory (the default project's storage, inside the data
    directory).

    Args:
        url: a resolved storage URL.
        options: its storage options.
        protected: paths to keep out of every root, by what they are.
        exempt: directories a root may be at or below although they are inside
            a protected one.
    """
    root = local_root(url, options)
    if root is None:
        return []
    if any(root == e or e in root.parents for e in exempt):
        return []
    return [
        f"its root {root} overlaps the server's {what} ({path}), whose files must not be "
        "served; use a storage root outside it"
        for what, path in protected.items()
        if path == root or root in path.parents or path in root.parents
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


def wrapper_problems(url: str, options: dict[str, Any]) -> list[str]:
    """Why ``url`` may not be a storage root: it chains or wraps another filesystem.

    A cache, ``dir``, reference or archive filesystem reaches whatever it
    wraps, which none of the other checks can see.
    """
    if not wraps_another(url, options):
        return []
    return [
        "its URL chains or wraps another filesystem (a '::' URL, a cache, dir, reference or "
        "archive filesystem, or target_protocol/fs options); use the wrapped "
        "filesystem's own URL"
    ]


def this_machine_problems(url: str, options: dict[str, Any]) -> list[str]:
    """Why ``url`` may not be a storage root: a file service on this machine, or no host.

    Args:
        url: a resolved storage URL.
        options: its storage options.
    """
    host = service_host(url, options)
    if host is None:
        return []
    if not host:
        return ["it names no host, so it would connect to this machine"]
    if not is_this_machine(host):
        return []
    return [
        f"its host {host!r} is this machine; heliopuddle does not reach its own files "
        "through a file service (use a local root listed in HELIOPUDDLE_ALLOWED_LOCAL_ROOTS)"
    ]


def install_protected_roots(settings: Settings) -> None:
    """Register the checks for this process's settings (idempotent)."""
    global _check, _local_check
    data_dir = settings.data_dir.resolve()
    protected = {"data directory": data_dir, "config directory": settings.config_dir.resolve()}
    database = make_url(settings.resolved_database_url)
    if database.get_backend_name() == "sqlite" and database.database not in (None, "", ":memory:"):
        protected["database"] = Path(database.database).resolve()
    default_storage = tuple(data_dir / name for name in DEFAULT_STORAGE_DIRS)
    allowed = (*(p.resolve() for p in settings.local_roots_allowed), *default_storage)

    def check(url: str, options: dict[str, Any]) -> list[str]:
        return (
            wrapper_problems(url, options)
            or protected_root_problems(url, options, protected=protected, exempt=default_storage)
            or unlisted_root_problems(url, options, allowed=allowed)
            or this_machine_problems(url, options)
        )

    def local_path_check(path: str) -> str | None:
        """The rules of a local root, for an absolute local path an rclone remote wraps."""
        url = Path(path).as_uri()
        problems = protected_root_problems(
            url, {}, protected=protected, exempt=default_storage
        ) or unlisted_root_problems(url, {}, allowed=allowed)
        return problems[0] if problems else None

    if _check is not None:
        unregister_problem_check(_check)
    _check = check
    _local_check = local_path_check
    register_problem_check(check)
