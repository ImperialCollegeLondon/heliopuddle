"""An index never takes a store that is away, or an odd entry, for removed files (SVC-35)."""

from __future__ import annotations

import os
import shutil
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import File
from heliopuddle.server.services import index as index_mod
from heliopuddle.server.services import index_run
from heliopuddle.server.services.index import index
from heliopuddle.server.services.index_models import StorageEmptyError, StorageUnavailableError
from heliopuddle.storage import StorageLocation, backends
from tests.unit._index_helpers import (
    items_per_run,
    progress_row,
    put,
    run_to_the_end,
    stores,
    successors,
)

_FIXTURES = (stores, items_per_run, successors)  # referenced so ruff sees the imports used

pytestmark = [pytest.mark.req("SVC-35"), pytest.mark.usefixtures("inline_prefect")]


def file_paths(ctx: AppContext) -> set[str]:
    """Paths of the files that are not deleted."""
    with ctx.sessionmaker() as session:
        return set(session.scalars(select(File.path).where(File.deleted_at.is_(None))))


@pytest.fixture
def root(stores: dict[str, Path]) -> Path:
    return stores["primary"]


@pytest.fixture
def indexed(ctx: AppContext, root: Path) -> set[str]:
    """The live files after an index of 30 files in three folders."""
    for i in range(30):
        put(root, f"d{i % 3}/{i:02}.dat", b"x")
    index.fn("demo", "primary")
    return file_paths(ctx)


def test_a_store_that_is_not_mounted_loses_no_files(
    ctx: AppContext, root: Path, indexed: set[str]
) -> None:
    away = root.parent / "away"
    root.rename(away)
    with pytest.raises(StorageUnavailableError, match="does not exist"):
        index.fn("demo", "primary")
    row = progress_row(ctx)
    assert row is not None and row.status == "failed"

    root.mkdir()  # the empty directory something is usually mounted on
    with pytest.raises(StorageEmptyError, match=r"30 files are known there: is it mounted\?"):
        index.fn("demo", "primary")
    assert file_paths(ctx) == indexed

    root.rmdir()
    away.rename(root)
    summary = index.fn("demo", "primary")
    assert (summary.listed, summary.added, summary.failed) == (30, 0, 0)


def test_a_store_that_goes_away_while_it_is_listed_loses_no_files(
    ctx: AppContext, root: Path, indexed: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = backends.list_dir

    def unmounted(fs: Any, path: str) -> Any:
        if path.endswith("/d1") and root.exists():
            root.rename(root.parent / "away")
        return real(fs, path)

    monkeypatch.setattr(backends, "list_dir", unmounted)
    with pytest.raises(StorageUnavailableError):
        index.fn("demo", "primary")
    assert file_paths(ctx) == indexed


def test_an_emptied_store_is_recorded_once_it_holds_anything(
    ctx: AppContext, root: Path, indexed: set[str]
) -> None:
    for folder in list(root.iterdir()):
        shutil.rmtree(folder)
    put(root, "readme.txt", b"it really is empty")
    assert index.fn("demo", "primary").removed == 30


def test_a_store_that_cannot_be_opened_is_reported(
    ctx: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(*args: Any, **kwargs: Any) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr(index_run, "open_location", down)
    with pytest.raises(StorageUnavailableError, match="refused"):
        index.fn("demo", "primary")
    row = progress_row(ctx)
    assert row is not None and row.status == "failed"
    assert row.error is not None and row.error.endswith("OSError: connection refused")


@pytest.mark.parametrize("exists", [True, False])
def test_a_new_storage_location_may_be_empty(ctx: AppContext, root: Path, exists: bool) -> None:
    if not exists:
        root.rmdir()
    assert index.fn("demo", "primary").listed == 0
    row = progress_row(ctx)
    assert row is not None and row.status == "finished"
    put(root, "a.dat", b"x")
    assert index.fn("demo", "primary").added == 1


def test_a_failed_run_is_tried_again_by_prefect(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (index.retries, index.retry_delay_seconds) == (3, 300)
    put(root, "a.dat", b"x")
    attempt = {"id": "this-run", "run_count": 1}
    monkeypatch.setattr(index_mod, "flow_run", SimpleNamespace(**attempt))

    def down(*args: Any, **kwargs: Any) -> Any:
        raise OSError("connection refused")

    with monkeypatch.context() as patch:
        patch.setattr(index_run, "open_location", down)
        with pytest.raises(StorageUnavailableError):
            index.fn("demo", "primary")
        row = progress_row(ctx)
        assert row is not None and row.status == "retrying"
        # Meanwhile the others leave it alone: only one waits.
        patch.setattr(index_mod, "flow_run", SimpleNamespace(id="another", run_count=1))
        assert index.fn("demo", "primary").nothing_to_do == "busy"
        # The last attempt says that nothing tries again.
        patch.setattr(index_mod, "flow_run", SimpleNamespace(id="this-run", run_count=4))
        with pytest.raises(StorageUnavailableError):
            index.fn("demo", "primary")
        row = progress_row(ctx)
        assert row is not None and row.status == "failed"
    assert index.fn("demo", "primary").added == 1


def test_a_name_that_is_not_text_is_a_problem_of_that_file_only(
    ctx: AppContext, root: Path
) -> None:
    put(root, "a.dat", b"x")
    put(root, "z.dat", b"x")
    folder = os.fsencode(root)
    os.mkdir(folder + b"/folder\xe9")
    for name in (b"/caf\xe9.dat", b"/folder\xe9/b.dat"):
        with open(folder + name, "wb") as file:
            file.write(b"x")
    summary = index.fn("demo", "primary")
    assert (summary.added, summary.failed) == (2, 2)
    assert file_paths(ctx) == {"a.dat", "z.dat"}
    row = progress_row(ctx)
    assert row is not None and row.last_result is not None
    problems = {p["path"] for p in row.last_result["problems"]}
    assert problems == {r"caf\udce9.dat", r"folder\udce9"}


def test_an_impossible_time_is_a_problem_of_that_file_only(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in "amz":
        put(root, f"{name}.dat", b"x")
    real = backends.list_dir

    def listing(fs: Any, path: str) -> Any:
        entries = real(fs, path)
        return [{**e, "mtime": 4e11} if e["name"].endswith("m.dat") else e for e in entries]

    monkeypatch.setattr(backends, "list_dir", listing)
    assert index.fn("demo", "primary").failed == 1
    assert file_paths(ctx) == {"a.dat", "z.dat"}


def test_a_file_from_the_future_is_indexed(ctx: AppContext, root: Path) -> None:
    put(root, "f.dat", b"x", age=timedelta(days=-400))
    assert index.fn("demo", "primary").added == 1


def test_files_replaced_by_folders_and_links_are_gone(ctx: AppContext, root: Path) -> None:
    for path in ("f", "p/x.dat", "l/y.dat", "ok.dat"):
        put(root, path, b"x")
    index.fn("demo", "primary")
    (root / "f").unlink()
    put(root, "f/inner.dat", b"i")
    shutil.rmtree(root / "p")
    put(root, "p", b"now a file")
    (root / "l").rename(root / "l2")
    (root / "l").symlink_to("l2")
    summary = index.fn("demo", "primary")
    assert (summary.removed, summary.failed) == (3, 0)
    assert file_paths(ctx) == {"ok.dat", "f/inner.dat", "p", "l2/y.dat"}


def test_an_outage_between_unchanged_files_is_not_blamed_on_the_files(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(0, 60, 2):
        put(root, f"{i:02}.dat", b"x")
    index.fn("demo", "primary")
    for i in range(1, 60, 2):
        put(root, f"{i:02}.dat", b"x")

    def down(self: StorageLocation, *args: Any) -> Any:
        raise OSError("server has gone away")

    with monkeypatch.context() as patch:
        patch.setattr(StorageLocation, "info", down)
        patch.setattr(StorageLocation, "check_root", down)
        with pytest.raises(StorageUnavailableError):
            index.fn("demo", "primary")
    assert index.fn("demo", "primary").added == 30
    assert len(run_to_the_end()) == 1
