"""Saving what rclone changes in a session's temp config back to its source (STO-20, STO-21).

rclone rewrites its config when it refreshes an OAuth token. Some providers
issue single-use refresh tokens, so a refreshed token that is not saved
before the process dies (SIGKILL, out of memory) means re-authorising the
remote. The session thread therefore calls :meth:`ConfigSync.poll` every
few moments, which saves as soon as the temp config changes, and
:meth:`ConfigSync.save` once more when the session ends.

A save never rewrites the source from the session's snapshot: it reloads the
source and applies only the keys rclone changed, per remote and key
(:func:`~heliopuddle.storage.rclone.config.apply_changes`), so an admin's
edit made meanwhile is kept (a key changed on both sides keeps the source's
value, with a warning).
"""

from __future__ import annotations

import logging
from pathlib import Path

from heliopuddle.storage.rclone.config import (
    BlockStore,
    ConfigSource,
    Sections,
    apply_changes,
    changed_keys,
    load_config,
    parse_sections,
    render_sections,
    save_config,
)
from heliopuddle.storage.rclone.errors import RcloneConfigError

__all__ = ["ConfigSync"]

logger = logging.getLogger(__name__)


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


class ConfigSync:
    """Copies rclone's changes to one session's temp config back to the config's source.

    Args:
        source: where the config came from.
        store: the block store (for a ``config_block``).
        temp: the session's temp config.
        base: the sections written to ``temp``.
        errors: the session's ``writeback_errors``; failures are appended
            (once each) and logged.
    """

    def __init__(
        self,
        source: ConfigSource,
        store: BlockStore | None,
        temp: Path,
        base: Sections,
        errors: list[str],
    ) -> None:
        self.source = source
        self.store = store
        self.temp = temp
        self.base = base
        self.errors = errors
        self._stamp = _stamp(temp)

    def poll(self) -> None:
        """Save rclone's changes if the temp config changed since the last look."""
        stamp = _stamp(self.temp)
        if stamp != self._stamp:
            self._stamp = stamp
            self.save()

    def save(self) -> None:
        """Save every change rclone made since the last successful save; never raises."""
        try:
            final = parse_sections(self.temp.read_text(), "session config")
        except (OSError, RcloneConfigError) as e:
            why = e.strerror if isinstance(e, OSError) else str(e)
            self._failed(f"reading the session config failed: {why}")
            return
        changes = changed_keys(self.base, final)
        if not changes:
            return
        what = self.source.describe()
        try:
            current = parse_sections(load_config(self.source, self.store), what)
            merged, conflicts = apply_changes(self.base, changes, current)
            if merged != current:
                save_config(self.source, self.store, render_sections(merged))
        except Exception as e:
            self._failed(f"saving rclone {what} failed: {type(e).__name__}")
            return
        for name in conflicts:
            logger.warning(
                "rclone %s: %s was changed by rclone (a refreshed token) and in the config "
                "since the session started; keeping the config's value",
                what,
                name,
            )
        if merged != current:
            logger.info("rclone %s changed (a refreshed token): saved", what)
        self.base = final

    def _failed(self, message: str) -> None:
        if message not in self.errors:
            self.errors.append(message)
        logger.warning("rclone %s: %s", self.source.describe(), message)
