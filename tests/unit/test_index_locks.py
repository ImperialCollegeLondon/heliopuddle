"""Index runs against Prefect global concurrency limits (SVC-03, SVC-08).

These tests need a Prefect server: the per-storage-location lock is a global
concurrency limit. The other index tests run the flows with ``flow.fn``.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta

import pytest

from heliopuddle.server.context import AppContext
from heliopuddle.server.models import index as index_db
from heliopuddle.server.services import index as index_mod
from heliopuddle.server.services.concurrency import (
    ConcurrencyBusyError,
    ensure_concurrency_limit,
    hp_concurrency,
)
from heliopuddle.server.services.index import index
from heliopuddle.server.services.index_names import storage_location_lock

pytestmark = pytest.mark.usefixtures("prefect_harness")


@pytest.mark.req("SVC-23")
def test_an_index_does_nothing_while_another_one_holds_the_storage_location(
    ctx: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(index_mod, "LOCK_WAIT_S", 1.0)
    monkeypatch.setattr(index_mod.run_index, "__kwdefaults__", {"wait_s": 1.0})
    lock = storage_location_lock("demo", "primary")
    ensure_concurrency_limit(lock)
    with hp_concurrency(lock, timeout_seconds=10):
        summary = index("demo", "primary")
    assert summary.nothing_to_do == "busy" and not summary.remaining
    with ctx.sessionmaker() as session:
        assert index_db.get_index_progress(session, "demo", "primary") is None
    # Free again: it runs.
    assert index("demo", "primary").nothing_to_do is None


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
    monkeypatch.setattr(index_mod, "LOCK_WAIT_S", 1.0)
    monkeypatch.setattr(index_mod, "get_run_logger", lambda: logging.getLogger("test"))
    lock = storage_location_lock("demo", "secondary")
    ensure_concurrency_limit(lock)
    with (
        hp_concurrency(lock, timeout_seconds=10),
        pytest.raises(RuntimeError, match="demo/secondary is being indexed"),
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
