"""Files an index cannot read are catalogued and "need attention" (SVC-35)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from heliopuddle.server.api import create_api
from heliopuddle.server.context import AppContext
from heliopuddle.server.models.search import project_summary
from heliopuddle.server.schemas import FileRead, FileState
from heliopuddle.server.services.index import index
from heliopuddle.server.services.index_models import StorageUnavailableError
from heliopuddle.server.ui.shared.summary import attention_items
from heliopuddle.storage import StorageLocation
from tests.unit._index_helpers import _md5, by_path, put, stores

_FIXTURES = (stores,)  # referenced so ruff sees the imports used

pytestmark = [pytest.mark.req("SVC-35"), pytest.mark.usefixtures("inline_prefect")]


@pytest.fixture
def denied(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """Paths whose content cannot be read."""
    paths: set[str] = set()
    real = StorageLocation.md5

    def md5(self: StorageLocation, path: str) -> str:
        if path in paths:
            raise PermissionError(f"access denied: //server/share/{path}")
        return real(self, path)

    monkeypatch.setattr(StorageLocation, "md5", md5)
    return paths


def copy_of(file: FileRead) -> tuple[FileState, str | None]:
    (copy,) = file.storage_locations
    return copy.state, copy.problem


@pytest.mark.parametrize("location", ["primary", "secondary"])
def test_a_new_file_that_cannot_be_read_is_unknown_until_it_can(
    ctx: AppContext, stores: dict[str, Path], denied: set[str], location: str
) -> None:
    put(stores[location], "a.dat", b"a")
    put(stores[location], "locked_v2.dat", b"secret")
    denied.add("locked_v2.dat")
    for _ in range(2):  # the second changes nothing
        summary = index.fn("demo", location)
        assert summary.failed == 1
        file = by_path(ctx, "locked_v2.dat")
        assert copy_of(file) == (FileState.UNKNOWN, "could not be read: access denied")
        assert (file.size, file.hash, file.is_latest) == (6, "", False)
        assert file.id == by_path(ctx, "a.dat").id + 1

    denied.clear()  # neither its size nor its time changes with its permissions
    assert index.fn("demo", location).failed == 0
    file = by_path(ctx, "locked_v2.dat")
    accepts = location == "primary"
    assert copy_of(file) == (FileState.AVAILABLE if accepts else FileState.UNKNOWN, None)
    assert file.hash == _md5(b"secret")


def test_a_changed_file_that_cannot_be_read_is_unknown_until_it_can(
    ctx: AppContext, stores: dict[str, Path], denied: set[str]
) -> None:
    put(stores["primary"], "a.dat", b"one")
    index.fn("demo", "primary")
    put(stores["primary"], "a.dat", b"changed")
    denied.add("a.dat")
    index.fn("demo", "primary")
    file = by_path(ctx, "a.dat")
    assert copy_of(file) == (FileState.UNKNOWN, "could not be read: access denied")
    assert file.hash == _md5(b"one")  # what hp last accepted
    denied.clear()
    index.fn("demo", "primary")
    file = by_path(ctx, "a.dat")
    assert copy_of(file) == (FileState.AVAILABLE, None) and file.hash == _md5(b"changed")


def test_an_outage_flags_no_files(
    ctx: AppContext, stores: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(20):
        put(stores["primary"], f"{i:02}.dat", b"x")
    index.fn("demo", "primary")
    for i in range(20):
        put(stores["primary"], f"{i:02}.dat", b"changed")
    checks: list[bool] = []

    def check_root(self: StorageLocation) -> bool:
        checks.append(True)
        if len(checks) > 1:  # it goes away after the run has begun
            raise OSError("gone away")
        return True

    def info(self: StorageLocation, path: str) -> Any:
        raise OSError("gone away")

    with monkeypatch.context() as patch:
        patch.setattr(StorageLocation, "check_root", check_root)
        patch.setattr(StorageLocation, "info", info)
        with pytest.raises(StorageUnavailableError):
            index.fn("demo", "primary")
    assert copy_of(by_path(ctx, "00.dat")) == (FileState.AVAILABLE, None)
    assert index.fn("demo", "primary").changed == 20


def _attention(ctx: AppContext) -> list[tuple[str, str]]:
    with ctx.sessionmaker() as session:
        summary = project_summary(session, "demo", ["primary", "secondary"])
    items = attention_items(summary, lambda *a: "files", lambda name: f"storage/{name}", "analysis")
    return [(item.title, item.url) for item in items]


@pytest.mark.req("UI-17")
def test_what_an_index_could_not_do_needs_attention(
    ctx: AppContext, stores: dict[str, Path], denied: set[str]
) -> None:
    put(stores["primary"], "a.dat", b"a")
    put(stores["primary"], "locked.dat", b"x")
    denied.add("locked.dat")
    assert _attention(ctx) == []
    index.fn("demo", "primary")
    assert _attention(ctx) == [
        ("1 index problem on primary", "storage/primary"),
        ("1 unknown copy on primary", "files"),
    ]
    stores["primary"].rename(stores["primary"].parent / "away")
    with pytest.raises(StorageUnavailableError):
        index.fn("demo", "primary")
    assert _attention(ctx)[0] == ("The index of primary failed", "storage/primary")


@pytest.mark.usefixtures("prefect_healthy")
def test_accepting_a_file_that_cannot_be_read_says_so(
    ctx: AppContext, stores: dict[str, Path], denied: set[str]
) -> None:
    put(stores["primary"], "locked.dat", b"x")
    denied.add("locked.dat")
    index.fn("demo", "primary")
    file = by_path(ctx, "locked.dat")
    with TestClient(create_api(ctx), raise_server_exceptions=True) as http:
        url = f"/files/{file.id}/accept"
        refused = http.post(url, json={"storage_location": "primary"})
        assert refused.status_code == 409
        assert "the copy cannot be read (PermissionError)" in refused.json()["detail"]
        denied.clear()
        assert http.post(url, json={"storage_location": "primary"}).status_code == 200
    assert copy_of(by_path(ctx, "locked.dat")) == (FileState.AVAILABLE, None)
