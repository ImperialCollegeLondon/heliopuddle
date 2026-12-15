"""The tail of a full index: removals, expired-operation repair, stale copies.

Run only after the listing chain finishes, in bounded keyset phases that save
their position in the checkpoint (docs/design/indexing.md).
"""

from __future__ import annotations

import importlib
from datetime import datetime
from typing import Any, Literal

from prefect import get_run_logger

from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import utcnow
from heliopuddle.server.models import index as index_db
from heliopuddle.server.schemas import FileState
from heliopuddle.server.services.delete import delete_file
from heliopuddle.server.services.index_models import RemovalCandidate, RemovalResult
from heliopuddle.server.services.index_names import SYSTEM_USER
from heliopuddle.server.services.index_run import IndexRun
from heliopuddle.server.services.index_tasks import index_removals
from heliopuddle.server.services.verify import verify_file
from heliopuddle.storage.hashing import count_hash_reads

REMOVAL_PAGE_SIZE = 1000
"""Removal candidates read per query (keyset pages; SVC-17)."""

PRUNE_PAGE_SIZE = 1000
"""Copy rows read per query in the prune phase (keyset pages; SVC-17)."""

PRUNE_PREFIX = "//prune/"
"""Checkpoint path of a chain paused in the prune phase: ``//prune/<last copy id>/<skipped>``.

Unlike the repair phases (``//<phase>/<id>``), it comes before the listing, so a
listing cursor or an empty path (the prune finished) never re-enters it."""


RepairStatus = Literal["not_owned_or_live", "repaired", "dropped", "incomplete"]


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


# --- flows ----------------------------------------------------------------------


def prune_phase(run: IndexRun) -> bool:
    """Prune copies the storage location's patterns no longer select (SVC-32).

    The first phase of a full chain, before listing. It runs only for a fresh
    chain (no checkpoint path) or one paused inside it
    (``//prune/<last copy id>/<skipped so far>``), and only while
    ``file_patterns_hash`` differs from ``patterns_applied_hash``, so a nightly full
    index with unchanged patterns scans nothing. Copy rows are read in keyset
    pages by copy id, bounded by the run's budget, and the position is saved in the
    checkpoint. Only the catalogue changes; the store is never touched. The
    applied hash is recorded only when nothing was skipped in the whole phase.

    Returns:
        True if the budget ran out and work remains (the checkpoint says where).
    """
    ctx, loc, checkpoint = run.ctx, run.loc, run.checkpoint
    path = checkpoint.path
    if not (path is None or path.startswith(PRUNE_PREFIX)):
        return False
    with ctx.sessionmaker() as session:
        unapplied = index_db.patterns_unapplied(session, loc.storage_location_id)
    if not unapplied:
        checkpoint.path = "" if path else path
        return False
    after, skipped = (int(n) for n in path[len(PRUNE_PREFIX) :].split("/")) if path else (0, 0)
    # Judge by the patterns only: a project_subfolder change has its own reset.
    patterns = loc.config.paths.patterns_only
    files_removed = 0
    paused = False
    while page := _prune_page(run, after):
        if run.budget.exhausted:
            paused = True
            break
        for candidate in page:
            after = candidate.copy_id
            if patterns.selects(candidate.path):
                continue
            with ctx.write_session() as session:
                outcome = index_db.prune_copy(
                    session, candidate.copy_id, generation=candidate.generation
                )
            if outcome == "skipped":
                skipped += 1
                run.summary.skipped += 1
            else:
                run.summary.pruned += 1
                files_removed += outcome == "file_removed"
        run.budget.files += len(page)
        run.summary.processed += len(page)
        checkpoint.path = f"{PRUNE_PREFIX}{after}/{skipped}"
        run.save()
    _log_pruned(run, files_removed, skipped, paused)
    if paused:
        checkpoint.path = f"{PRUNE_PREFIX}{after}/{skipped}"
        return True
    checkpoint.path = ""  # the listing starts only now
    if not skipped:
        with ctx.write_session() as session:
            index_db.set_patterns_applied(
                session, loc.storage_location_id, loc.config.paths.patterns_hash
            )
    return False


def _prune_page(run: IndexRun, after: int) -> list[index_db.PruneCandidate]:
    limit = PRUNE_PAGE_SIZE
    if (maximum := run.budget.limits.max_files) is not None:
        limit = min(limit, max(1, maximum - run.budget.files))
    with run.ctx.sessionmaker() as session:
        return index_db.prune_candidates(
            session, run.loc.storage_location_id, after_id=after, limit=limit
        )


def _log_pruned(run: IndexRun, files_removed: int, skipped: int, paused: bool) -> None:
    if not (run.summary.pruned or skipped):
        return
    get_run_logger().warning(
        "index: the file patterns of %s/%s no longer select %d copies, removed from the "
        "catalogue%s; "
        "%d files were removed from the catalogue entirely (they stay in the store)%s",
        run.loc.project.project,
        run.loc.config.name,
        run.summary.pruned,
        " so far" if paused else "",
        files_removed,
        f"; {skipped} copies are owned or in transition and are retried by the next full index"
        if skipped
        else "",
    )


def _removal_page(run: IndexRun, after: int) -> list[index_db.RemovalCandidate]:
    with run.ctx.sessionmaker() as session:
        return index_db.removal_candidates(
            session,
            run.loc.storage_location_id,
            run.checkpoint.started_at,
            after_id=after,
            limit=min(REMOVAL_PAGE_SIZE, run.batch_size()),
        )


def _removals(run: IndexRun, after: int) -> bool:
    """Record copies the listing did not see; True if the budget ran out first.

    Copies that the patterns do not select are not candidates: they are
    absent from the listing because they are excluded, not gone (SVC-31).
    """
    loc, checkpoint = run.loc, run.checkpoint
    while page := _removal_page(run, after):
        selected = [c for c in page if run.patterns.selects(c.path)]
        if not selected:
            after = page[-1].copy_id
            continue
        if run.budget.exhausted:
            checkpoint.path = f"//removals/{after}"
            return True
        state = index_removals(
            loc.project.project,
            loc.config.name,
            [
                RemovalCandidate(copy_id=c.copy_id, generation=c.generation, path=c.path)
                for c in selected
            ],
            checkpoint.started_at,
            batch_limits=run.budget.remaining(),
            return_state=True,
        )
        if not state.is_completed():
            run.failed.append(f"removals {selected[0].copy_id}: {state.message}")
            return False
        result: RemovalResult = state.result()
        run.summary.add(result)
        run.budget.files += result.processed
        after = result.cursor_id
        checkpoint.path = f"//removals/{after}"
        run.save()
    return False


def finish_full(run: IndexRun) -> bool:
    """Repair/remove in bounded keyset phases, only after the listing chain finishes."""
    ctx, loc, checkpoint = run.ctx, run.loc, run.checkpoint
    phase, after = "expired", 0
    if (checkpoint.path or "").startswith("//"):
        phase, value = (checkpoint.path or "")[2:].split("/", 1)
        after = int(value)
    phases = ("expired", "removals", "pending", "deleting")
    for current in phases[phases.index(phase) :]:
        after = after if current == phase else 0
        if current == "removals":
            if _removals(run, after) or run.failed:
                return not run.failed
            continue
        now = utcnow()
        if current == "expired":
            candidates = [(id, 0) for id in _find_expired(ctx, loc.storage_location_id, now)]
        else:
            with ctx.sessionmaker() as session:
                candidates = index_db.stale_copies(
                    session,
                    loc.storage_location_id,
                    FileState.PENDING if current == "pending" else FileState.DELETING,
                    checkpoint.started_at - loc.project.index.reverify_after,
                )
        for copy_id, file_id in candidates:
            if copy_id <= after:
                continue
            if run.budget.exhausted:
                checkpoint.path = f"//{current}/{after}"
                return True
            with count_hash_reads() as reads:
                _repair_one(run, current, copy_id, file_id, now)
            run.budget.bytes += reads.bytes
            run.summary.hashed_bytes += reads.bytes
            run.budget.files += 1
            run.summary.processed += 1
            after = copy_id
            checkpoint.path = f"//{current}/{after}"
            run.save()
    return False


def _repair_one(run: IndexRun, phase: str, copy_id: int, file_id: int, now: datetime) -> None:
    summary, ctx = run.summary, run.ctx
    if phase == "expired":
        try:
            status = _repair_expired(copy_id, now)
        except Exception:
            get_run_logger().exception("index: repairing copy %s failed", copy_id)
            status = "incomplete"
        if status in ("repaired", "dropped"):
            summary.repaired += 1
        elif status == "not_owned_or_live":
            summary.skipped += 1
        else:
            summary.repair_failed += 1
    elif phase == "pending":
        state = verify_file(copy_id, return_state=True)
        result = state.result(raise_on_failure=False) if state.is_completed() else None
        if result in (FileState.AVAILABLE, FileState.UNKNOWN) or not _still_awaits(
            ctx, copy_id, FileState.PENDING
        ):
            summary.reverified += 1
        else:
            summary.repair_failed += 1
    else:
        state = delete_file(file_id, SYSTEM_USER, return_state=True)
        result = state.result(raise_on_failure=False) if state.is_completed() else None
        if result == FileState.DELETED:
            summary.reverified += 1
        else:
            summary.repair_failed += 1


def _still_awaits(ctx: AppContext, copy_id: int, state: FileState) -> bool:
    with ctx.sessionmaker() as session:
        return index_db.copy_awaits_repair(session, copy_id, state)
