"""What an index does with files that fail, and what it says meanwhile (SVC-34, SVC-35)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import File, FileStorageLocation, utcnow
from heliopuddle.server.models import index as index_db
from heliopuddle.server.services import index_files, index_run
from heliopuddle.server.services.index import index
from heliopuddle.server.services.index_models import StorageUnavailableError
from heliopuddle.storage import StorageLocation, backends
from heliopuddle.storage.location import FileInfo
from tests.unit._index_helpers import (
    items_per_run,
    progress_row,
    put,
    run_to_the_end,
    stores,
    successors,
)

_FIXTURES = (stores, items_per_run, successors)  # referenced so ruff sees the imports used

pytestmark = [pytest.mark.req("SVC-23"), pytest.mark.usefixtures("inline_prefect")]

Limit = Callable[[int], None]


@pytest.fixture
def root(stores: dict[str, Path]) -> Path:
    return stores["primary"]


def db_paths(ctx: AppContext, *, live: bool = True) -> set[str]:
    with ctx.sessionmaker() as session:
        stmt = select(File.path)
        return set(session.scalars(stmt.where(File.deleted_at.is_(None)) if live else stmt))


# --- problems ---------------------------------------------------------------------------


@pytest.fixture
def denied(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """Paths whose content cannot be read."""
    paths: set[str] = set()
    real = StorageLocation.md5

    def md5(self: StorageLocation, path: str) -> str:
        if path in paths:
            raise PermissionError(f"access denied: {path}")
        return real(self, path)

    monkeypatch.setattr(StorageLocation, "md5", md5)
    return paths


@pytest.mark.req("SVC-35")
def test_unreadable_files_do_not_stop_the_index(
    ctx: AppContext, root: Path, denied: set[str], items_per_run: Limit
) -> None:
    paths = [f"{i:02}.dat" for i in range(40)]
    for path in paths:
        put(root, path, b"x")
    denied |= set(paths[5:21])  # more in a row than CHECK_STORAGE_AFTER
    items_per_run(7)

    last = run_to_the_end()[-1]

    assert (last.listed, last.added, last.failed) == (40, 24, 16)
    row = progress_row(ctx)
    assert row is not None and row.last_result is not None
    assert [p["path"] for p in row.last_result["problems"]] == paths[5:21]
    denied.clear()
    ctx.settings.index_max_run_time = timedelta(hours=1)
    assert index.fn("demo", "primary").changed == 16  # known, but not read before


@pytest.mark.req("SVC-35")
def test_a_storage_location_that_stops_answering_fails_the_run_not_its_files(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = [f"{i:02}.dat" for i in range(30)]
    for path in paths:
        put(root, path, b"x")
    real = StorageLocation.info

    def info(self: StorageLocation, path: str) -> FileInfo:
        if path in paths[4:]:
            raise OSError("server has gone away")
        return real(self, path)

    checks: list[str] = []

    def down(self: StorageLocation) -> bool:
        checks.append("root")
        if len(checks) > 1:  # it goes away after the run has begun
            raise OSError("server has gone away")
        return True

    with monkeypatch.context() as patch:
        patch.setattr(StorageLocation, "info", info)
        patch.setattr(StorageLocation, "check_root", down)
        with pytest.raises(StorageUnavailableError, match=r"demo/primary.*gone away"):
            index.fn("demo", "primary")
    row = progress_row(ctx)
    assert row is not None and row.counts is not None
    assert (row.status, row.cursor) == ("failed", "03.dat")  # before the first failure
    assert (row.counts["failed"], row.problems) == (0, [])
    assert index.fn("demo", "primary").added == 30


@pytest.mark.req("SVC-35")
def test_a_folder_that_cannot_be_listed_is_a_problem_and_its_files_are_kept(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for path in ("a/1.dat", "locked/2.dat", "z/3.dat"):
        put(root, path, b"x")
    index.fn("demo", "primary")
    put(root, "z/new.dat", b"x")
    real = backends.list_dir

    def flaky(fs: Any, path: str) -> Any:
        if path.endswith("/locked"):
            raise PermissionError("no access")
        return real(fs, path)

    monkeypatch.setattr(backends, "list_dir", flaky)
    summary = index.fn("demo", "primary")
    assert (summary.added, summary.failed, summary.removed) == (1, 1, 0)
    assert db_paths(ctx) == {"a/1.dat", "locked/2.dat", "z/3.dat", "z/new.dat"}


@pytest.mark.req("SVC-35")
def test_a_root_that_cannot_be_listed_fails_the_run(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(fs: Any, path: str) -> Any:
        raise PermissionError("no access")

    monkeypatch.setattr(backends, "list_dir", down)
    with pytest.raises(StorageUnavailableError, match="no access"):
        index.fn("demo", "primary")


@pytest.mark.req("SVC-34", "SVC-35")
def test_only_the_first_problems_are_kept_and_each_once() -> None:
    index_pass = index_db.IndexPass(scope="all", started_at=utcnow())
    for i in range(150):
        index_pass.add_problem(f"{i}", "x" * 1000)
    index_pass.add_problem("0", "again")
    assert index_pass.counts.failed == 150
    assert len(index_pass.problems) == index_db.MAX_PROBLEMS == 100
    assert len(index_pass.problems[0].error) == 300
    index_pass.forget_problems(60)
    assert (index_pass.counts.failed, len(index_pass.problems)) == (90, 90)


# --- progress while it runs -------------------------------------------------------------


@pytest.mark.req("SVC-34")
def test_progress_is_visible_while_files_are_hashed(
    ctx: AppContext, root: Path, items_per_run: Limit, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(20):
        put(root, f"{i:02}.dat", b"0123456789")
    items_per_run(1000)
    seen: list[tuple[str | None, str | None, int]] = []
    real = StorageLocation.md5

    def md5(self: StorageLocation, path: str) -> str:
        row = progress_row(ctx)
        assert row is not None and row.counts is not None
        seen.append((row.status, row.phase, row.counts["listed"]))
        return real(self, path)

    monkeypatch.setattr(StorageLocation, "md5", md5)
    index.fn("demo", "primary")
    assert {s[:2] for s in seen} == {("running", "files")}
    assert [n for _, _, n in seen][-1] >= 15  # at most five seconds old


@pytest.mark.req("SVC-23", "SVC-34")
def test_hashed_bytes_are_what_was_read(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(root, "a.dat", b"0123456789")
    put(root, "b.dat", b"01234")
    assert index.fn("demo", "primary").hashed_bytes == 15
    assert index.fn("demo", "primary").hashed_bytes == 0  # unchanged: not read


@pytest.mark.req("SVC-17", "SVC-35")
@pytest.mark.parametrize("count", [0, 1, 500, 501, 1203])
def test_touching_many_copies_is_done_in_bounded_statements(
    ctx: AppContext, root: Path, count: int
) -> None:
    from sqlalchemy import event, insert

    from heliopuddle.server.models.index.copies import TOUCH_CHUNK

    put(root, "a.dat", b"a")
    index.fn("demo", "primary")
    with ctx.write_session() as session:
        file = session.scalars(select(File)).one()
        if count:
            files = [
                {
                    "id": i + 10,
                    "project_id": file.project_id,
                    "series_id": file.series_id,
                    "path": f"{i}",
                    "name": f"{i}",
                    "size": 1,
                    "hash": "0" * 32,
                }
                for i in range(count)
            ]
            session.execute(insert(File), files)
            session.execute(
                insert(FileStorageLocation),
                [
                    {
                        "id": f["id"],
                        "file_id": f["id"],
                        "storage_location_id": 1,
                        "state": "available",
                        "generation": 1,
                    }
                    for f in files
                ],
            )
    statements: list[int] = []

    def capture(_c: Any, _cur: Any, statement: str, parameters: Any, *_: Any) -> None:
        if statement.startswith("UPDATE"):
            statements.append(len(parameters))

    seen_at = utcnow()
    event.listen(ctx.engine, "before_cursor_execute", capture)
    try:
        with ctx.write_session() as session:
            index_db.touch_copies(session, [(i + 10, 1) for i in range(count)], seen_at)
    finally:
        event.remove(ctx.engine, "before_cursor_execute", capture)
    assert len(statements) == -(-count // TOUCH_CHUNK)
    with ctx.sessionmaker() as session:
        touched = session.scalars(
            select(FileStorageLocation.id).where(FileStorageLocation.last_seen_at == seen_at)
        ).all()
    assert len(touched) == count


# --- resumable listing ------------------------------------------------------------------


@pytest.mark.req("SVC-17", "SVC-23")
def test_listing_can_continue_after_any_path(tmp_path: Path) -> None:
    for path in ("m.dat", "a/1", "a/b/2", "a/b.c/3", "a-b/4", "a.b", "z/y/x/5", "z/6", "é/7"):
        put(tmp_path / "s", path, b"x")
    store = StorageLocation(f"file://{tmp_path / 's'}")
    everything = [e.path for e in store.list_files()]
    assert everything[:2] == ["a.b", "m.dat"] and len(everything) == 9
    for position, path in enumerate(everything):
        assert [e.path for e in store.list_files(after=path)] == everything[position + 1 :]
    assert everything[2:4] == ["a/1", "a/b/2"]
    assert [e.path for e in store.list_files(after="a/zzz")] == everything[3:]
    assert [e.path for e in store.list_files("a", after="a/1")] == ["a/b/2", "a/b.c/3"]


@pytest.mark.req("SVC-24")
def test_rules_are_told_of_the_changes_after_they_are_committed(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from heliopuddle.config.models import VersionRule
    from heliopuddle.server.services import rule_control

    ctx.projects["demo"].versioning = [
        VersionRule(paths=["**"], extraction_pattern=r"_v(?P<version>\d+)\.dat$")
    ]
    calls: list[dict[str, bool]] = []

    def notify(context: AppContext, project: str, file_ids: Iterator[int]) -> None:
        with ctx.sessionmaker() as session:
            rows = session.scalars(select(File).where(File.id.in_(list(file_ids))))
            calls.append({f.path: f.is_latest for f in rows})

    monkeypatch.setattr(rule_control, "notify_file_changes", notify)
    put(root, "data_v1.dat", b"1")
    index.fn("demo", "primary")
    put(root, "data_v2.dat", b"2")
    index.fn("demo", "primary")
    index.fn("demo", "primary")  # nothing changed: no call
    assert calls == [{"data_v1.dat": True}, {"data_v1.dat": False, "data_v2.dat": True}]

    def unavailable(*args: Any) -> None:
        raise OSError("dispatch unavailable")

    monkeypatch.setattr(rule_control, "notify_file_changes", unavailable)
    put(root, "data_v3.dat", b"3")
    assert index.fn("demo", "primary").added == 1
    assert "dispatch unavailable" in caplog.text


def test_page_size_bounds_the_lookups(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(index_files, "PAGE_SIZE", 4)
    sizes: list[int] = []
    real = index_db.get_index_targets

    def spy(session: Any, project_id: int, sl_id: int, paths: list[str]) -> Any:
        sizes.append(len(paths))
        return real(session, project_id, sl_id, paths)

    monkeypatch.setattr(index_db, "get_index_targets", spy)
    for i in range(10):
        put(root, f"{i}.dat", b"x")
    index.fn("demo", "primary")
    assert sizes == [4, 4, 2]
    assert index_run.CHECK_STORAGE_AFTER == 10
