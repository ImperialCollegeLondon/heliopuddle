"""Operations on a storage location whose Prefect block went missing (STO-18).

A missing block makes the storage location incomplete: an operation that
needs it answers ``409 storage_location_incomplete`` and leaves nothing owned
by a token nobody holds, so it can be retried once the block is back.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from heliopuddle.server.api import create_api
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import File, FileStorageLocation
from heliopuddle.server.database.orm import StorageLocation as StorageLocationRow
from heliopuddle.server.schemas import FileState
from heliopuddle.server.services.upload import RepairResult, repair_expired
from heliopuddle.storage import credentials as creds
from tests.unit.test_storage_credentials import Clock, FakeResolver

YAML = """\
project: demo
storage_locations:
  - name: primary
    url: file://{store}
    storage_options:
      auto_mkdir: true
  - name: vault
    url: "file://{{{{ prefect.blocks.secret.vault-root }}}}"
    storage_options:
      auto_mkdir: true
"""

DATA = b"vault data"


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
def vault(tmp_path: Path) -> Path:
    path = tmp_path / "vault"
    path.mkdir()
    return path


@pytest.fixture
def blocks(clock: Clock, vault: Path) -> Iterator[FakeResolver]:
    resolver = FakeResolver()
    resolver.secrets["vault-root"] = str(vault)
    creds.set_block_resolver(resolver)
    yield resolver
    creds.set_block_resolver(None)


@pytest.fixture
def client(ctx: AppContext, blocks: FakeResolver) -> Iterator[TestClient]:
    with TestClient(create_api(ctx)) as c:
        yield c


def _lose_block(blocks: FakeResolver, clock: Clock) -> str:
    value = blocks.secrets.pop("vault-root")
    clock.now += creds.CACHE_TTL + 1
    return value


def _restore_block(blocks: FakeResolver, clock: Clock, value: str) -> None:
    blocks.secrets["vault-root"] = value
    clock.now += creds.CACHE_TTL + 1


def _copies(ctx: AppContext, file_id: int) -> dict[str, tuple[str, str | None]]:
    with ctx.sessionmaker() as session:
        rows = session.execute(
            select(StorageLocationRow.name, FileStorageLocation.state, FileStorageLocation.op_token)
            .join(
                StorageLocationRow, StorageLocationRow.id == FileStorageLocation.storage_location_id
            )
            .where(FileStorageLocation.file_id == file_id)
        ).all()
        return {name: (str(state), token) for name, state, token in rows}


def _assert_incomplete(response: object) -> None:
    from httpx import Response

    assert isinstance(response, Response)
    assert response.status_code == 409, response.text
    assert response.json()["reason"] == "storage_location_incomplete"
    assert "vault-root" in response.json()["detail"]


def _file_on_both(client: TestClient, store: Path, vault: Path) -> int:
    """A file with a copy in ``primary`` and one in ``vault``."""
    body = {"path": "a.dat", "hash": hashlib.md5(DATA).hexdigest(), "size": len(DATA)}
    (vault / "a.dat").write_bytes(DATA)
    created = client.post("/projects/demo/files", json=body | {"storage_location": "vault"})
    assert created.status_code == 201, created.text
    file_id = int(created.json()["id"])
    (store / "a.dat").write_bytes(DATA)
    added = client.post("/projects/demo/files", json=body | {"storage_location": "primary"})
    assert added.status_code in (200, 201), added.text
    assert added.json()["id"] == file_id
    return file_id


@pytest.mark.req("STO-18")
def test_delete_with_an_incomplete_copy_is_409_and_can_be_retried(
    ctx: AppContext,
    client: TestClient,
    blocks: FakeResolver,
    clock: Clock,
    store: Path,
    vault: Path,
) -> None:
    file_id = _file_on_both(client, store, vault)
    value = _lose_block(blocks, clock)

    _assert_incomplete(client.delete(f"/files/{file_id}"))

    # The healthy copy is deleted; the incomplete one waits, owned by nobody.
    assert not (store / "a.dat").exists()
    assert (vault / "a.dat").exists()
    assert _copies(ctx, file_id) == {"primary": ("deleted", None), "vault": ("deleting", None)}

    _restore_block(blocks, clock, value)
    retried = client.delete(f"/files/{file_id}")
    assert retried.status_code == 200, retried.text
    assert retried.json()["deleted_at"] is not None
    assert not (vault / "a.dat").exists()


@pytest.mark.req("STO-18")
def test_repair_on_an_incomplete_location_releases_the_copy(
    ctx: AppContext,
    client: TestClient,
    blocks: FakeResolver,
    clock: Clock,
    store: Path,
    vault: Path,
) -> None:
    file_id = _file_on_both(client, store, vault)
    with ctx.write_session() as session:  # a delete that did not finish
        copy = session.scalars(
            select(FileStorageLocation)
            .join(StorageLocationRow)
            .where(FileStorageLocation.file_id == file_id, StorageLocationRow.name == "vault")
        ).one()
        copy.state = FileState.DELETING
        copy_id = copy.id
    _lose_block(blocks, clock)

    assert repair_expired(copy_id) == RepairResult.INCOMPLETE

    # Left for the next repair, owned by nobody; the healthy copy is untouched.
    assert _copies(ctx, file_id) == {"primary": ("available", None), "vault": ("deleting", None)}
    assert (vault / "a.dat").exists()


@pytest.mark.req("STO-18")
def test_complete_on_an_incomplete_location_can_be_retried(
    ctx: AppContext, client: TestClient, blocks: FakeResolver, clock: Clock, vault: Path
) -> None:
    reservation = client.post(
        "/projects/demo/uploads",
        json={
            "path": "up.dat",
            "hash": hashlib.md5(DATA).hexdigest(),
            "size": len(DATA),
            "storage_location": "vault",
        },
    )
    assert reservation.status_code == 200, reservation.text
    token = reservation.json()["token"]
    assert client.put(f"/uploads/{token}/content", content=DATA).status_code == 204
    value = _lose_block(blocks, clock)

    _assert_incomplete(client.post(f"/uploads/{token}/complete"))

    _restore_block(blocks, clock, value)
    done = client.post(f"/uploads/{token}/complete")
    assert done.status_code == 200, done.text
    assert done.json()["state"] == "available"
    assert (vault / "up.dat").read_bytes() == DATA


@pytest.mark.req("STO-18")
def test_reserve_on_an_incomplete_location_is_409_and_reserves_nothing(
    ctx: AppContext, client: TestClient, blocks: FakeResolver, clock: Clock
) -> None:
    _lose_block(blocks, clock)
    response = client.post(
        "/projects/demo/uploads",
        json={
            "path": "up.dat",
            "hash": hashlib.md5(DATA).hexdigest(),
            "size": len(DATA),
            "storage_location": "vault",
        },
    )
    _assert_incomplete(response)
    with ctx.sessionmaker() as session:
        assert session.scalars(select(File)).all() == []
