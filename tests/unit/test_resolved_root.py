"""A block-configured storage location whose resolved root moves is reset (STO-19, SVC-12).

Its configured ``url`` (``prefect-block:<name>``) does not change when the
block's base path does, so the move is detected on open from the
credential-free resolved root stored in ``storage_location.resolved_root``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from heliopuddle.server import models
from heliopuddle.server.api import create_api
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import FileStorageLocation, IndexProgress
from heliopuddle.server.database.orm import StorageLocation as StorageLocationRow
from heliopuddle.server.services import stores
from heliopuddle.storage import credentials as creds
from heliopuddle.storage.credentials import root_identity
from tests.unit.test_storage_credentials import Clock, FakeResolver

YAML = """\
project: demo
storage_locations:
  - name: primary
    url: file://{store}
  - name: offsite
    block: offsite-fs
"""


@pytest.fixture
def config_dir(tmp_path: Path, store: Path) -> Path:
    path = tmp_path / "config"
    path.mkdir()
    (path / "demo.yaml").write_text(YAML.format(store=store))
    return path


@pytest.fixture
def clock() -> Iterator[Clock]:
    c = Clock()
    creds.set_clock(c)
    yield c
    creds.set_clock(None)


@pytest.fixture
def blocks(clock: Clock, tmp_path: Path) -> Iterator[FakeResolver]:
    resolver = FakeResolver()
    resolver.filesystems["offsite-fs"] = (f"file://{tmp_path / 'a'}", {"auto_mkdir": True})
    creds.set_block_resolver(resolver)
    stores._seen_roots.clear()  # pyright: ignore[reportPrivateUsage]
    yield resolver
    creds.set_block_resolver(None)
    stores._seen_roots.clear()  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(autouse=True)
def _no_adoption_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A move submits an adoption run; there is no Prefect server to take it here."""
    from heliopuddle.server.services import deploy_adopt

    monkeypatch.setattr(deploy_adopt, "submit_adoption_run", lambda *a, **k: None)


def _row(ctx: AppContext) -> StorageLocationRow:
    with ctx.sessionmaker() as session:
        row = models.get_storage_location(session, "demo", "offsite")
        assert row is not None
        session.expunge(row)
        return row


def _copies(ctx: AppContext, sl_id: int) -> list[tuple[str, int]]:
    with ctx.sessionmaker() as session:
        rows = session.scalars(
            select(FileStorageLocation).where(FileStorageLocation.storage_location_id == sl_id)
        ).all()
        return [(str(r.state), r.generation) for r in rows]


@pytest.mark.req("STO-19", "SVC-12")
@pytest.mark.parametrize(
    ("url", "identity"),
    [
        ("sftp://user:pw@host:2222/srv/data/?x=1#f", "sftp://host:2222/srv/data"),
        ("az://container/prefix?sig=secret", "az://container/prefix"),
        ("file:///data/", "file:///data"),
        ("rclone://remote/a b", "rclone://remote/a b"),
    ],
)
def test_root_identity_has_no_credentials(url: str, identity: str) -> None:
    assert root_identity(url) == identity


@pytest.mark.req("STO-19", "SVC-12")
def test_a_moved_block_root_resets_the_copies(
    ctx: AppContext, blocks: FakeResolver, clock: Clock, tmp_path: Path
) -> None:
    (tmp_path / "a").mkdir()
    data = b"offsite data"
    (tmp_path / "a" / "x.dat").write_bytes(data)
    with TestClient(create_api(ctx)) as client:
        created = client.post(
            "/projects/demo/files",
            json={
                "path": "x.dat",
                "hash": hashlib.md5(data).hexdigest(),
                "size": len(data),
                "storage_location": "offsite",
            },
        )
    assert created.status_code == 201, created.text
    row = _row(ctx)
    assert row.resolved_root == f"file://{tmp_path / 'a'}"
    [(state, generation)] = _copies(ctx, row.id)
    assert state == "available"
    with ctx.write_session() as session:
        session.add(IndexProgress(storage_location_id=row.id))

    blocks.filesystems["offsite-fs"] = (f"file://{tmp_path / 'b'}", {})
    clock.now += creds.CACHE_TTL + 1  # the block changed after startup
    stores.store_for(ctx, "demo", "offsite")

    assert _row(ctx).resolved_root == f"file://{tmp_path / 'b'}"
    assert _copies(ctx, row.id) == [("pending", generation + 1)]
    with ctx.sessionmaker() as session:
        assert models.get_index_progress(session, [row.id]) == {}


@pytest.mark.req("STO-19")
def test_an_unchanged_root_writes_nothing(
    ctx: AppContext, blocks: FakeResolver, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores.store_for(ctx, "demo", "offsite")
    writes: list[bool] = []
    real = ctx.write_session

    def counting():  # type: ignore[no-untyped-def]
        writes.append(True)
        return real()

    monkeypatch.setattr(ctx, "write_session", counting)
    for _ in range(3):
        stores.store_for(ctx, "demo", "offsite")
    assert writes == []


@pytest.mark.req("STO-19")
def test_nothing_is_noted_while_the_block_is_missing(ctx: AppContext, blocks: FakeResolver) -> None:
    del blocks.filesystems["offsite-fs"]
    cfg = ctx.storage_location_config("demo", "offsite")
    assert cfg is not None
    stores.note_resolved_root(ctx, "demo", cfg)
    assert _row(ctx).resolved_root is None


def _offsite_file(ctx: AppContext, tmp_path: Path) -> tuple[int, int]:
    """A copy in ``offsite`` (root ``a``): its storage location id and generation."""
    (tmp_path / "a").mkdir(exist_ok=True)
    data = b"offsite data"
    (tmp_path / "a" / "x.dat").write_bytes(data)
    with TestClient(create_api(ctx)) as client:
        created = client.post(
            "/projects/demo/files",
            json={
                "path": "x.dat",
                "hash": hashlib.md5(data).hexdigest(),
                "size": len(data),
                "storage_location": "offsite",
            },
        )
    assert created.status_code == 201, created.text
    row = _row(ctx)
    [(_, generation)] = _copies(ctx, row.id)
    return row.id, generation


@pytest.mark.req("STO-19", "SVC-12")
def test_a_changed_url_forgets_the_resolved_root(
    ctx: AppContext, blocks: FakeResolver, tmp_path: Path
) -> None:
    """A changed configured ``url`` resets once; the first open after it only records."""
    sl_id, generation = _offsite_file(ctx, tmp_path)

    blocks.filesystems["other-fs"] = (f"file://{tmp_path / 'b'}", {})
    cfg = ctx.storage_location_config("demo", "offsite")
    assert cfg is not None
    cfg.block = "other-fs"
    ctx.sync_config()  # the configured url changed: one reset
    assert _row(ctx).resolved_root is None
    assert _copies(ctx, sl_id) == [("pending", generation + 1)]

    stores._seen_roots.clear()  # pyright: ignore[reportPrivateUsage]
    stores.store_for(ctx, "demo", "offsite")
    assert _row(ctx).resolved_root == f"file://{tmp_path / 'b'}"
    assert _copies(ctx, sl_id) == [("pending", generation + 1)]  # not reset again


@pytest.mark.req("STO-19", "SVC-12")
def test_a_move_already_recorded_by_another_process_is_not_reset_again(
    ctx: AppContext,
    blocks: FakeResolver,
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row is compared after it is locked, not as read before the lock."""
    from sqlalchemy.orm.attributes import set_committed_value

    sl_id, generation = _offsite_file(ctx, tmp_path)
    blocks.filesystems["offsite-fs"] = (f"file://{tmp_path / 'b'}", {})
    clock.now += creds.CACHE_TTL + 1
    stores.store_for(ctx, "demo", "offsite")  # "another process" resets and records b
    assert _copies(ctx, sl_id) == [("pending", generation + 1)]

    stores._seen_roots.clear()  # pyright: ignore[reportPrivateUsage]  # this process
    real = models.get_storage_location

    def stale(session, project, name):  # type: ignore[no-untyped-def]
        row = real(session, project, name)
        if row is not None:  # read before the other process committed its move
            set_committed_value(row, "resolved_root", f"file://{tmp_path / 'a'}")
        return row

    monkeypatch.setattr(models, "get_storage_location", stale)
    stores.store_for(ctx, "demo", "offsite")
    assert _copies(ctx, sl_id) == [("pending", generation + 1)]  # not reset twice


@pytest.mark.req("STO-19")
def test_the_recorded_root_is_that_of_the_store_returned(
    ctx: AppContext, blocks: FakeResolver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``store_for`` resolves once: the root recorded is the one it opened."""

    def other(cfg):  # type: ignore[no-untyped-def]
        return f"file://{tmp_path / 'elsewhere'}", {}

    monkeypatch.setattr(stores, "resolve", other, raising=False)
    store = stores.store_for(ctx, "demo", "offsite")
    assert _row(ctx).resolved_root == root_identity(store.url) == f"file://{tmp_path / 'a'}"


@pytest.mark.req("STO-19", "SVC-12")
def test_index_progress_is_not_recorded_over_a_move(
    ctx: AppContext, blocks: FakeResolver, clock: Clock, tmp_path: Path
) -> None:
    """An index run that started before the block's root moved records no progress."""
    from datetime import UTC, datetime

    from heliopuddle.server.models import index as index_db
    from heliopuddle.server.services.index_diff import resolve_location

    sl_id, _ = _offsite_file(ctx, tmp_path)
    loc = resolve_location(ctx, "demo", "offsite")
    assert loc.resolved_root == f"file://{tmp_path / 'a'}"
    checkpoint = index_db.IndexCheckpoint(started_at=datetime.now(UTC))

    blocks.filesystems["offsite-fs"] = (f"file://{tmp_path / 'b'}", {})
    clock.now += creds.CACHE_TTL + 1
    stores.store_for(ctx, "demo", "offsite")  # the move resets progress

    guard = {"expected_identity": loc.config.identity, "expected_root": loc.resolved_root}
    changed = pytest.raises(RuntimeError, match="changed while indexing")
    with changed, ctx.write_session() as session:
        index_db.save_index_checkpoint(session, sl_id, "full", checkpoint, **guard)
    with changed, ctx.write_session() as session:
        index_db.record_index_progress(session, sl_id, "full", checkpoint.started_at, **guard)
    with ctx.sessionmaker() as session:
        assert models.get_index_progress(session, [sl_id]) == {}
    # a run that started after the move records as usual
    fresh = resolve_location(ctx, "demo", "offsite")
    with ctx.write_session() as session:
        index_db.record_index_progress(
            session,
            sl_id,
            "full",
            checkpoint.started_at,
            expected_identity=fresh.config.identity,
            expected_root=fresh.resolved_root,
        )


@pytest.mark.req("STO-19", "SVC-12")
def test_a_moved_root_submits_a_full_index_at_once(
    ctx: AppContext,
    blocks: FakeResolver,
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a restart, the moved root is re-checked by an adoption run (SVC-10)."""
    from heliopuddle.server.services import deploy_adopt

    sl_id, _ = _offsite_file(ctx, tmp_path)  # the first root is recorded: no run
    submitted: list[tuple[str, str, int, int]] = []

    def submit(project: str, storage_location: str, *, project_id: int, storage_location_id: int):  # type: ignore[no-untyped-def]
        with ctx.write_session():  # called after the reset committed
            pass
        submitted.append((project, storage_location, project_id, storage_location_id))
        raise RuntimeError("a failed submission never fails the open")

    monkeypatch.setattr(deploy_adopt, "submit_adoption_run", submit)
    stores.store_for(ctx, "demo", "offsite")
    assert submitted == []

    blocks.filesystems["offsite-fs"] = (f"file://{tmp_path / 'b'}", {})
    clock.now += creds.CACHE_TTL + 1
    stores.store_for(ctx, "demo", "offsite")
    stores.store_for(ctx, "demo", "offsite")
    assert submitted == [("demo", "offsite", 1, sl_id)]
