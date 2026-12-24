"""Shared helpers and fixtures for the split index tests."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import prefect.deployments
import pytest

from heliopuddle.server import models
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import IndexProgress, utcnow
from heliopuddle.server.models.index import STALLED_AFTER, IndexPass, get_index_progress
from heliopuddle.server.schemas import FileRead, FileState, IndexCounts
from heliopuddle.server.services import index_run
from heliopuddle.server.services.index import index
from heliopuddle.server.services.index_diff import resolve_location
from heliopuddle.server.services.index_files import index_files
from heliopuddle.server.services.index_models import IndexSummary
from heliopuddle.server.services.index_run import IndexRun
from heliopuddle.storage.location import ListEntry

OLD = timedelta(hours=2)


@pytest.fixture
def stores(tmp_path: Path, store: Path) -> dict[str, Path]:
    """Root directories by storage location (primary accepts external changes)."""
    return {"primary": store, "secondary": tmp_path / "store2"}


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def put(root: Path, path: str, data: bytes, age: timedelta = OLD) -> Path:
    """Write a file into a store with its mtime ``age`` ago."""
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    when = (datetime.now(UTC) - age).timestamp()
    os.utime(target, (when, when))
    return target


def register(ctx: AppContext, location: str, path: str, data: bytes) -> models.RegisterResult:
    with ctx.write_session() as session:
        return models.register_file(
            session,
            project="demo",
            storage_location=location,
            path=path,
            hash=_md5(data),
            size=len(data),
            rules=ctx.projects["demo"].versioning,
        )


def by_path(ctx: AppContext, path: str, include_deleted: bool = False) -> FileRead:
    with ctx.sessionmaker() as session:
        files, _ = models.list_files(session, "demo", path=path, include_deleted=include_deleted)
        assert files, path
        return models.to_file_read(sorted(files, key=lambda f: f.id)[-1])


def copy_state(rec: FileRead, location: str) -> FileState | None:
    for c in rec.storage_locations:
        if c.storage_location == location:
            return c.state
    return None


def set_index(ctx: AppContext, **values: Any) -> None:
    cfg = ctx.projects["demo"].index
    for key, value in values.items():
        setattr(cfg, key, value)


def index_entries(
    ctx: AppContext, entries: list[ListEntry], location: str = "primary"
) -> IndexCounts:
    """Compare these listed files with the DB, as the files step of an index does."""
    loc = resolve_location(ctx, "demo", location)
    index_pass = IndexPass(scope="all", started_at=utcnow(), phase="files")
    run = IndexRun(ctx, loc, index_pass, max_run_time=timedelta(hours=1))
    run.connect()
    run.store.list_files = lambda *a, **k: iter(entries)  # type: ignore[method-assign]
    assert index_files(run)
    return run.counts


def progress_row(ctx: AppContext, location: str = "primary") -> IndexProgress | None:
    """The storage location's ``index_progress`` row."""
    with ctx.sessionmaker() as session:
        return get_index_progress(session, "demo", location)


@pytest.fixture
def successors(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The runs that index runs submit when their time is up."""
    submitted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        prefect.deployments,
        "run_deployment",
        lambda name, **kwargs: submitted.append({"name": name, **kwargs}),
    )
    return submitted


@pytest.fixture
def items_per_run(
    monkeypatch: pytest.MonkeyPatch, ctx: AppContext, successors: list[dict[str, Any]]
) -> Callable[[int], None]:
    """Make every handled item take a second, and limit runs to so many seconds."""
    clock = [0.0]
    real = IndexRun.handled

    def handled(self: IndexRun, item: str) -> bool:
        clock[0] += 1
        return real(self, item)

    monkeypatch.setattr(index_run, "monotonic", lambda: clock[0])
    monkeypatch.setattr(IndexRun, "handled", handled)

    def limit(items: int) -> None:
        ctx.settings.index_max_run_time = timedelta(seconds=items)

    return limit


def age_progress(ctx: AppContext) -> None:
    """Make the last progress of demo/primary so old that its run must be gone."""
    with ctx.write_session() as session:
        session.get_one(IndexProgress, 1).updated_at = utcnow() - 2 * STALLED_AFTER


def next_run(last: IndexSummary) -> IndexSummary:
    """The run that ``last`` started."""
    return index.fn("demo", "primary", last.scope, last.next_run)


def run_to_the_end(first: IndexSummary | None = None, limit: int = 50) -> list[IndexSummary]:
    """Index demo/primary (or go on after ``first``) until nothing remains."""
    summaries = [next_run(first) if first else index.fn("demo", "primary")]
    while summaries[-1].remaining:
        assert len(summaries) < limit, "the index does not get further"
        summaries.append(next_run(summaries[-1]))
    return summaries
