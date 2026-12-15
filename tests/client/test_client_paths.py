"""CLI-19: the client checks a storage location's paths before it writes.

Imports only what the core install provides (see test_client_floor.py).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from heliopuddle.client import (
    HelioPuddleClient,
    HelioPuddleError,
    PathNotSelectedError,
)
from heliopuddle.storage.path_settings import PathSettings
from heliopuddle.testing import FakeHelioPuddleClient

pytestmark = pytest.mark.req("CLI-19")

PATHS = {"project_subfolder": "", "include": ["**/*.cdf"], "exclude": ["**/.*"]}


def _client(
    tmp_path: Path, *, direct_access: bool = True, paths: dict[str, Any] | None = None
) -> tuple[HelioPuddleClient, list[str], Path]:
    store = tmp_path / "store"
    store.mkdir()
    sent: list[str] = []
    detail = {
        "name": "primary",
        "url": f"file://{store}",
        "accept_external_changes": True,
        "active": True,
        "paths": paths or PATHS,
        "direct_access": direct_access,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        key = f"{request.method} {request.url.path.removeprefix('/api/v1')}"
        sent.append(key)
        if key == "GET /projects/demo":
            return httpx.Response(200, json={"name": "demo", "storage_locations": ["primary"]})
        if key == "GET /projects/demo/storage-locations/primary":
            return httpx.Response(200, json=detail)
        raise AssertionError(f"unexpected request {key}")

    http = httpx.Client(base_url="http://hp/api/v1", transport=httpx.MockTransport(handler))
    return (
        HelioPuddleClient("http://hp/api/v1", "demo", user="alice", http_client=http),
        sent,
        store,
    )


@pytest.fixture
def local(tmp_path: Path) -> Path:
    path = tmp_path / "x.dat"
    path.write_bytes(b"data")
    return path


@pytest.mark.parametrize("path", ["a/b.csv", "a/.hidden.cdf"])
def test_direct_write_to_an_unselected_path_leaves_nothing(
    tmp_path: Path, local: Path, path: str
) -> None:
    client, sent, store = _client(tmp_path)
    with pytest.raises(PathNotSelectedError, match="'primary'") as raised:
        client.add_file(local, path)
    assert isinstance(raised.value, ValueError)
    assert raised.value.path == path and raised.value.storage_location == "primary"
    assert list(store.rglob("*")) == []
    assert not any(call.startswith("POST") for call in sent)  # nothing reserved


def test_sync_file_checks_too(tmp_path: Path, local: Path) -> None:
    client, sent, store = _client(tmp_path)
    sent_before = len(sent)
    with pytest.raises(PathNotSelectedError):
        client.sync_file(local, "a/b.csv", current=None)
    assert list(store.rglob("*")) == []
    assert not any(call.startswith(("POST", "PUT")) for call in sent[sent_before:])


def test_a_server_only_storage_location_is_checked_before_the_api_upload(
    tmp_path: Path, local: Path
) -> None:
    client, sent, _ = _client(tmp_path, direct_access=False)
    with pytest.raises(PathNotSelectedError):
        client.add_file(local, "a/b.csv")
    assert not any(call.startswith(("POST", "PUT")) for call in sent)


def test_the_project_subfolder_is_checked(tmp_path: Path, local: Path) -> None:
    client, _, _ = _client(tmp_path, paths={"project_subfolder": "mirror"})
    with pytest.raises(PathNotSelectedError, match="project_subfolder"):
        client.add_file(local, "other/x.dat")


def test_a_newer_server_key_under_paths_is_ignored(tmp_path: Path) -> None:
    client, _, _ = _client(tmp_path, paths={**PATHS, "future_key": 1})
    assert client.get_storage_location("primary").paths.include == ("**/*.cdf",)


def test_the_fake_refuses_the_same_way(tmp_path: Path, local: Path) -> None:
    store = tmp_path / "fake-store"
    fake = FakeHelioPuddleClient(
        "demo",
        store=store,
        storage_paths={"primary": PathSettings(include=["**/*.cdf"], exclude=["**/.*"])},
    )
    with pytest.raises(PathNotSelectedError, match="'primary'"):
        fake.add_file(local, "a/b.csv")
    with pytest.raises(PathNotSelectedError):
        fake.sync_file(local, "a/.x.cdf")
    assert fake.live_paths() == []
    assert not store.exists() or list(store.rglob("*")) == []
    with pytest.raises(HelioPuddleError) as refused:
        fake.register_file("a/b.csv", "0" * 32, 1)
    assert refused.value.status_code == 422
    assert fake.add_file(local, "a/b.cdf").path == "a/b.cdf"
    record = fake.list_storage_locations()[0]
    assert record.paths.include == ("**/*.cdf",) and not record.pruning_pending
