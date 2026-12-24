"""One index run: its time limit, its saved position and its problems (SVC-23, SVC-35).

``IndexRun`` is what the steps of an index share (``index_files.py`` and
``index_finish.py``); the flow in ``index.py`` drives them. See
docs/design/indexing.md.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, time, timedelta
from time import monotonic
from typing import Literal

from prefect import get_run_logger

from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import utcnow
from heliopuddle.server.models import index as index_db
from heliopuddle.server.schemas.indexing import IndexPhase
from heliopuddle.server.services.index_diff import HashingStore, Location
from heliopuddle.server.services.index_models import StorageEmptyError, StorageUnavailableError
from heliopuddle.storage.credentials import open_location
from heliopuddle.storage.paths import StorageRootMissingError

SAVE_EVERY_S = 5.0
"""How often progress is saved, so at most this much work is ever repeated."""
LOG_EVERY_S = 60.0
CHECK_STORAGE_AFTER = 10
"""Failures in a row before the storage location itself is checked."""


def expand_folders(templates: Sequence[str], now: datetime, lookback: timedelta) -> list[str]:
    """Expand ``index.recent.folders`` templates into the folders to list (D7).

    Each ``{date:<strftime>}`` template is formatted for every UTC day from
    ``now`` back to ``now - lookback`` (inclusive). Duplicates and folders
    inside another one are dropped. No templates means the whole storage
    location (``[""]``).

    Args:
        templates: e.g. ``["science/{date:%Y/%m/%d}"]``.
        now: when the index started.
        lookback: how far back to expand.

    Returns:
        Relative folders without leading or trailing ``/``, in listing order.
    """
    if not templates:
        return [""]
    now = now.astimezone(UTC)
    day = now.date()
    last = (now - lookback).date()
    days: list[datetime] = []
    while day >= last:
        days.append(datetime.combine(day, time(), UTC))
        day -= timedelta(days=1)
    expanded = {t.format(date=d).strip("/") for t in templates for d in days}
    kept: list[str] = []
    for folder in sorted(expanded, key=lambda value: value.split("/")):
        if not any(k == "" or folder == k or folder.startswith(k + "/") for k in kept):
            kept.append(folder)
    return kept


class IndexRun:
    """A run of the unfinished index ``index_pass``, for at most ``max_run_time``."""

    def __init__(
        self,
        ctx: AppContext,
        loc: Location,
        index_pass: index_db.IndexPass,
        *,
        max_run_time: timedelta,
        flow_run_id: str | None = None,
    ) -> None:
        self.ctx, self.loc, self.index_pass = ctx, loc, index_pass
        self.counts = index_pass.counts
        self.position = index_pass.cursor
        self._handled = index_pass.cursor
        # Copies are judged by the patterns alone: a path outside a changed
        # project_subfolder is handled by its own reset (STO-23, SVC-12).
        self.patterns = loc.config.paths.patterns_only
        self.mark = index_db.RunMark(
            started_at=utcnow(),
            flow_run_id=flow_run_id,
            identity=loc.config.identity,
            resolved_root=loc.resolved_root,
        )
        recent = loc.project.index.recent
        self.folders = (
            expand_folders(recent.folders, index_pass.started_at, recent.lookback)
            if index_pass.scope == "recent" and recent is not None
            else [""]
        )
        self._deadline = monotonic() + max_run_time.total_seconds()
        self._saved = self._logged = monotonic()
        self._position_due = False  # saved during a read, so with the position before it
        self._worked = False
        self._failures_in_a_row = self._problems_in_a_row = 0
        index_pass.runs += 1

    def connect(self) -> None:
        """Open the store and see that it is there.

        Raises:
            StorageUnavailableError: it does not answer.
            StorageEmptyError: see :meth:`require_files`.
        """
        try:
            self.store = open_location(self.loc.config, HashingStore)
            self.store.fs.invalidate_cache()  # an earlier run in this process
        except Exception as error:
            raise self._unavailable(error) from error
        self.store.on_read = self.on_read
        self.store.on_answer = self.succeeded
        self.require_files()

    # --- the storage location itself ----------------------------------------------

    def require_files(self) -> None:
        """See that the store holds anything, if hp knows files there.

        A store that is not mounted looks like one whose files are all gone.

        Raises:
            StorageUnavailableError: it does not answer.
            StorageEmptyError: it is empty.
        """
        try:
            if self.store.check_root():
                return
        except Exception as error:
            self.storage_failed(error)
            return
        if known := self._known_copies():
            raise StorageEmptyError(
                f"storage location {self._name} is empty, but {known} files are known there: "
                "is it mounted? If it really is empty, put any file in it and index it again"
            )

    def storage_failed(self, error: Exception) -> None:
        """Handle an error of the store's root: harmless if it was never used.

        Raises:
            StorageUnavailableError: unless the root does not exist yet and hp
                knows no files there.
        """
        if not isinstance(error, StorageRootMissingError) or self._known_copies():
            raise self._unavailable(error) from error

    @property
    def _name(self) -> str:
        return f"{self.loc.project.project}/{self.loc.config.name}"

    def _known_copies(self) -> int:
        with self.ctx.sessionmaker() as session:
            return index_db.count_known_copies(session, self.loc.storage_location_id)

    def _unavailable(self, error: Exception) -> StorageUnavailableError:
        return StorageUnavailableError(
            f"storage location {self._name} does not answer: {index_db.short_error(error)}"
        )

    # --- time -------------------------------------------------------------------

    def out_of_time(self) -> bool:
        """Whether to stop now. Never before something was handled: every run gets further."""
        return self._worked and monotonic() >= self._deadline

    # --- progress ---------------------------------------------------------------

    def handled(self, item: str) -> bool:
        """Note that everything up to ``item`` was handled. True if :attr:`position` is there.

        It stays behind while failures follow each other: if the storage location
        turns out not to answer, the items that failed for that reason must be
        tried again.
        """
        self._worked = True
        self._handled = item
        if self._failures_in_a_row == 0:
            self.position = item
        return self.position == item

    def save_due(self) -> bool:
        """Whether it is time to :meth:`save` again, now that an item was handled."""
        return self._position_due or self._is_old()

    def _is_old(self) -> bool:
        return monotonic() - self._saved >= SAVE_EVERY_S

    def save(
        self,
        status: Literal["running", "waiting", "retrying", "failed"] = "running",
        error: str | None = None,
    ) -> None:
        """Save the position and counts, and log them once a minute.

        A run that fails while failures follow each other leaves the position
        before them: they are tried again, so they are not counted yet.
        """
        if status in ("retrying", "failed"):
            self.index_pass.forget_problems(self._problems_in_a_row)
            self._failures_in_a_row = self._problems_in_a_row = 0
        with self.ctx.write_session() as session:
            index_db.save_index_pass(
                session, self.loc.storage_location_id, self.index_pass, self.mark, status, error
            )
        self._saved = monotonic()
        self._position_due = False
        if self._saved - self._logged >= LOG_EVERY_S:
            self._logged = self._saved
            counts = self.counts
            get_run_logger().info(
                "%s: %d files checked, %d added, %d changed, %d failed; at %s",
                self.index_pass.phase, counts.listed, counts.added, counts.changed,
                counts.failed, self.index_pass.cursor or "the start",
            )  # fmt: skip

    def on_read(self, size: int) -> None:
        """Count bytes read while a file is hashed (outside any transaction).

        So a large file shows as progress too. The position still is before it.
        """
        self.counts.hashed_bytes += size
        if self._is_old():
            self.save()
            self._position_due = True

    # --- problems ---------------------------------------------------------------

    def succeeded(self) -> None:
        """The storage location answers: failures so far are the files' own."""
        if self._failures_in_a_row:
            self._failures_in_a_row = self._problems_in_a_row = 0
            self.position = self._handled

    def confirm_storage(self) -> None:
        """If the last items failed, see whether the storage location itself answers.

        Raises:
            StorageUnavailableError: it does not, so the fault is not in the files.
        """
        if not self._failures_in_a_row:
            return
        try:
            self.store.check_root()
        except Exception as error:
            raise self._unavailable(error) from error
        self.succeeded()

    def start_phase(self, phase: IndexPhase) -> None:
        """Move on to the next step."""
        self.confirm_storage()
        self.index_pass.phase, self.index_pass.cursor = phase, ""
        self.position = self._handled = ""
        self.save()

    def pause(self) -> None:
        """Stop here: the next run continues."""
        self.confirm_storage()
        self.index_pass.cursor = self.position
        self.save("waiting")

    def problem(self, path: str, error: BaseException | str) -> None:
        """Record a file or folder that failed, and go on: it must not stop the index (SVC-35).

        Raises:
            StorageUnavailableError: after :data:`CHECK_STORAGE_AFTER` failures in a
                row the storage location does not answer either.
        """
        self._problems_in_a_row += self.index_pass.add_problem(path, error)
        get_run_logger().warning("index: %s: %s", path, index_db.short_error(error))
        self._failures_in_a_row += 1
        if self._failures_in_a_row >= CHECK_STORAGE_AFTER:
            self.confirm_storage()


Step = Callable[[IndexRun], bool]
"""A step of an index: returns False if the run's time was up before it was done."""
