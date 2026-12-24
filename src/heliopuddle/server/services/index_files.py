"""The main step of an index: list the store and compare every file with the DB (SVC-03).

Files are looked up in the DB a page at a time, then handled one by one: the
diff rules are in ``index_diff.py`` and docs/design/indexing.md.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

from prefect import get_run_logger
from sqlalchemy import select

from heliopuddle.server.database.orm import File, utcnow
from heliopuddle.server.models import index as index_db
from heliopuddle.server.schemas import FileState
from heliopuddle.server.services.index_diff import (
    NOT_DIFFED,
    count_outcome,
    flag_unreadable,
    index_known,
    index_new,
    index_recheck,
)
from heliopuddle.server.services.index_models import StorageUnavailableError, UnreadableFileError
from heliopuddle.server.services.index_run import IndexRun
from heliopuddle.server.services.index_sweep import sweep_temp_file
from heliopuddle.storage.location import TEMP_SUFFIX, ListEntry

_Unreadable = tuple[ListEntry, index_db.IndexTarget | None, BaseException]

PAGE_SIZE = 500
"""Files looked up in the DB at once. Bounds every statement of this step."""


class _TimeUp(Exception):
    """The run's time was up between two folders."""


def index_files(run: IndexRun) -> bool:
    """Compare every listed file with the DB; False if the run's time was up first.

    The listing starts right after the saved position. The position moves past
    a file once the file is settled, whatever the outcome: a file that failed
    or is still being written is left to the next index.
    """
    page = _Page(run)
    last = run.index_pass.cursor

    def next_folder(position: str) -> None:
        # Many folders may hold no files: they are progress too, and take time.
        if (run.save_due() or run.out_of_time()) and not page.process(position):
            raise _TimeUp

    try:
        for entry in _listing(run, next_folder):
            last = entry.path
            if run.store.selects(entry.path):
                page.entries.append(entry)
            else:
                run.counts.excluded += 1
            if (len(page.entries) >= PAGE_SIZE or run.save_due()) and not page.process(last):
                return False
        return page.process(last, final=True)
    except _TimeUp:
        return False
    except StorageUnavailableError:
        page.save_settled()  # what was handled before it went away
        raise


def _listing(run: IndexRun, next_folder: Callable[[str], None]) -> Iterator[ListEntry]:
    after = run.index_pass.cursor
    for folder in run.folders:
        files = run.store.list_files(
            folder, after=after, on_error=run.problem, on_folder=next_folder
        )
        while True:
            try:
                entry = next(files, None)
            except (StorageUnavailableError, _TimeUp):
                raise
            except Exception as error:  # the root's: those of folders and files go to on_error
                run.storage_failed(error)
                return  # not created yet
            if entry is None:
                break
            yield entry


class _Page:
    """Listed files waiting to be compared, and what was seen but not yet saved."""

    def __init__(self, run: IndexRun) -> None:
        self.run = run
        self.entries: list[ListEntry] = []
        self.unsettled = 0  # files handled after run.position, during a streak of failures
        # A copy changed meanwhile has a new generation, so marking it as seen
        # leaves it alone.
        self.seen: list[tuple[int, int]] = []
        self.changed: list[str] = []
        # Files that could not be read: first since the last file that settled, then
        # those that are known not to be the storage location's fault.
        self.doubtful: list[_Unreadable] = []
        self.unreadable: list[_Unreadable] = []
        self.started = utcnow()

    def process(self, last: str, *, final: bool = False) -> bool:
        """Handle the waiting files; False if the run's time is up.

        Args:
            last: the last listed path, which may be an excluded file after the
                last waiting one.
            final: nothing is listed after these files.
        """
        run, entries = self.run, self.entries
        self.entries = []
        self.started = utcnow()
        targets: dict[str, index_db.IndexTarget] = {}
        if entries:
            with run.ctx.sessionmaker() as session:
                targets = index_db.get_index_targets(
                    session,
                    run.loc.project_id,
                    run.loc.storage_location_id,
                    [e.path for e in entries],
                )
        for entry in entries:
            if run.out_of_time():
                self.save()
                return False
            self._handle(entry, targets.get(entry.path))
            self.unsettled += 1
            self._handled(entry.path)
            if run.save_due():
                self.save()
        self._handled(last)
        self.save()
        return final or not run.out_of_time()

    def _handled(self, path: str) -> None:
        if self.run.handled(path):
            self._settle()

    def _settle(self) -> None:
        self.run.counts.listed += self.unsettled
        self.unsettled = 0
        self.unreadable += self.doubtful
        self.doubtful = []

    def save(self) -> None:
        """Save everything handled so far, once the storage location is known to answer."""
        self.run.confirm_storage()
        self._settle()
        self.save_settled()

    def save_settled(self) -> None:
        """Mark the copies as seen, tell the rules what changed, save the position."""
        run = self.run
        for entry, target, error in self.unreadable:
            seen_at = run.index_pass.started_at
            if flag_unreadable(run.ctx, run.loc, entry, target, error, seen_at):
                self.changed.append(entry.path)
                run.counts.unknown += 1
        self.unreadable = []
        if self.seen:
            with run.ctx.write_session() as session:
                index_db.touch_copies(session, self.seen, run.index_pass.started_at)
            self.seen = []
        if self.changed:
            self._notify_rules()
            self.changed = []
        run.index_pass.cursor = run.position
        run.save()

    def _handle(self, entry: ListEntry, target: index_db.IndexTarget | None) -> None:
        run = self.run
        now, settle_time = utcnow(), run.loc.project.index.settle_time
        # A time further ahead is a wrong clock's: waiting for it would take forever.
        settling = entry.mtime is not None and abs(now - entry.mtime) < settle_time
        try:
            if entry.path.endswith(TEMP_SUFFIX):
                self._sweep(entry, settling)
            else:
                if target is not None and target.copy_id is not None:
                    self.seen.append((target.copy_id, target.generation or 0))
                if settling or self._leave_alone(target):
                    run.counts.skipped += 1
                elif not _unchanged(entry, target):
                    self._compare(entry, target)
        except UnreadableFileError as error:
            cause = error.__cause__ or error
            self.doubtful.append((entry, target, cause))
            run.problem(entry.path, cause)
        except Exception as error:
            run.problem(entry.path, error)

    @staticmethod
    def _leave_alone(target: index_db.IndexTarget | None) -> bool:
        """True if an operation owns the copy, or its state is not the index's to change."""
        return target is not None and (
            target.is_owned(utcnow())
            or (target.copy_state in NOT_DIFFED and not target.awaits_recheck)
        )

    def _compare(self, entry: ListEntry, target: index_db.IndexTarget | None) -> None:
        run = self.run
        args = (run.ctx, run.loc, run.store, entry)
        seen_at = run.index_pass.started_at
        if target is None:
            outcome = index_new(*args, seen_at)
        elif target.awaits_recheck or (
            target.problem and not run.loc.config.accept_external_changes
        ):
            outcome = index_recheck(*args, target, seen_at)
        else:
            outcome = index_known(*args, target, seen_at)
        count_outcome(run.counts, outcome)
        if outcome != "skipped":
            self.changed.append(entry.path)

    def _sweep(self, entry: ListEntry, settling: bool) -> None:
        run = self.run
        if not settling:
            outcome = sweep_temp_file(
                run.ctx,
                run.store,
                project_id=run.loc.project_id,
                storage_location_id=run.loc.storage_location_id,
                path=entry.path,
            )
            if outcome != "left":
                run.counts.swept += 1
                return
        run.counts.skipped += 1

    def _notify_rules(self) -> None:
        """Trigger the rules that match the committed changes (best effort)."""
        from heliopuddle.server.services.rule_control import notify_file_changes

        ctx, project = self.run.ctx, self.run.loc.project.project
        try:
            notify_file_changes(ctx, project, self._changed_file_ids())
        except Exception:
            get_run_logger().exception(
                "index: notifying rules of committed changes in %s failed", project
            )

    def _changed_file_ids(self) -> list[int]:
        """The changed files, and the files of their series whose latest flag moved."""
        with self.run.ctx.sessionmaker() as session:
            changed = select(File.id).where(
                File.project_id == self.run.loc.project_id,
                File.path.in_(self.changed),
                File.deleted_at.is_(None),
            )
            series = select(File.series_id).where(File.id.in_(changed))
            return list(
                session.scalars(
                    select(File.id)
                    .where(
                        (File.id.in_(changed))
                        | (File.series_id.in_(series) & (File.updated_at >= self.started))
                    )
                    .order_by(File.id)
                )
            )


def _unchanged(entry: ListEntry, target: index_db.IndexTarget | None) -> bool:
    return (
        target is not None
        and target.copy_state in (FileState.AVAILABLE, FileState.UNKNOWN)
        and target.copy_size == entry.size
        and target.copy_mtime == entry.mtime
        and not target.problem
    )
