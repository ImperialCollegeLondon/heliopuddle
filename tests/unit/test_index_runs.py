"""An index in runs of limited time: its position and the next run (SVC-23)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import File, IndexProgress
from heliopuddle.server.database.orm import StorageLocation as StorageRow
from heliopuddle.server.models import index as index_db
from heliopuddle.server.services.index import index
from heliopuddle.server.services.index_names import INDEX_DEPLOYMENT
from heliopuddle.storage import StorageLocation, backends
from tests.unit._index_helpers import items_per_run, progress_row, put, stores, successors

_FIXTURES = (stores, items_per_run, successors)  # referenced so ruff sees the imports used

pytestmark = [pytest.mark.req("SVC-23"), pytest.mark.usefixtures("inline_prefect")]

Limit = Callable[[int], None]


@pytest.fixture
def root(stores: dict[str, Path]) -> Path:
    return stores["primary"]


@pytest.fixture
def hashed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The files whose content was read, in order."""
    read: list[str] = []
    real = StorageLocation.md5

    def md5(self: StorageLocation, path: str) -> str:
        read.append(path)
        return real(self, path)

    monkeypatch.setattr(StorageLocation, "md5", md5)
    return read


def db_paths(ctx: AppContext, *, live: bool = True) -> set[str]:
    with ctx.sessionmaker() as session:
        stmt = select(File.path)
        return set(session.scalars(stmt.where(File.deleted_at.is_(None)) if live else stmt))


def run_to_the_end(limit: int = 50) -> list[Any]:
    """Run the index until nothing remains, as its successors would."""
    summaries = [index.fn("demo", "primary")]
    while summaries[-1].remaining:
        assert len(summaries) < limit, "the index does not get further"
        summaries.append(index.fn("demo", "primary"))
    return summaries


# --- the time limit and the next run ---------------------------------------------------


def test_one_run_does_everything_that_fits_in_its_time(
    ctx: AppContext, root: Path, successors: list[dict[str, Any]]
) -> None:
    for i in range(30):
        put(root, f"d{i % 3}/{i:02}.dat", b"x")
    summary = index.fn("demo", "primary")
    assert (summary.added, summary.runs, summary.remaining) == (30, 1, False)
    assert successors == []


def test_each_file_is_handled_once_over_all_the_runs(
    ctx: AppContext, root: Path, items_per_run: Limit, hashed: list[str]
) -> None:
    # A file sorts before a directory of its level; names that look alike do not mix.
    paths = [f"{d}/{i}.dat" for d in ("a", "a-b", "a/b", "b") for i in range(4)] + ["z.dat"]
    for path in paths:
        put(root, path, b"x")
    items_per_run(3)

    summaries = run_to_the_end()

    assert sorted(hashed) == sorted(paths)
    assert [s.listed for s in summaries] == [3, 6, 9, 12, 15, 17]
    assert summaries[-1].added == 17  # counted over all the runs
    assert {s.started_at for s in summaries} == {summaries[0].started_at}
    assert db_paths(ctx) == set(paths)


def test_the_next_run_starts_at_once_and_only_when_work_is_left(
    ctx: AppContext, root: Path, items_per_run: Limit, successors: list[dict[str, Any]]
) -> None:
    for i in range(5):
        put(root, f"{i}.dat", b"x")
    items_per_run(2)

    first = index.fn("demo", "primary")

    (submitted,) = successors
    assert submitted["name"] == INDEX_DEPLOYMENT
    assert submitted["parameters"] == {
        "project": "demo",
        "storage_location": "primary",
        "scope": "all",
    }
    assert "scheduled_time" not in submitted  # now
    assert submitted["timeout"] == 0 and submitted["as_subflow"] is False
    row = progress_row(ctx)
    assert first.remaining and row is not None and row.status == "waiting"
    run_to_the_end()
    assert len(successors) == 2
    assert len({s["idempotency_key"] for s in successors}) == 2


def test_a_successor_that_cannot_be_submitted_does_not_fail_the_run(
    ctx: AppContext, root: Path, items_per_run: Limit, monkeypatch: pytest.MonkeyPatch
) -> None:
    import prefect.deployments

    def down(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("no Prefect")

    for i in range(3):
        put(root, f"{i}.dat", b"x")
    items_per_run(1)
    monkeypatch.setattr(prefect.deployments, "run_deployment", down)
    assert index.fn("demo", "primary").remaining
    assert run_to_the_end()[-1].added == 3  # the scheduled run continues


def test_a_run_always_handles_at_least_one_file(
    ctx: AppContext, root: Path, hashed: list[str], successors: list[dict[str, Any]]
) -> None:
    ctx.settings.index_max_run_time = timedelta(microseconds=1)
    for i in range(3):
        put(root, f"{i}.dat", b"x")
    run_to_the_end()
    assert hashed == ["0.dat", "1.dat", "2.dat"]


def test_finished_folders_are_not_listed_again(
    ctx: AppContext, root: Path, items_per_run: Limit, monkeypatch: pytest.MonkeyPatch
) -> None:
    for folder in ("a", "b", "c"):
        for i in range(3):
            put(root, f"{folder}/{i}.dat", b"x")
    listed: list[str] = []
    real = backends.list_dir
    monkeypatch.setattr(
        backends, "list_dir", lambda fs, path: listed.append(Path(path).name) or real(fs, path)
    )
    items_per_run(4)
    index.fn("demo", "primary")  # a/*, b/0
    listed.clear()

    index.fn("demo", "primary")

    assert listed == [root.name, "b", "c"]


def test_a_vanished_position_and_files_behind_it(
    ctx: AppContext, root: Path, items_per_run: Limit
) -> None:
    for name in ("b.dat", "c.dat", "m/x.dat"):
        put(root, name, b"x")
    items_per_run(1)
    index.fn("demo", "primary")  # b.dat
    (root / "b.dat").unlink()
    put(root, "a.dat", b"late, before the position")
    run_to_the_end()
    assert db_paths(ctx) == {"b.dat", "c.dat", "m/x.dat"}
    ctx.settings.index_max_run_time = timedelta(hours=1)
    index.fn("demo", "primary")  # the next index finds both changes
    assert db_paths(ctx) == {"a.dat", "c.dat", "m/x.dat"}


def test_nothing_is_removed_before_everything_was_listed(
    ctx: AppContext, root: Path, items_per_run: Limit
) -> None:
    for i in range(5):
        put(root, f"{i}.dat", b"x")
    index.fn("demo", "primary")
    (root / "4.dat").unlink()
    items_per_run(2)
    assert index.fn("demo", "primary").removed == 0
    assert "4.dat" in db_paths(ctx)
    assert run_to_the_end()[-1].removed == 1
    assert "4.dat" not in db_paths(ctx)


# --- interrupted and failed runs --------------------------------------------------------


def test_a_killed_run_repeats_only_what_was_not_saved(
    ctx: AppContext,
    root: Path,
    items_per_run: Limit,
    hashed: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(20):
        put(root, f"{i:02}.dat", b"x")
    items_per_run(1000)  # a second each; progress is saved every five
    real = StorageLocation.md5

    def killed(self: StorageLocation, path: str) -> str:
        if path == "13.dat":
            raise KeyboardInterrupt  # not an Exception: nothing gets to clean up
        return real(self, path)

    monkeypatch.setattr(StorageLocation, "md5", killed)
    with pytest.raises(KeyboardInterrupt):
        index.fn("demo", "primary")
    row = progress_row(ctx)
    assert row is not None and (row.status, row.cursor) == ("running", "09.dat")
    monkeypatch.setattr(StorageLocation, "md5", real)
    hashed.clear()

    summary = index.fn("demo", "primary")

    assert (summary.runs, summary.listed) == (2, 20)
    assert hashed == [f"{i}.dat" for i in range(13, 20)]  # 10 to 12 were already in the DB
    assert len(db_paths(ctx)) == 20


@pytest.mark.req("SVC-34")
def test_a_failed_run_says_why_and_the_next_one_continues(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch, items_per_run: Limit
) -> None:
    for i in range(4):
        put(root, f"{i}.dat", b"x")
    items_per_run(2)
    index.fn("demo", "primary")
    real = index_db.get_index_targets

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("statement too complex\nwith pages of parameters" + "x" * 5000)

    monkeypatch.setattr(index_db, "get_index_targets", broken)
    with pytest.raises(RuntimeError, match="too complex"):
        index.fn("demo", "primary")
    row = progress_row(ctx)
    assert row is not None
    assert (row.status, row.cursor) == ("failed", "1.dat")
    assert row.error == "RuntimeError: statement too complex"
    monkeypatch.setattr(index_db, "get_index_targets", real)
    assert run_to_the_end()[-1].added == 4
    row = progress_row(ctx)
    assert row is not None and (row.status, row.error) == ("finished", None)


@pytest.mark.req("SVC-12")
def test_a_storage_url_reset_cannot_be_undone_by_a_running_index(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(3):
        put(root, f"{i}.dat", b"x")
    real = StorageLocation.md5

    def reset_meanwhile(self: StorageLocation, path: str) -> str:
        with ctx.write_session() as session:
            index_db.reset_observations(session, 1)
            session.get_one(StorageRow, 1).url = f"file://{root.parent / 'replacement'}"
        return real(self, path)

    monkeypatch.setattr(StorageLocation, "md5", reset_meanwhile)
    with pytest.raises(RuntimeError, match="changed while indexing"):
        index.fn("demo", "primary")
    with ctx.sessionmaker() as session:
        assert session.get(IndexProgress, 1) is None
