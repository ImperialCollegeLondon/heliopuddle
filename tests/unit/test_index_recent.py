"""``index.recent``: the recent folders, indexed more often (SVC-08)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from heliopuddle.config.models import RecentIndexConfig
from heliopuddle.server.context import AppContext
from heliopuddle.server.services.index import index
from heliopuddle.server.services.index_run import expand_folders
from tests.unit._index_helpers import (
    age_progress,
    items_per_run,
    progress_row,
    put,
    run_to_the_end,
    stores,
    successors,
)
from tests.unit._index_paths_helpers import file_paths

_FIXTURES = (stores, items_per_run, successors)  # referenced so ruff sees the imports used

pytestmark = [pytest.mark.req("SVC-08"), pytest.mark.usefixtures("inline_prefect")]


@pytest.fixture
def recent(ctx: AppContext) -> None:
    ctx.projects["demo"].index.recent = RecentIndexConfig(
        folders=["science/{date:%Y/%m/%d}", "missing/{date:%Y}"], lookback=timedelta(days=1)
    )


def _day(days_ago: int) -> str:
    return f"science/{(datetime.now(UTC) - timedelta(days=days_ago)):%Y/%m/%d}"


@pytest.mark.usefixtures("recent")
def test_only_the_recent_folders_are_indexed(ctx: AppContext, stores: dict[str, Path]) -> None:
    root = stores["primary"]
    for days in (0, 1, 5):
        put(root, f"{_day(days)}/f.dat", b"%d" % days)
    put(root, "other/x.dat", b"x")

    summary = index.fn("demo", "primary", "recent")

    assert (summary.scope, summary.listed, summary.added) == ("recent", 2, 2)
    assert file_paths(ctx) == {f"{_day(0)}/f.dat", f"{_day(1)}/f.dat"}
    row = progress_row(ctx)
    assert row is not None and row.last_full_at is None  # everything is still due


@pytest.mark.usefixtures("recent")
def test_removals_are_found_in_the_recent_folders_only(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    root = stores["primary"]
    for path in (f"{_day(0)}/gone.dat", f"{_day(0)}/kept.dat", f"{_day(5)}/gone.dat"):
        put(root, path, b"x")
    index.fn("demo", "primary")
    (root / f"{_day(0)}/gone.dat").unlink()
    (root / f"{_day(5)}/gone.dat").unlink()

    assert index.fn("demo", "primary", "recent").removed == 1
    assert index.fn("demo", "primary").removed == 1


def test_recent_needs_its_folders(ctx: AppContext) -> None:
    with pytest.raises(ValueError, match=r"no index\.recent"):
        index.fn("demo", "primary", "recent")


@pytest.mark.usefixtures("recent")
@pytest.mark.req("SVC-23")
def test_one_unfinished_index_at_a_time(
    ctx: AppContext,
    stores: dict[str, Path],
    items_per_run: Callable[[int], None],
    successors: list[dict[str, Any]],
) -> None:
    root = stores["primary"]
    for i in range(4):
        put(root, f"{_day(0)}/{i}.dat", b"x")
    put(root, "other/x.dat", b"x")
    items_per_run(2)
    assert index.fn("demo", "primary", "recent").remaining
    assert successors[-1]["parameters"]["scope"] == "recent"

    # Everything was asked for: that includes the recent folders, so it starts anew.
    whole = index.fn("demo", "primary", "all")
    assert (whole.scope, whole.runs) == ("all", 1)
    # The next run of the replaced index has nothing left to do.
    assert index.fn(**successors[0]["parameters"]).nothing_to_do == "done"
    # Nor has a recent run: the index of everything includes it, and is going on.
    assert index.fn("demo", "primary", "recent").nothing_to_do == "busy"
    age_progress(ctx)  # unless that one was interrupted: then it continues it
    more = index.fn("demo", "primary", "recent")
    assert (more.scope, more.runs, more.started_at) == ("all", 2, whole.started_at)
    run_to_the_end(more)
    assert "other/x.dat" in file_paths(ctx)


@pytest.mark.usefixtures("recent")
def test_an_unfinished_recent_index_becomes_a_whole_one_without_the_setting(
    ctx: AppContext, stores: dict[str, Path], items_per_run: Callable[[int], None]
) -> None:
    for i in range(4):
        put(stores["primary"], f"{_day(0)}/{i}.dat", b"x")
    items_per_run(2)
    index.fn("demo", "primary", "recent")
    ctx.projects["demo"].index.recent = None
    assert index.fn("demo", "primary").scope == "all"


def test_expand_folders() -> None:
    now = datetime(2026, 10, 28, 1, 0, tzinfo=UTC)
    assert expand_folders([], now, timedelta(days=2)) == [""]
    assert expand_folders(["sci/{date:%Y/%m/%d}"], now, timedelta(days=2)) == [
        "sci/2026/10/26",
        "sci/2026/10/27",
        "sci/2026/10/28",
    ]
    # Duplicates are dropped, and folders inside another one.
    assert expand_folders(
        ["sci/{date:%Y}/", "sci/{date:%Y}/{date:%m}", "/raw"], now, timedelta(days=400)
    ) == ["raw", "sci/2025", "sci/2026"]
    assert expand_folders(["a", "{date:%Y}", ""], now, timedelta(0)) == [""]
    # In the order of the listing, so that a saved position means the same in both.
    assert expand_folders(["a-child", "a/sub"], now, timedelta(0)) == ["a/sub", "a-child"]


@pytest.mark.usefixtures("recent")
@pytest.mark.req("SVC-23")
def test_a_recent_index_continues_across_its_folders(
    ctx: AppContext, stores: dict[str, Path], items_per_run: Callable[[int], None]
) -> None:
    root = stores["primary"]
    for days in (0, 1):
        for i in range(3):
            put(root, f"{_day(days)}/{i}.dat", b"x")
    items_per_run(2)
    summary = index.fn("demo", "primary", "recent")
    summary = run_to_the_end(summary)[-1]
    assert (summary.listed, summary.added, summary.runs) == (6, 6, 3)


def test_too_many_recent_folders_are_refused() -> None:
    folders = ["a/{date:%Y/%m/%d}", "b/{date:%Y/%m/%d}"]
    RecentIndexConfig(folders=folders, lookback=timedelta(days=200))
    with pytest.raises(ValueError, match="802 folders to look at, more than 500"):
        RecentIndexConfig(folders=folders, lookback=timedelta(days=400))
