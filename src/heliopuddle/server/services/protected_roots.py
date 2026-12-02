"""Refuse storage roots that would expose the server's own state (STO-08).

A storage location indexes and serves every file below its root. A local
root that is, or contains, the data directory would list the signing key
(``auth_secret``), the databases and the embedded Prefect server's home, and
any reader could then download them and forge tokens; one that contains the
config directory would serve the project files and any credentials in them.
Such a storage location is incomplete: a literal one stops startup, one
configured through Prefect blocks reports the problem until it is fixed. A
root inside the data directory (the default project's storage) is fine.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from heliopuddle.settings import Settings
from heliopuddle.storage.backends import local_root
from heliopuddle.storage.credentials import register_problem_check, unregister_problem_check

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


def install_protected_roots(settings: Settings) -> None:
    """Register the check for this process's data and config directories (idempotent)."""
    global _check
    protected = {
        "data directory": settings.data_dir.resolve(),
        "config directory": settings.config_dir.resolve(),
    }

    def check(url: str, options: dict[str, Any]) -> list[str]:
        return protected_root_problems(url, options, protected=protected)

    if _check is not None:
        unregister_problem_check(_check)
    _check = check
    register_problem_check(check)
