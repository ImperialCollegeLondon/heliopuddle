"""Creating hp's own state directories so that only the server's user can read them."""

from __future__ import annotations

import os
from pathlib import Path


def ensure_private_dir(path: Path) -> None:
    """Create the directory ``path`` with mode 0700 if it does not exist yet.

    hp's data directory holds the SQLite database, the embedded Prefect
    server's database (with its block encryption key) and the signing key, so
    a directory hp creates is readable by its owner only, whatever the umask.
    A directory that already exists keeps its permissions: whoever made it
    (an image, an operator, a volume mount) chose them. Missing parent
    directories are created with the default mode.

    Args:
        path: the directory.
    """
    if path.is_dir():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        return  # created meanwhile by another process: leave it as it is
    os.chmod(path, 0o700)  # mkdir's mode is masked by the umask
