"""CLI-18 details of ``sync_file`` against a mock transport, at the client's dependency floors.

Imports only what the core install provides (see test_client_floor.py).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import httpx
import pytest

from heliopuddle.client import FileRecord, HelioPuddleClient, SyncAction
from heliopuddle.client import _retry as retry_module
from heliopuddle.client import _sync as sync_module
from heliopuddle.client import _uploads as uploads_module
from heliopuddle.testing import FakeHelioPuddleClient

NOW = "2026-01-02T03:04:05Z"
DATA = b"local content"
DIGEST = hashlib.md5(DATA).hexdigest()
PROJECT = {"name": "demo", "storage_locations": ["primary", "secondary"]}
FORBIDDEN = {"detail": "no", "required_roles": ["hp-client-storage-read-write"]}


def _copy(location: str, state: str) -> dict[str, Any]:
    return {"storage_location": location, "state": state, "updated_at": NOW}


def _record(*copies: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": 7,
        "project": "demo",
        "path": "a/x.txt",
        "name": "x.txt",
        "series_id": 3,
        "size": len(DATA),
        "hash": DIGEST,
        "hash_algo": "md5",
        "metadata": None,
        "is_latest": True,
        "created_at": NOW,
        "updated_at": NOW,
        "storage_locations": list(copies),
    }


def _routed(routes: dict[str, list[httpx.Response]]) -> tuple[HelioPuddleClient, list[str]]:
    """A client whose answers are queued per ``METHOD path``; ``sent`` lists every request."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = f"{request.method} {request.url.path.removeprefix('/api/v1')}"
        sent.append(key)
        return routes[key].pop(0)

    http = httpx.Client(base_url="http://hp/api/v1", transport=httpx.MockTransport(handler))
    return HelioPuddleClient("http://hp/api/v1", "demo", user="alice", http_client=http), sent


@pytest.fixture
def local(tmp_path: Path) -> Path:
    path = tmp_path / "x.txt"
    path.write_bytes(DATA)
    return path


@pytest.mark.req("CLI-18")
def test_sync_file_hashes_the_local_file_once(monkeypatch: pytest.MonkeyPatch, local: Path) -> None:
    hashed: list[Path] = []
    real = sync_module.file_digest

    def counting(path: Path, *args: Any, **kwargs: Any) -> tuple[str, int]:
        hashed.append(Path(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(sync_module, "file_digest", counting)
    monkeypatch.setattr(uploads_module, "file_digest", counting)
    available = _record(_copy("primary", "available"))
    client, sent = _routed(
        {
            "GET /projects/demo/files/by-path": [httpx.Response(404, json={"detail": "none"})],
            "GET /projects/demo": [httpx.Response(200, json=PROJECT)] * 2,
            "GET /projects/demo/storage-locations/primary": [httpx.Response(403, json=FORBIDDEN)],
            "POST /projects/demo/uploads": [
                httpx.Response(200, json={"mode": "new", "token": "tok", "write_path": "a/x.txt"})
            ],
            "PUT /uploads/tok/content": [httpx.Response(204)],
            "POST /uploads/tok/complete": [httpx.Response(200, json=available)],
        }
    )

    result = client.sync_file(local, "a/x.txt")

    assert result.action == SyncAction.ADDED
    assert hashed == [local]
    assert "POST /uploads/tok/complete" in sent


@pytest.mark.req("CLI-18")
def test_the_default_storage_location_is_the_projects_first_by_name(local: Path) -> None:
    # The API orders copies by storage location id, which need not be the
    # configured order: the first copy listed is not the default's copy.
    listed = _record(_copy("secondary", "available"), _copy("primary", "unknown"))
    fixed = _record(_copy("secondary", "available"), _copy("primary", "available"))
    client, sent = _routed(
        {
            "GET /projects/demo/files/by-path": [httpx.Response(200, json=listed)],
            "GET /projects/demo": [httpx.Response(200, json=PROJECT)],
            "POST /projects/demo/files": [httpx.Response(200, json=fixed)],
        }
    )

    result = client.sync_file(local, "a/x.txt", in_place=True)

    assert result.action == SyncAction.UPDATED
    assert sent.count("POST /projects/demo/files") == 1
    assert sent.count("GET /projects/demo") == 1  # looked up once per client
    again = client.sync_file(local, "a/x.txt", in_place=True, current=FileRecord(**fixed))
    assert again.action == SyncAction.UNCHANGED
    assert sent.count("GET /projects/demo") == 1


@pytest.mark.req("CLI-17", "CLI-18")
def test_sync_file_retries_a_busy_reservation(monkeypatch: pytest.MonkeyPatch, local: Path) -> None:
    waits: list[float] = []
    monkeypatch.setattr(retry_module, "sleep", waits.append)
    busy = httpx.Response(409, json={"detail": "busy"}, headers={"Retry-After": "2"})
    client, sent = _routed(
        {
            "GET /projects/demo/files/by-path": [httpx.Response(404, json={"detail": "none"})],
            "GET /projects/demo": [httpx.Response(200, json=PROJECT)],
            "GET /projects/demo/storage-locations/primary": [httpx.Response(403, json=FORBIDDEN)],
            "POST /projects/demo/uploads": [
                busy,
                httpx.Response(200, json={"mode": "new", "token": "tok", "write_path": "a/x.txt"}),
            ],
            "PUT /uploads/tok/content": [httpx.Response(204)],
            "POST /uploads/tok/complete": [
                httpx.Response(200, json=_record(_copy("primary", "available")))
            ],
        }
    )
    client.busy_retries = 1

    assert client.sync_file(local, "a/x.txt").action == SyncAction.ADDED
    assert sent.count("POST /projects/demo/uploads") == 2
    assert waits == [2.0]


@pytest.mark.req("CLI-14", "CLI-17", "CLI-18")
def test_the_fake_retries_a_busy_path_during_sync(tmp_path: Path, local: Path) -> None:
    fake = FakeHelioPuddleClient(store=tmp_path / "store", busy_retries=2)
    fake.inject_busy("a/x.txt", times=2, retry_after=0.5)

    result = fake.sync_file(local, "a/x.txt")

    assert result.action == SyncAction.ADDED
    assert fake.busy_waits == [0.5, 0.5]
    assert (tmp_path / "store/a/x.txt").read_bytes() == DATA
