"""What an index says while it works, and what it keeps saying afterwards (SVC-34, UI-17)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from heliopuddle.config.models import RecentIndexConfig
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import FileStorageLocation, utcnow
from heliopuddle.server.models import index as index_db
from heliopuddle.server.models.index import index_problem_count
from heliopuddle.server.schemas import FileState
from heliopuddle.server.services import index_diff, index_run
from heliopuddle.server.services.index import index
from heliopuddle.server.services.index_status import index_status
from heliopuddle.storage import StorageLocation, backends
from heliopuddle.storage.hashing import CHUNK_SIZE
from heliopuddle.storage.redact import register_secret
from tests.unit._index_helpers import (
    items_per_run,
    next_run,
    progress_row,
    put,
    run_to_the_end,
    stores,
    successors,
)

_FIXTURES = (stores, items_per_run, successors)  # referenced so ruff sees the imports used

pytestmark = [pytest.mark.req("SVC-34"), pytest.mark.usefixtures("inline_prefect")]


@pytest.fixture
def root(stores: dict[str, Path]) -> Path:
    return stores["primary"]


@pytest.fixture
def saves(ctx: AppContext, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """Step and bytes read at every save; it is always time to save again."""
    seen: list[tuple[str, int]] = []
    real = index_db.save_index_pass

    def save(session: Any, storage_location_id: int, index_pass: Any, *args: Any) -> None:
        seen.append((index_pass.phase, index_pass.counts.hashed_bytes))
        real(session, storage_location_id, index_pass, *args)

    monkeypatch.setattr(index_db, "save_index_pass", save)
    monkeypatch.setattr(index_run, "SAVE_EVERY_S", 0.0)
    return seen


def test_progress_is_saved_while_one_large_file_is_read(
    root: Path, saves: list[tuple[str, int]]
) -> None:
    size = 2 * CHUNK_SIZE + 1
    put(root, "large.dat", b"x" * size)
    index.fn("demo", "primary")
    during = {read for phase, read in saves if phase == "files"}
    assert any(0 < read < size for read in during)


def test_the_position_follows_files_that_each_take_long_to_read(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(6):
        put(root, f"{i}.dat", b"%d" % i)
    clock = [0.0]
    positions: list[str | None] = []
    real = StorageLocation.md5

    def md5(self: StorageLocation, path: str) -> str:
        row = progress_row(ctx)
        positions.append(row and row.cursor)
        clock[0] += 60  # each file takes a minute
        return real(self, path)

    monkeypatch.setattr(index_run, "monotonic", lambda: clock[0])
    monkeypatch.setattr(StorageLocation, "md5", md5)
    index.fn("demo", "primary")
    assert positions == ["", "0.dat", "1.dat", "2.dat", "3.dat", "4.dat"]


def test_progress_is_saved_while_a_pending_copy_is_verified(
    ctx: AppContext, root: Path, saves: list[tuple[str, int]]
) -> None:
    size = 2 * CHUNK_SIZE + 1
    put(root, "large.dat", b"x" * size)
    index.fn("demo", "primary")
    with ctx.write_session() as session:
        copy = session.query(FileStorageLocation).one()
        copy.state = FileState.PENDING
        copy.updated_at = utcnow() - timedelta(days=30)
    saves.clear()
    summary = index.fn("demo", "primary")
    assert (summary.reverified, summary.failed, summary.hashed_bytes) == (1, 0, size)
    assert any(0 < read < size for phase, read in saves if phase == "pending")


@pytest.mark.req("SVC-23")
def test_folders_without_files_are_progress_and_stop_at_the_time_limit(
    ctx: AppContext, root: Path, successors: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(12):
        (root / f"empty/{i:02}/deeper").mkdir(parents=True)
    put(root, "empty/zz/last.dat", b"x")
    ctx.settings.index_max_run_time = timedelta(seconds=240)
    clock = [0.0]
    listed: list[str] = []
    real = backends.list_dir

    def list_dir(fs: Any, path: str) -> Any:
        clock[0] += 60
        listed.append(path.removeprefix(str(root)).strip("/"))
        return real(fs, path)

    monkeypatch.setattr(index_run, "monotonic", lambda: clock[0])
    monkeypatch.setattr(backends, "list_dir", list_dir)
    first = index.fn("demo", "primary")
    row = progress_row(ctx)
    assert first.remaining and row is not None
    assert row.status == "waiting" and (row.cursor or "").startswith("empty/")
    assert len(listed) <= 7
    runs = run_to_the_end(first)
    assert runs[-1].added == 1
    # Only the folders above the position are listed again.
    below = [path for path in listed if path.count("/") >= 1]
    assert len(below) <= 25 + 2 * len(runs)


@pytest.mark.req("SVC-23")
def test_removals_and_repairs_stop_at_the_time_limit_and_go_on(
    ctx: AppContext, root: Path, items_per_run: Any
) -> None:
    for i in range(12):
        put(root, f"gone/{i:02}.dat", b"%d" % i)
        put(root, f"pending/{i:02}.dat", b"p%d" % i)
    index.fn("demo", "primary")
    for i in range(12):
        (root / f"gone/{i:02}.dat").unlink()
    with ctx.write_session() as session:
        for copy in session.query(FileStorageLocation).all():
            if copy.file.path.startswith("pending/"):
                copy.state = FileState.PENDING
                copy.updated_at = utcnow() - timedelta(days=30)
    items_per_run(5)
    phases: list[str | None] = []
    summary = index.fn("demo", "primary")
    while summary.remaining:
        row = progress_row(ctx)
        assert row is not None
        phases.append(row.phase)
        summary = next_run(summary)
    assert (summary.removed, summary.reverified, summary.failed) == (12, 12, 0)
    assert phases.count("removals") >= 2 and phases.count("pending") >= 1


def test_a_finished_index_gives_the_next_one_something_to_compare_with(
    ctx: AppContext, root: Path, items_per_run: Any
) -> None:
    for i in range(20):
        put(root, f"{i:02}.dat", b"%d" % i)
    index.fn("demo", "primary")
    items_per_run(10)
    assert index.fn("demo", "primary").remaining
    row = progress_row(ctx)
    status = index_status(row, ctx.projects["demo"].index, ctx.settings)
    assert status.percent == 50
    assert status.updated_at is not None and utcnow() - status.updated_at < timedelta(minutes=1)


# --- problems stay until everything was looked at again -----------------------------------


def _day() -> str:
    return f"science/{datetime.now(UTC):%Y/%m/%d}"


@pytest.fixture
def one_bad_file(ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx.projects["demo"].index.recent = RecentIndexConfig(folders=["science/{date:%Y/%m/%d}"])
    put(root, "old/locked.dat", b"x")
    put(root, f"{_day()}/new.dat", b"x")
    real = StorageLocation.md5

    def md5(self: StorageLocation, path: str) -> str:
        if path == "old/locked.dat":
            raise PermissionError("access denied")
        return real(self, path)

    monkeypatch.setattr(StorageLocation, "md5", md5)
    monkeypatch.setattr(index_diff.HashingStore, "md5", md5)


@pytest.mark.req("SVC-35")
@pytest.mark.usefixtures("one_bad_file")
def test_a_recent_index_does_not_hide_the_problems_of_the_whole_one(ctx: AppContext) -> None:
    assert index.fn("demo", "primary").failed == 1
    assert index.fn("demo", "primary", "recent").failed == 0
    row = progress_row(ctx)
    assert index_problem_count(row) == 1
    status = index_status(row, ctx.projects["demo"].index, ctx.settings)
    assert status.last is not None and status.last.scope == "recent"
    assert status.last_all is not None
    assert [p.path for p in status.last_all.problems] == ["old/locked.dat"]
    hidden = index_status(row, None, ctx.settings, show_errors=False)
    assert hidden.last_all is not None and hidden.last_all.problems[0].error == ""


@pytest.mark.req("STO-16", "SVC-35")
def test_secrets_in_backend_errors_are_not_kept(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register_secret("signature-0123456789")
    put(root, "a.dat", b"x")

    def md5(self: StorageLocation, path: str) -> str:
        raise OSError("sftp://bob:pw12345@host/a.dat?sig=signature-0123456789")

    monkeypatch.setattr(index_diff.HashingStore, "md5", md5)
    assert index.fn("demo", "primary").failed == 1
    row = progress_row(ctx)
    assert row is not None
    assert "sftp://bob:" in str(row.last_result)
    assert "pw12345" not in str(row.last_result)
    assert "signature-0123456789" not in str(row.last_result)


# --- what used to stop an index -----------------------------------------------------------


@pytest.mark.req("SVC-35")
def test_an_unreadable_recent_folder_does_not_block_the_others(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx.projects["demo"].index.recent = RecentIndexConfig(folders=["locked", "z"])
    put(root, "locked/a.dat", b"x")
    put(root, "z/b.dat", b"x")
    real = backends.list_dir

    def list_dir(fs: Any, path: str) -> Any:
        if path.endswith("/locked"):
            raise PermissionError("no access")
        return real(fs, path)

    monkeypatch.setattr(backends, "list_dir", list_dir)
    summary = index.fn("demo", "primary", "recent")
    assert (summary.added, summary.failed, summary.remaining) == (1, 1, False)


@pytest.mark.req("SVC-35")
def test_a_store_that_cannot_be_opened_shows_as_failed(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(root, "a.dat", b"x")
    index.fn("demo", "primary")

    def refuse(*args: Any) -> Any:
        raise ConnectionError("no route to host")

    monkeypatch.setattr(index_run, "open_location", refuse)
    with pytest.raises(Exception, match="no route to host"):
        index.fn("demo", "primary")
    status = index_status(progress_row(ctx), None, ctx.settings)
    assert status.state == "failed" and "no route to host" in (status.error or "")
