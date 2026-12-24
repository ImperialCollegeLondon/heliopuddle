"""The other steps of an index: prune first, then repairs and removals after the files.

Each step works through ids in order and saves the last one as the index's
position (docs/design/indexing.md).
"""

from __future__ import annotations

import importlib
from datetime import datetime
from typing import Any

from prefect import get_run_logger

from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import utcnow
from heliopuddle.server.models import index as index_db
from heliopuddle.server.schemas import FileState
from heliopuddle.server.services.delete import delete_file
from heliopuddle.server.services.index_names import SYSTEM_USER
from heliopuddle.server.services.index_run import IndexRun
from heliopuddle.server.services.verify import verify_file
from heliopuddle.storage.hashing import count_hash_reads
from heliopuddle.storage.paths import SymlinkError

PAGE_SIZE = 1000
"""Rows read per query (keyset pages; SVC-17)."""
REMOVAL_PAGE_SIZE = 200
"""Copies looked up in the store before those that are gone are recorded."""
GONE = (FileNotFoundError, IsADirectoryError, NotADirectoryError, SymlinkError)
"""No file at a path: nothing, or now a folder or a link, there or above it."""


def _find_expired(ctx: AppContext, storage_location_id: int, now: datetime) -> list[int]:
    """Copies of the storage location whose operation expired (``uploads.find_expired``)."""
    uploads: Any = importlib.import_module("heliopuddle.server.models.uploads")
    with ctx.sessionmaker() as session:
        return [int(i) for i in uploads.find_expired(session, storage_location_id, now)]


def _repair_expired(copy_id: int, now: datetime) -> str:
    """Repair one expired operation (``upload.repair_expired``) and return its status."""
    upload: Any = importlib.import_module("heliopuddle.server.services.upload")
    result = upload.repair_expired(copy_id, now=now)
    status = getattr(result, "status", result)
    return str(getattr(status, "value", status))


def _advance(run: IndexRun, cursor: str) -> None:
    """Move the position past a handled row, unless failures follow each other."""
    run.handled(cursor)
    if run.save_due():
        run.confirm_storage()
        run.index_pass.cursor = run.position
        run.save()


# --- prune ----------------------------------------------------------------------


def prune(run: IndexRun) -> bool:
    """Drop copies that the storage location's patterns no longer select (SVC-32).

    Does nothing unless ``file_patterns_hash`` differs from
    ``patterns_applied_hash``. Only the catalogue changes; the store is never
    touched. The position is ``<last copy id>/<skipped so far>``: the applied
    hash is recorded only when nothing was skipped in the whole step.
    """
    ctx, loc = run.ctx, run.loc
    with ctx.sessionmaker() as session:
        if not index_db.patterns_unapplied(session, loc.storage_location_id):
            return True
    after, skipped = (int(n) for n in (run.index_pass.cursor or "0/0").split("/"))
    files_removed = 0
    done = True
    while done and (page := _prune_page(run, after)):
        for candidate in page:
            if run.out_of_time():
                done = False
                break
            if not run.patterns.selects(candidate.path):
                with ctx.write_session() as session:
                    outcome = index_db.prune_copy(
                        session, candidate.copy_id, generation=candidate.generation
                    )
                if outcome == "skipped":
                    skipped += 1
                    run.counts.skipped += 1
                else:
                    run.counts.pruned += 1
                    files_removed += outcome == "file_removed"
            after = candidate.copy_id
            _advance(run, f"{after}/{skipped}")
    if run.counts.pruned or skipped:
        get_run_logger().warning(
            "index: the file patterns of %s/%s no longer select %d copies, removed from the "
            "catalogue; this run removed %d files from the catalogue entirely (they stay in "
            "the store)%s",
            loc.project.project, loc.config.name, run.counts.pruned, files_removed,
            f"; {skipped} copies are owned or in transition and are left to the next index"
            if skipped else "",
        )  # fmt: skip
    if done and not skipped:
        with ctx.write_session() as session:
            index_db.set_patterns_applied(
                session, loc.storage_location_id, loc.config.paths.patterns_hash
            )
    return done


def _prune_page(run: IndexRun, after: int) -> list[index_db.PruneCandidate]:
    with run.ctx.sessionmaker() as session:
        return index_db.prune_candidates(
            session, run.loc.storage_location_id, after_id=after, limit=PAGE_SIZE
        )


# --- removals -------------------------------------------------------------------


def remove_gone(run: IndexRun) -> bool:
    """Record the copies that the listing did not show (SVC-03).

    Each is looked up in the store first: only "not found" counts as gone. With
    external changes accepted the copy becomes ``deleted`` (and the file is
    soft-deleted with its last copy), else ``missing``. Copies that the
    patterns do not select are left alone: they are excluded, not gone (SVC-31).

    A store that is not mounted looks like one whose files are all gone. So after
    each page is looked up, and before anything is recorded, the root must be
    there and hold something (SVC-35).
    """
    while page := _removal_page(run):
        gone: list[index_db.RemovalCandidate] = []
        done = True
        for candidate in page:
            if run.out_of_time():
                done = False
                break
            if run.patterns.selects(candidate.path) and _is_gone(run, candidate.path):
                gone.append(candidate)
            run.handled(str(candidate.copy_id))
        run.confirm_storage()  # a store that does not answer fails the run here
        if gone:
            run.require_files()
        for candidate in gone:
            try:
                _record_gone(run, candidate)
            except Exception as error:
                run.problem(candidate.path, error)
        run.confirm_storage()
        run.index_pass.cursor = run.position
        run.save()
        if not done:
            return False
    return True


def _removal_page(run: IndexRun) -> list[index_db.RemovalCandidate]:
    with run.ctx.sessionmaker() as session:
        return index_db.removal_candidates(
            session,
            run.loc.storage_location_id,
            run.index_pass.started_at,
            after_id=int(run.index_pass.cursor or 0),
            limit=REMOVAL_PAGE_SIZE,
            folders=run.folders,
        )


def _is_gone(run: IndexRun, path: str) -> bool:
    """Whether the store has no file at ``path``; a problem if it does not say."""
    try:
        run.store.info(path)
    except GONE:
        return True
    except Exception as error:
        run.problem(path, error)
    else:
        run.counts.skipped += 1
    return False


def _record_gone(run: IndexRun, candidate: index_db.RemovalCandidate) -> None:
    with run.ctx.write_session() as session:
        outcome = index_db.index_remove_copy(
            session,
            candidate.copy_id,
            before=run.index_pass.started_at,
            accept=run.loc.config.accept_external_changes,
            user=SYSTEM_USER,
            generation=candidate.generation,
        )
    if outcome == "removed":
        run.counts.removed += 1
    elif outcome == "missing":
        run.counts.missing += 1
    else:
        run.counts.skipped += 1


# --- repairs --------------------------------------------------------------------


def repair_expired(run: IndexRun) -> bool:
    """Repair the operations whose lease ran out (docs/design/operations.md)."""
    expired = _find_expired(run.ctx, run.loc.storage_location_id, utcnow())
    return _repair(run, [(copy_id, 0) for copy_id in expired])


def verify_pending(run: IndexRun) -> bool:
    """Verify the copies left ``pending`` for longer than ``index.reverify_after``."""
    return _repair(run, _stale(run, FileState.PENDING))


def retry_deleting(run: IndexRun) -> bool:
    """Retry the deletes left ``deleting`` for longer than ``index.reverify_after``."""
    return _repair(run, _stale(run, FileState.DELETING))


def _stale(run: IndexRun, state: FileState) -> list[tuple[int, int]]:
    older_than = run.index_pass.started_at - run.loc.project.index.reverify_after
    with run.ctx.sessionmaker() as session:
        return index_db.stale_copies(session, run.loc.storage_location_id, state, older_than)


def _repair(run: IndexRun, copies: list[tuple[int, int]]) -> bool:
    after = int(run.index_pass.cursor or 0)
    for copy_id, file_id in sorted(copies):
        if copy_id <= after:
            continue
        if run.out_of_time():
            return False
        with count_hash_reads() as reads:
            error = _repair_one(run, copy_id, file_id)
        run.counts.hashed_bytes += reads.bytes
        if error is None:
            run.succeeded()
        else:
            run.problem(_copy_path(run, copy_id), error)
        _advance(run, str(copy_id))
    return True


def _repair_one(run: IndexRun, copy_id: int, file_id: int) -> str | None:
    """Repair one copy as the current step does; what went wrong, or None."""
    phase, counts = run.index_pass.phase, run.counts
    if phase == "expired":
        try:
            status = _repair_expired(copy_id, utcnow())
        except Exception as error:
            return f"repairing an expired operation failed: {index_db.short_error(error)}"
        if status in ("repaired", "dropped"):
            counts.repaired += 1
        elif status == "not_owned_or_live":
            counts.skipped += 1
        else:
            return "repairing an expired operation did not complete"
        return None
    if phase == "pending":
        state = verify_file(copy_id, return_state=True)
        result = state.result(raise_on_failure=False) if state.is_completed() else None
        settled = result in (FileState.AVAILABLE, FileState.UNKNOWN) or not _still_awaits(
            run.ctx, copy_id, FileState.PENDING
        )
        what = "verifying a pending copy"
    else:
        state = delete_file(file_id, SYSTEM_USER, return_state=True)
        result = state.result(raise_on_failure=False) if state.is_completed() else None
        settled = result == FileState.DELETED
        what = "deleting it from the store"
    if not settled:
        return f"{what} did not complete"
    counts.reverified += 1
    return None


def _copy_path(run: IndexRun, copy_id: int) -> str:
    with run.ctx.sessionmaker() as session:
        return index_db.copy_path(session, copy_id) or f"copy {copy_id}"


def _still_awaits(ctx: AppContext, copy_id: int, state: FileState) -> bool:
    with ctx.sessionmaker() as session:
        return index_db.copy_awaits_repair(session, copy_id, state)
