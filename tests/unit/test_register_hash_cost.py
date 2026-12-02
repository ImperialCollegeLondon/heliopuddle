"""A registration cannot make the server re-read objects it need not read (API-23, SVC-02)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from heliopuddle.storage import StorageLocation
from tests.unit import _files_api_helpers as _fixtures

client = _fixtures.client
config_dir = _fixtures.config_dir

pytestmark = [pytest.mark.req("SVC-02"), pytest.mark.req("API-23")]

DATA = b"x" * 4096


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Paths whose content was read to hash them."""
    seen: list[str] = []
    original = StorageLocation.md5

    def counting(self: StorageLocation, path: str) -> str:
        seen.append(path)
        return original(self, path)

    monkeypatch.setattr(StorageLocation, "md5", counting)
    return seen


def _register(client: TestClient, size: int, digest: str) -> dict:
    r = client.post("/projects/demo/files", json={"path": "big.dat", "hash": digest, "size": size})
    assert r.status_code in (200, 201), r.text
    return r.json()


def test_a_declared_size_that_differs_is_unknown_without_reading(
    client: TestClient, store: Path, reads: list[str]
) -> None:
    (store / "big.dat").write_bytes(DATA)
    file = _register(client, 0, hashlib.md5(b"").hexdigest())
    assert file["state"] == "unknown"
    assert reads == []


def test_repeating_a_failed_registration_does_not_read_again(
    client: TestClient, store: Path, reads: list[str]
) -> None:
    (store / "big.dat").write_bytes(DATA)
    wrong = hashlib.md5(b"something else").hexdigest()
    assert _register(client, len(DATA), wrong)["state"] == "unknown"
    assert reads == ["big.dat"]
    for _ in range(3):
        assert _register(client, len(DATA), wrong)["state"] == "unknown"
    assert reads == ["big.dat"]  # same size and mtime: the earlier result stands


def test_a_changed_object_is_read_again_and_can_become_available(
    client: TestClient, store: Path, reads: list[str]
) -> None:
    target = store / "big.dat"
    target.write_bytes(DATA)
    good = hashlib.md5(b"y" * 4096).hexdigest()
    assert _register(client, 4096, good)["state"] == "unknown"
    target.write_bytes(b"y" * 4096)
    stat = target.stat()
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert _register(client, 4096, good)["state"] == "available"
    assert reads == ["big.dat", "big.dat"]
