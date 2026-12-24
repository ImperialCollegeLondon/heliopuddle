"""Index runs against Prefect global concurrency limits (SVC-03, SVC-08).

These tests need a Prefect server: the per-storage-location lock is a global
concurrency limit. The other index tests run the flows with ``flow.fn``.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import utcnow
from heliopuddle.server.models import index as index_db
from heliopuddle.server.services import index as index_mod
from heliopuddle.server.services.concurrency import (
    ConcurrencyBusyError,
    ensure_concurrency_limit,
    hp_concurrency,
)
from heliopuddle.server.services.index import index
from heliopuddle.server.services.index_names import storage_location_lock
from tests.unit._index_helpers import items_per_run, progress_row, put, stores, successors

_FIXTURES = (stores, items_per_run, successors)  # referenced so ruff sees the imports used

pytestmark = pytest.mark.usefixtures("prefect_harness")


@pytest.fixture
def root(stores: dict[str, Path]) -> Path:
    return stores["primary"]


@contextmanager
def held(lock: str) -> Iterator[None]:
    """Hold ``lock``, such as a copy does, and let an index wait only a second for it.

    Only meanwhile: getting a free lock can take a slow machine longer.
    """
    with hp_concurrency(lock, timeout_seconds=60), pytest.MonkeyPatch.context() as patch:
        patch.setattr(index_mod, "LOCK_WAIT", timedelta(seconds=1))
        yield


@pytest.mark.req("SVC-23")
def test_an_index_tries_again_later_while_something_else_uses_the_storage_location(
    ctx: AppContext, root: Path, successors: list[dict[str, Any]]
) -> None:
    lock = storage_location_lock("demo", "primary")
    ensure_concurrency_limit(lock)
    with held(lock):
        summary = index("demo", "primary")
        index("demo", "primary")
    assert summary.nothing_to_do == "in use" and not summary.remaining
    with ctx.sessionmaker() as session:
        assert index_db.get_index_progress(session, "demo", "primary") is None
    again = successors[0]
    assert again["parameters"] == {"project": "demo", "storage_location": "primary", "scope": "all"}
    assert again["scheduled_time"] > utcnow() + timedelta(minutes=4)
    # Prefect makes one run of all those asked for within five minutes.
    slots = [int(s["idempotency_key"].rsplit("-", 1)[1]) for s in successors]
    assert len(slots) == 2 and slots[1] - slots[0] in (0, 1)
    # Free again: it runs.
    assert index("demo", "primary").nothing_to_do is None


@pytest.mark.req("SVC-23")
def test_a_next_run_that_cannot_get_the_storage_location_tries_again(
    ctx: AppContext,
    root: Path,
    items_per_run: Callable[[int], None],
    successors: list[dict[str, Any]],
) -> None:
    for i in range(3):
        put(root, f"{i}.dat", b"x")
    items_per_run(1)
    assert index("demo", "primary").remaining
    lock = storage_location_lock("demo", "primary")
    with held(lock):
        assert index(**successors[0]["parameters"]).nothing_to_do == "in use"
    assert len(successors) == 2
    assert successors[1]["parameters"] == successors[0]["parameters"]
    assert successors[1]["idempotency_key"] != successors[0]["idempotency_key"]
    assert index(**successors[1]["parameters"]).runs == 2


@pytest.mark.req("SVC-23")
def test_a_waiting_index_does_not_repeat_the_one_it_waited_for(
    ctx: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext

    def finished_while_waiting(*args: object, **kwargs: object) -> object:
        monkeypatch.setattr(index_mod, "hp_concurrency", lambda *a, **k: nullcontext())
        index_mod.run_index("demo", "primary")
        return nullcontext()

    monkeypatch.setattr(index_mod, "hp_concurrency", finished_while_waiting)
    assert index("demo", "primary").nothing_to_do == "done"
    assert index("demo", "primary").nothing_to_do is None


@pytest.mark.req("SVC-26")
def test_reconcile_fails_if_the_storage_location_stays_busy(
    ctx: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx.settings.index_max_run_time = timedelta(milliseconds=1)
    monkeypatch.setattr(index_mod, "LOCK_MARGIN", timedelta(seconds=1))
    monkeypatch.setattr(index_mod, "get_run_logger", lambda: logging.getLogger("test"))
    lock = storage_location_lock("demo", "secondary")
    ensure_concurrency_limit(lock)
    with (
        hp_concurrency(lock, timeout_seconds=10),
        pytest.raises(RuntimeError, match="demo/secondary is in use"),
    ):
        index_mod.index_to_the_end("demo", "secondary")


@pytest.mark.req("SVC-08")
def test_hp_concurrency_without_waiting() -> None:
    name = f"test:{uuid.uuid4().hex[:8]}"
    ensure_concurrency_limit(name)
    ensure_concurrency_limit(name)  # existing: left alone
    with (
        hp_concurrency(name, wait=False),
        pytest.raises(ConcurrencyBusyError),
        hp_concurrency(name, wait=False),
    ):
        pass  # pragma: no cover
    with hp_concurrency(name, wait=False):
        pass


@pytest.mark.req("SVC-08")
def test_hp_concurrency_without_waiting_reraises_other_errors() -> None:
    from prefect.concurrency.asyncio import ConcurrencySlotAcquisitionError

    with (
        pytest.raises(ConcurrencySlotAcquisitionError),
        hp_concurrency(f"absent:{uuid.uuid4().hex[:8]}", strict=True, wait=False),
    ):
        pass  # pragma: no cover


@pytest.mark.req("SVC-35")
def test_prefect_tries_a_failed_index_again_from_where_it_stopped(
    ctx: AppContext,
    root: Path,
    items_per_run: Callable[[int], None],
    successors: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(4):
        put(root, f"{i}.dat", b"x")
    items_per_run(2)
    index("demo", "primary")
    away = root.parent / "away"
    root.rename(away)
    ctx.settings.index_max_run_time = timedelta(hours=1)
    states: list[str | None] = []
    real = index_mod.run_index

    def run_index(*args: Any, **kwargs: Any) -> Any:
        if away.exists() and len(states) == 2:
            away.rename(root)  # it is back before the third attempt
        try:
            return real(*args, **kwargs)
        finally:
            row = progress_row(ctx)
            states.append(row and row.status)

    monkeypatch.setattr(index_mod, "run_index", run_index)
    summary = index.with_options(retry_delay_seconds=0)(**successors[0]["parameters"])
    assert states == ["retrying", "retrying", "finished"]
    assert (summary.added, summary.failed) == (4, 0)
