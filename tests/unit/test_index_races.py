"""Index flow: races with other writers, the summary artifact and logs."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from heliopuddle.server import models
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import File, FileStorageLocation
from heliopuddle.server.models import index as index_db
from heliopuddle.server.schemas import FileState
from heliopuddle.server.services import index as index_mod
from heliopuddle.server.services import index_diff
from heliopuddle.server.services.index import IndexSummary, index
from heliopuddle.server.services.index_names import SYSTEM_USER
from heliopuddle.storage import StorageLocation
from heliopuddle.storage.location import ListEntry
from tests.unit._index_helpers import (
    _md5,
    by_path,
    copy_state,
    index_entries,
    items_per_run,
    put,
    register,
    stores,
    successors,
)

_FIXTURES = (stores, items_per_run, successors)  # referenced so ruff sees the imports used

pytestmark = pytest.mark.usefixtures("inline_prefect")


# --- summary artifact ------------------------------------------------------------------


@pytest.mark.req("SVC-03")
def test_summary_is_published_as_markdown_artifact(
    ctx: AppContext, stores: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(index_mod, "create_markdown_artifact", lambda **kw: published.append(kw))
    put(stores["primary"], "a.dat", b"a")
    summary = index.fn("demo", "primary")
    assert isinstance(summary, IndexSummary)
    (artifact,) = published
    assert artifact["key"] == "index-demo-primary"
    assert "| added | 1 |" in artifact["markdown"]
    key = index_mod._artifact_key("My_Proj", "s3.Bucket")  # pyright: ignore[reportPrivateUsage]
    assert key == "index-my-proj-s3-bucket"


@pytest.mark.req("SVC-03")
def test_unknown_file_counts_once(ctx: AppContext, stores: dict[str, Path]) -> None:
    put(stores["secondary"], "w/a.dat", b"a")
    index.fn("demo", "secondary")
    with ctx.sessionmaker() as session:
        rows = session.scalars(select(File)).all()
        assert len(rows) == 1 and rows[0].created_by == SYSTEM_USER


# --- races: the DB changed between the read and the write ------------------------------


@pytest.mark.req("SVC-03")
def test_new_path_registered_meanwhile_is_skipped(
    ctx: AppContext, stores: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    put(stores["primary"], "z/a.dat", b"a")
    real = index_diff.observe  # pyright: ignore[reportPrivateUsage]

    def client_registers_first(
        store: StorageLocation, entry: ListEntry, *, read: bool = False
    ) -> index_diff.Observation | None:
        register(ctx, "primary", entry.path, b"a")
        return real(store, entry, read=read)

    monkeypatch.setattr(index_diff, "observe", client_registers_first)
    counts = index_entries(ctx, [ListEntry("z/a.dat", 1, None, None)])
    assert (counts.skipped, counts.added) == (1, 0)
    assert by_path(ctx, "z/a.dat").created_by is None


@pytest.mark.req("SVC-03")
def test_known_file_changed_meanwhile_is_skipped(
    ctx: AppContext, stores: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    put(stores["primary"], "z/b.dat", b"b")
    index.fn("demo", "primary")
    put(stores["primary"], "z/b.dat", b"b2", age=timedelta(hours=1))
    real = index_diff.observe  # pyright: ignore[reportPrivateUsage]
    with ctx.sessionmaker() as session:
        copy_id = session.scalars(
            select(FileStorageLocation.id).where(
                FileStorageLocation.file_id == by_path(ctx, "z/b.dat").id
            )
        ).one()

    def changed_meanwhile(
        store: StorageLocation, entry: ListEntry, *, read: bool = False
    ) -> index_diff.Observation | None:
        with ctx.write_session() as session:
            models.set_copy_state(session, copy_id, FileState.UNKNOWN)
        return real(store, entry, read=read)

    monkeypatch.setattr(index_diff, "observe", changed_meanwhile)
    summary = index.fn("demo", "primary")
    assert (summary.skipped, summary.changed) == (1, 0)
    assert by_path(ctx, "z/b.dat").hash == _md5(b"b")


@pytest.mark.req("SVC-03")
def test_known_file_vanishing_before_hashing_is_skipped(
    ctx: AppContext, stores: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    put(stores["primary"], "z/c.dat", b"c")
    put(stores["secondary"], "z/c.dat", b"c")
    index.fn("demo", "secondary")  # a live file with no primary copy
    put(stores["primary"], "z/d.dat", b"d")
    index.fn("demo", "primary")
    put(stores["primary"], "z/d.dat", b"d2", age=timedelta(hours=1))
    with ctx.write_session() as session:
        session.execute(
            update(FileStorageLocation)
            .where(FileStorageLocation.file_id == by_path(ctx, "z/c.dat").id)
            .values(state=FileState.DELETED)
        )
    monkeypatch.setattr(index_diff, "observe", lambda store, entry, read=False: None)
    summary = index.fn("demo", "primary")
    assert summary.skipped == 2
    with ctx.sessionmaker() as session:
        assert index_db.get_index_targets(session, 1, 1, []) == {}


@pytest.mark.req("SVC-03")
def test_a_failed_removal_is_a_problem(
    ctx: AppContext, stores: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    put(stores["primary"], "z/e.dat", b"e")
    index.fn("demo", "primary")
    (stores["primary"] / "z/e.dat").unlink()

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("not now")

    monkeypatch.setattr(index_db, "index_remove_copy", boom)
    summary = index.fn("demo", "primary")
    assert (summary.failed, summary.removed) == (1, 0)
    assert copy_state(by_path(ctx, "z/e.dat"), "primary") == FileState.AVAILABLE


@pytest.mark.req("SVC-30")
def test_index_logs_its_start_and_result_not_every_file(
    ctx: AppContext, stores: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    put(stores["primary"], "lg/a.dat", b"a")
    put(stores["primary"], "lg/b.dat", b"b")

    with caplog.at_level(logging.INFO):
        index.fn("demo", "primary")
    first = [r.getMessage() for r in caplog.records]
    assert "index of demo/primary (all): run 1, from the start" in first
    assert "index of demo/primary (all) finished after 1 run(s): 2 listed, 2 added" in [
        m.split(", 2 hashed")[0] for m in first
    ]

    caplog.clear()
    with caplog.at_level(logging.INFO):
        index.fn("demo", "primary")
    second = [r.getMessage() for r in caplog.records]
    assert not any("lg/a.dat" in m for m in second), second
    assert "index of demo/primary (all) finished after 1 run(s): 2 listed" in second


@pytest.mark.req("SVC-30", "SVC-34")
def test_a_long_index_logs_its_progress_every_minute(
    ctx: AppContext,
    stores: dict[str, Path],
    items_per_run: Callable[[int], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    items_per_run(10_000)
    for i in range(130):  # a second each
        put(stores["primary"], f"{i:03}.dat", b"x")
    with caplog.at_level(logging.INFO):
        index.fn("demo", "primary")
    progress = [r.getMessage() for r in caplog.records if "files checked" in r.getMessage()]
    assert len(progress) == 2
    assert progress[0].startswith("files: 60 files checked, 60 added, 0 changed, 0 failed; at 05")
