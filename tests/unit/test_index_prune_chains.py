"""Bounded prune chains: checkpoints, skips across runs and the late re-walk (SVC-32).

These run the index with the ``runner`` fixture alone, not ``inline_prefect``:
both patch ``index.hp_concurrency``, and the test's ``monkeypatch`` (set up first)
would put ``inline_prefect``'s no-op back after it restored the real one,
leaving later tests in the worker without the storage-location lock.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import FileStorageLocation, IndexProgress
from heliopuddle.server.schemas import FileState
from heliopuddle.server.services.index import index_full
from tests.unit._index_batches_helpers import limits
from tests.unit._index_batches_helpers import put as put_plain
from tests.unit._index_batches_helpers import runner as runner
from tests.unit._index_helpers import by_path, stores
from tests.unit._index_paths_helpers import copy_paths, hashes, set_paths

_FIXTURES = (stores, runner)  # referenced so ruff sees the imports used

pytestmark = pytest.mark.req("SVC-32")


def test_a_budget_limited_prune_resumes_from_its_checkpoint(
    ctx: AppContext, stores: dict[str, Path], runner: SimpleNamespace
) -> None:
    root = stores["primary"]
    limits(ctx, max_files=3, retrigger=False, batch_size=1)
    for i in range(6):
        put_plain(root, f"{i}.tmp")
    put_plain(root, "keep.cdf")
    while index_full.fn("demo", "primary").remaining:
        pass
    assert len(copy_paths(ctx)) == 7
    set_paths(ctx, exclude=["**/*.tmp"])

    first = index_full.fn("demo", "primary")

    assert first.remaining and first.pruned == 3
    with ctx.sessionmaker() as session:
        path = session.get_one(IndexProgress, 1).full_cursor_path
    assert path is not None and path.startswith("//prune/")
    assert hashes(ctx)[1] == ""  # not applied yet, and no listing before the prune ends

    pruned = first.pruned
    for _ in range(5):
        step = index_full.fn("demo", "primary")
        pruned += step.pruned
        if not step.remaining:
            break

    assert pruned == 6
    assert copy_paths(ctx) == {"keep.cdf"}
    assert hashes(ctx)[1] == hashes(ctx)[0]


def test_a_skip_in_an_earlier_run_of_the_phase_blocks_the_applied_hash(
    ctx: AppContext, stores: dict[str, Path], runner: SimpleNamespace
) -> None:
    root = stores["primary"]
    for i in range(4):
        put_plain(root, f"{i}.tmp")
    limits(ctx, max_files=2, retrigger=False, batch_size=1)
    while index_full.fn("demo", "primary").remaining:
        pass
    with ctx.write_session() as session:
        session.execute(
            update(FileStorageLocation)
            .where(FileStorageLocation.file_id == by_path(ctx, "0.tmp").id)
            .values(state=FileState.DELETING, op_token=None)
        )
    set_paths(ctx, exclude=["**/*.tmp"])

    while index_full.fn("demo", "primary").remaining:
        pass

    assert copy_paths(ctx) == {"0.tmp"}
    assert hashes(ctx)[1] == ""


def test_the_late_rewalk_ignores_unselected_files_and_never_retriggers(
    ctx: AppContext, stores: dict[str, Path], runner: SimpleNamespace
) -> None:
    root = stores["primary"]
    limits(ctx, batch_size=2)
    for i in range(5):
        put_plain(root, f"{i}.tmp")
        put_plain(root, f"{i}.cdf")
    set_paths(ctx, exclude=["**/*.tmp"])

    summary = index_full.fn("demo", "primary")

    assert not summary.remaining and runner.successors == []
    assert summary.excluded == 5 and summary.added == 5
