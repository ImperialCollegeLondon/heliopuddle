"""One file analysis run: read files one by one in a limited child process (ANA-06, ANA-08)."""

from __future__ import annotations

import errno
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic
from typing import Any, Literal

from heliopuddle.config.models import FileAnalysisConfig
from heliopuddle.preview import error_message
from heliopuddle.sandbox import ChildFailed, LimitExceeded, Limits, run_limited
from heliopuddle.server import models
from heliopuddle.server.context import AppContext
from heliopuddle.server.models import analysis as analysis_db
from heliopuddle.server.models.run_state import short_error
from heliopuddle.server.schemas import FileRead, FileState, FileStorageLocationRead
from heliopuddle.server.services.index_models import StorageUnavailableError
from heliopuddle.server.services.run_logging import run_logger
from heliopuddle.server.services.stores import store_for
from heliopuddle.storage import StorageLocation, backends
from heliopuddle.storage.hashing import CHUNK_SIZE

logger = run_logger(__name__)

ANALYSER = "heliopuddle.analysis.readers:analyse_file"
PRELOAD = ("heliopuddle.analysis.readers",)
SAVE_EVERY_S = 5.0
LOG_EVERY_S = 60.0
BATCH = 50
"""Files selected at once: what a person asks for waits for no more than these."""


class TooLargeError(Exception):
    """The file cannot be analysed within the limits; the text says which."""


class _Unreadable(Exception):
    """The file could not be read now; a later run tries again."""

    def __init__(self, kind: str, text: str) -> None:
        super().__init__(f"{kind}: {text}")
        self.kind = kind


class _Changed(Exception):
    """The file is not the one the database describes; the next index finds that out."""


@dataclass
class _Found:
    values: dict[str, Any]
    error: str | None = None
    try_again: bool = False


_STORAGE_ERRNOS = frozenset(
    getattr(errno, name)
    for name in (
        "EACCES", "EPERM", "ENOENT", "EIO", "ENXIO", "ENODEV", "ESTALE", "ETIMEDOUT", "EHOSTDOWN",
        "EHOSTUNREACH", "ENETDOWN", "ENETUNREACH", "ENOTCONN", "ECONNRESET", "EMFILE", "ENFILE",
        "ENOSPC", "EBUSY", "EAGAIN",
    )
    if hasattr(errno, name)
)  # fmt: skip
"""Errors of the storage or the machine. Others, such as EINVAL, come from damaged content."""


def _is_storage_error(text: str) -> bool:
    found = re.match(r"\[Errno (\d+)\]", text)
    return found is not None and int(found[1]) in _STORAGE_ERRNOS


def _reason(error: Exception) -> str:
    """The kind of error: its text may name the backend."""
    return error.kind if isinstance(error, _Unreadable) else type(error).__name__


class AnalysisRun:
    """A run of the unfinished analysis ``analysis_pass``, for at most the configured time."""

    def __init__(
        self,
        ctx: AppContext,
        project: str,
        project_id: int,
        config: FileAnalysisConfig,
        analysis_pass: analysis_db.AnalysisPass,
        *,
        flow_run_id: str | None = None,
    ) -> None:
        self.ctx, self.project, self.project_id = ctx, project, project_id
        self.config, self.analysis_pass = config, analysis_pass
        self.counts = analysis_pass.counts
        self.flow_run_id = flow_run_id
        self.unavailable: dict[str, str] = {}
        """Storage locations that do not answer, with the error."""
        self._stores: dict[str, StorageLocation] = {}
        self._tried: set[int] = set()
        settings = ctx.settings
        self._deadline = monotonic() + settings.analysis_max_run_time.total_seconds()
        self._limits = Limits(
            int(settings.analysis_memory),
            settings.analysis_timeout.total_seconds(),
            background=True,
        )
        self._saved = self._logged = monotonic()
        analysis_pass.runs += 1

    # --- which files ------------------------------------------------------------------

    def next_files(self, limit: int | None = BATCH) -> list[int]:
        """The next files to analyse that this run has not tried; empty when it is done."""
        available_on = [
            loc.name
            for loc in self.ctx.projects[self.project].storage_locations
            if loc.name not in self.unavailable
        ]
        with self.ctx.sessionmaker() as session:
            return analysis_db.files_to_analyse(
                session,
                self.project_id,
                self.config,
                storage_locations=available_on,
                failed_before=self.analysis_pass.started_at,
                skip=self._tried,
                limit=limit,
            )

    def count_files(self) -> None:
        """Set the total: what was done, and all that is left."""
        done = self.counts.analysed + self.counts.failed + self.counts.skipped
        self.analysis_pass.total = done + len(self.next_files(limit=None))

    def out_of_time(self) -> bool:
        """Whether to stop now. Never before a file was handled: every run gets further."""
        return bool(self._tried) and monotonic() >= self._deadline

    # --- progress ---------------------------------------------------------------------

    def save(
        self,
        status: Literal["running", "waiting", "retrying", "failed"] = "running",
        error: str | None = None,
    ) -> None:
        """Save the progress, and log it once a minute."""
        with self.ctx.write_session() as session:
            analysis_db.save_pass(
                session, self.project_id, self.analysis_pass, self.flow_run_id, status, error
            )
        self._saved = monotonic()
        if self._saved - self._logged >= LOG_EVERY_S:
            self._logged = self._saved
            logger.info(
                "%d of %d files analysed, %d with issues, %d failed; at %s",
                self.counts.analysed, self.analysis_pass.total, self.counts.with_issues,
                self.counts.failed, self.analysis_pass.position,
            )  # fmt: skip

    def _save_if_due(self) -> None:
        if monotonic() - self._saved >= SAVE_EVERY_S:
            self.save()

    # --- one file ---------------------------------------------------------------------

    def analyse(self, file_id: int) -> None:
        """Analyse one file and save the result. A problem with the file is part of it."""
        self._tried.add(file_id)
        with self.ctx.sessionmaker() as session:
            row = models.get_file(session, file_id)
            file = models.to_file_read(row) if row is not None and row.deleted_at is None else None
        if file is None:
            return
        self.analysis_pass.position = file.path
        self._save_if_due()
        found = self._read(file)
        if found is None or not self._save_result(file, found):
            self.counts.skipped += 1
            return
        if found.error:
            self.counts.failed += 1
            logger.warning("%s: %s", file.path, found.error)
            return
        self.counts.analysed += 1
        issues = ("has_gaps", "has_bad_data", "has_missing_data")
        self.counts.with_issues += any(found.values.get(name) for name in issues)

    def _save_result(self, file: FileRead, found: _Found) -> bool:
        pattern = self.config.pattern_for(file.path)
        with self.ctx.write_session() as session:
            return analysis_db.save_result(
                session,
                file.id,
                file.hash,
                config_hash=None
                if found.try_again
                else analysis_db.config_hash(self.config, file.path),
                pattern=pattern.pattern if pattern else None,
                values=found.values,
                error=found.error,
            )

    def _read(self, file: FileRead) -> _Found | None:
        """Analyse the first copy that can be read; None if there is nothing to say now."""
        unreadable: str | None = None
        for copy in file.storage_locations:
            name = copy.storage_location
            if copy.state != FileState.AVAILABLE or name in self.unavailable:
                continue
            if self.ctx.storage_location_config(self.project, name) is None:
                continue
            try:
                store = self._store(name)
                return _Found(self._read_copy(store, file, copy))
            except _Changed:
                logger.info("%s changed in %s; indexing it comes first", file.path, name)
            except (TooLargeError, LimitExceeded) as error:
                return _Found({}, error=self._limit_text(error))
            except ChildFailed as error:
                return _Found({}, error=error_message(error))
            except Exception as error:
                if self._is_down(name, error):
                    continue
                logger.warning("%s could not be read: %s", file.path, short_error(error))
                unreadable = f"The file could not be read ({_reason(error)})."
        return _Found({}, error=unreadable, try_again=True) if unreadable else None

    def _limit_text(self, error: Exception) -> str:
        if isinstance(error, LimitExceeded):
            if error.limit == "time":
                return f"Analysing it took longer than {self._limits.timeout:g} s."
            return "Analysing it needed more memory than HELIOPUDDLE_ANALYSIS_MEMORY allows."
        return str(error)

    def _store(self, name: str) -> StorageLocation:
        if name not in self._stores:
            store = store_for(self.ctx, self.project, name)
            store.fs.invalidate_cache()
            store.check_root()
            self._stores[name] = store
        return self._stores[name]

    def _is_down(self, name: str, error: Exception) -> bool:
        """Whether the storage location itself is why a file could not be read."""
        try:
            store = self._stores.get(name)
            if store is not None:
                store.check_root()
                return False
        except Exception as root_error:
            error = root_error
        self.unavailable[name] = short_error(error)
        logger.warning("storage location %s does not answer: %s", name, self.unavailable[name])
        return True

    def _read_copy(
        self, store: StorageLocation, file: FileRead, copy: FileStorageLocationRead
    ) -> dict[str, Any]:
        self._require_same(store, file.path, copy)
        store.refuse_symlink(file.path)
        local = backends.local_path(store.fs, store.full_path(file.path))
        try:
            if local is not None:
                root = backends.local_path(store.fs, store.root)
                values = self._run(local, file.path, root)
            else:
                with self._copied(store, file.path, copy.size) as temporary:
                    values = self._run(temporary, file.path, None)
        except (ChildFailed, LimitExceeded):
            # Only if it still is the same file does this say anything about it.
            self._require_same(store, file.path, copy)
            raise
        self._require_same(store, file.path, copy)
        return values

    @staticmethod
    def _require_same(store: StorageLocation, path: str, copy: FileStorageLocationRead) -> None:
        store.fs.invalidate_cache()
        try:
            info = store.info(path)
        except FileNotFoundError:
            raise _Changed from None
        if info.size != copy.size or info.mtime != copy.mtime:
            raise _Changed

    def _run(self, local_path: str, path: str, root: str | None) -> dict[str, Any]:
        try:
            result = run_limited(
                ANALYSER, local_path, path, self.config,
                limits=self._limits, root=root, preload=PRELOAD,
            )  # fmt: skip
        except ChildFailed as error:
            if _is_storage_error(error.text):
                raise _Unreadable(error.name, error.text) from None
            raise
        return result.values()

    @contextmanager
    def _copied(self, store: StorageLocation, path: str, size: int | None) -> Iterator[str]:
        """A temporary local copy of a file in a store without local paths."""
        limit = int(self.ctx.settings.analysis_max_bytes)
        too_large = TooLargeError(
            "It is larger than HELIOPUDDLE_ANALYSIS_MAX_BYTES, and its storage location has no "
            "local file paths."
        )
        if size is not None and size > limit:
            raise too_large
        suffix = os.path.splitext(path)[1].lower()
        with tempfile.NamedTemporaryFile(prefix="hp-analysis-", suffix=suffix) as temporary:
            copied = 0
            with store.open_read(path) as source:
                while chunk := source.read(CHUNK_SIZE):
                    copied += len(chunk)
                    if copied > limit:
                        raise too_large
                    temporary.write(chunk)
                    self._save_if_due()
            temporary.flush()
            yield temporary.name

    def require_storage(self) -> None:
        """Raise if files were left because their storage location does not answer.

        Raises:
            StorageUnavailableError: Prefect then tries the run again.
        """
        if not self.unavailable:
            return
        with self.ctx.sessionmaker() as session:
            left = analysis_db.files_to_analyse(
                session,
                self.project_id,
                self.config,
                storage_locations=list(self.unavailable),
                failed_before=self.analysis_pass.started_at,
                limit=1,
            )
        if left:
            named = "; ".join(f"{name}: {why}" for name, why in self.unavailable.items())
            raise StorageUnavailableError(f"storage location does not answer: {named}")
