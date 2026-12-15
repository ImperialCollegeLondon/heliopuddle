"""The API refuses copies at paths a storage location does not select (API-25)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from heliopuddle.server.api import create_api
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import File, StorageLocation

pytestmark = pytest.mark.req("API-25")

PATHS = "    paths:\n      include: ['**/*.cdf', science]\n      exclude: ['**/.*']\n"


@pytest.fixture
def config_dir(config_dir: Path) -> Path:
    """The demo project with file patterns on ``secondary``."""
    yaml = config_dir / "demo.yaml"
    yaml.write_text(yaml.read_text() + PATHS)
    return config_dir


@pytest.fixture
def client(ctx: AppContext) -> Iterator[TestClient]:
    with TestClient(create_api(ctx)) as c:
        yield c


def _body(path: str, location: str = "secondary", **extra: object) -> dict[str, object]:
    data = b"x"
    return {
        "path": path,
        "hash": hashlib.md5(data).hexdigest(),
        "size": 1,
        "storage_location": location,
        **extra,
    }


def _files(ctx: AppContext) -> int:
    with ctx.sessionmaker() as session:
        return session.scalar(select(func.count()).select_from(File)) or 0


@pytest.mark.parametrize("url", ["/projects/demo/files", "/projects/demo/uploads"])
@pytest.mark.parametrize(
    ("path", "reason"),
    [("a/b.csv", "matches no include glob"), ("science/.hidden.cdf", "matches exclude glob")],
)
def test_unselected_path_is_422_and_nothing_is_written(
    client: TestClient, ctx: AppContext, store: Path, url: str, path: str, reason: str
) -> None:
    r = client.post(url, json=_body(path))
    assert r.status_code == 422, r.text
    detail = r.json()["detail"][0]
    assert detail["loc"] == ["body", "path"]
    assert detail["msg"].startswith("storage location 'secondary': ")
    assert reason in detail["msg"]
    assert _files(ctx) == 0
    assert not (store / path).exists()


def test_overwrite_reservation_is_refused_too(client: TestClient, ctx: AppContext) -> None:
    r = client.post("/projects/demo/uploads", json=_body("a/b.csv", overwrite=True))
    assert r.status_code == 422
    assert _files(ctx) == 0


def test_selected_paths_and_other_storage_locations_are_unchanged(
    client: TestClient, store: Path
) -> None:
    ok = client.post("/projects/demo/uploads", json=_body("science/a.dat"))
    assert ok.status_code == 200, ok.text
    other = client.post("/projects/demo/uploads", json=_body("a/b.csv", "primary"))
    assert other.status_code == 200, other.text


def test_record_shows_paths_and_pruning_pending(client: TestClient, ctx: AppContext) -> None:
    rows = {r["name"]: r for r in client.get("/projects/demo/storage-locations").json()}
    assert rows["secondary"]["paths"] == {
        "project_subfolder": "",
        "include": ["**/*.cdf", "science"],
        "exclude": ["**/.*"],
    }
    assert rows["secondary"]["pruning_pending"] is False
    with ctx.write_session() as session:
        row = session.scalars(
            select(StorageLocation).where(StorageLocation.name == "secondary")
        ).one()
        row.file_patterns_hash = "new"
        row.patterns_applied_hash = "old"
    rows = {r["name"]: r for r in client.get("/projects/demo/storage-locations").json()}
    assert rows["secondary"]["pruning_pending"] is True
    assert rows["primary"]["pruning_pending"] is False
    detail = client.get("/projects/demo/storage-locations/secondary").json()
    assert detail["pruning_pending"] is True
