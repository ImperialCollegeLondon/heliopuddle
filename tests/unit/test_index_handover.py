"""One run at a time continues an index: how runs hand it over (SVC-23)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from heliopuddle.config.models import RecentIndexConfig
from heliopuddle.server.context import AppContext
from heliopuddle.server.models import index as index_db
from heliopuddle.server.services import index as index_mod
from heliopuddle.server.services.index import index, index_to_the_end
from tests.unit._index_helpers import (
    items_per_run,
    next_run,
    progress_row,
    put,
    run_to_the_end,
    stores,
    successors,
)
from tests.unit._index_paths_helpers import file_paths

_FIXTURES = (stores, items_per_run, successors)  # referenced so ruff sees the imports used

pytestmark = [pytest.mark.req("SVC-23"), pytest.mark.usefixtures("inline_prefect")]

Limit = Callable[[int], None]


@pytest.fixture
def root(stores: dict[str, Path]) -> Path:
    return stores["primary"]


def test_scheduled_runs_leave_an_index_that_is_going_on_alone(
    ctx: AppContext, root: Path, items_per_run: Limit, successors: list[dict[str, Any]]
) -> None:
    for i in range(6):
        put(root, f"{i}.dat", b"x")
    items_per_run(2)
    first = index.fn("demo", "primary")
    for _ in range(3):  # without waiting for the storage location
        assert index.fn("demo", "primary").nothing_to_do == "busy"
    assert len(successors) == 1  # so there is still one run to continue it
    assert run_to_the_end(first)[-1].added == 6


def test_a_late_next_run_does_not_start_another_index(
    ctx: AppContext, root: Path, items_per_run: Limit, successors: list[dict[str, Any]]
) -> None:
    for i in range(6):
        put(root, f"{i}.dat", b"x")
    items_per_run(3)
    first = index.fn("demo", "primary")
    run_to_the_end(first)
    before = progress_row(ctx)
    assert next_run(first).nothing_to_do == "done"
    after = progress_row(ctx)
    assert before is not None and after is not None
    assert (after.last_full_at, after.status) == (before.last_full_at, "finished")


def test_a_failed_next_run_can_be_run_again_by_hand(
    ctx: AppContext, root: Path, items_per_run: Limit, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(4):
        put(root, f"{i}.dat", b"x")
    items_per_run(3)
    first = index.fn("demo", "primary")
    with monkeypatch.context() as patch:

        def broken(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("no database")

        patch.setattr(index_db, "get_index_targets", broken)
        with pytest.raises(RuntimeError):
            next_run(first)
    assert next_run(first).added == 4


def test_an_index_of_everything_waits_for_a_recent_one(
    ctx: AppContext, root: Path, monkeypatch: pytest.MonkeyPatch, successors: list[dict[str, Any]]
) -> None:
    ctx.projects["demo"].index.recent = RecentIndexConfig(folders=["new/{date:%Y}"])
    put(root, "other/a.dat", b"x")

    def in_use(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setattr(index_mod, "hp_concurrency", in_use)
        assert index.fn("demo", "primary", "all").nothing_to_do == "in use"
    index.fn("demo", "primary", "recent")
    index.fn(**successors[0]["parameters"])
    assert file_paths(ctx) == {"other/a.dat"}


def test_reconcile_looks_at_files_that_came_before_it_asked(
    ctx: AppContext, root: Path, items_per_run: Limit, successors: list[dict[str, Any]]
) -> None:
    for i in range(4):
        put(root, f"m{i}.dat", b"x")
    items_per_run(2)
    first = index.fn("demo", "primary")
    put(root, "a.dat", b"behind the position of the unfinished index")
    index_to_the_end("demo", "primary")
    assert "a.dat" in file_paths(ctx)
    assert next_run(first).nothing_to_do == "done"


def test_the_next_run_starts_even_if_the_summary_is_not_published(
    ctx: AppContext,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    items_per_run: Limit,
    successors: list[dict[str, Any]],
) -> None:
    for i in range(3):
        put(root, f"{i}.dat", b"x")
    items_per_run(2)

    def down(**kwargs: Any) -> None:
        raise ConnectionError("no Prefect")

    with monkeypatch.context() as patch:
        patch.setattr(index_mod, "create_markdown_artifact", down)
        index.fn("demo", "primary")
    assert len(successors) == 1
