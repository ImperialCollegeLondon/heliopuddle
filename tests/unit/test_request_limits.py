"""Limits on paths, metadata and request bodies (API-24)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from heliopuddle.settings import Settings
from heliopuddle.storage.paths import MAX_PATH_BYTES, MAX_SEGMENT_BYTES, path_problem
from tests.unit import _files_api_helpers as _fixtures
from tests.unit._files_api_helpers import _add, _put
from tests.unit._ui_auth_helpers import AuthFactory, login, ui

client = _fixtures.client
config_dir = _fixtures.config_dir

pytestmark = pytest.mark.req("API-24")

LIMIT = 200_000


@pytest.fixture
def settings(tmp_path: Path, config_dir: Path) -> Settings:
    return Settings(config_dir=config_dir, data_dir=tmp_path / "data", max_request_size=LIMIT)


BAD_PATHS = [
    "a\x00b.txt",
    "a\nb.txt",
    "a\rb.txt",
    "a\tb.txt",
    "a\x1bb.txt",
    "a\x7fb.txt",
    "a\x85b.txt",
    "a\u2028b.txt",
    "\ud800.txt",
    "x" * (MAX_PATH_BYTES + 1),
    "é" * (MAX_PATH_BYTES // 2) + "x",  # 1,025 bytes in UTF-8
    "a/" + "b" * (MAX_SEGMENT_BYTES + 1),
]


@pytest.mark.parametrize("path", BAD_PATHS)
def test_control_characters_and_long_paths_are_refused(path: str) -> None:
    assert path_problem(path) is not None


def test_ordinary_and_limit_length_paths_are_fine() -> None:
    assert path_problem("science/mag/l2/2026/01/imap_mag_l2_norm_20260101_v001.cdf") is None
    assert path_problem("données/été/ü.csv") is None
    segment = "b" * MAX_SEGMENT_BYTES
    assert path_problem("/".join([segment] * 4)[:MAX_PATH_BYTES].rstrip("/")) is None


def test_long_path_messages_do_not_echo_the_path() -> None:
    problem = path_problem("x" * 5000)
    assert problem is not None and len(problem) < 200


@pytest.mark.parametrize("path", ["a\x00b.txt", "a\nb.txt", "x" * 5000])
def test_the_api_refuses_bad_paths_with_422(client: TestClient, path: str) -> None:
    body = {"path": path, "hash": hashlib.md5(b"x").hexdigest(), "size": 1}
    assert client.post("/projects/demo/files", json=body).status_code == 422
    assert client.post("/projects/demo/uploads", json=body).status_code == 422
    assert client.post("/projects/demo/files/check", json=body).status_code == 422
    r = client.get("/projects/demo/files/by-path", params={"path": path})
    assert r.status_code == 422


def test_metadata_is_capped(client: TestClient, store: Path) -> None:
    big = {"k": "v" * (64 * 1024)}
    body = _put(store, "m/a.dat", b"x") | {"metadata": big}
    assert client.post("/projects/demo/files", json=body).status_code == 422
    rec = _add(client, store, "m/b.dat", metadata={"small": 1})
    r = client.patch(f"/files/{rec['id']}/metadata", json=big)
    assert r.status_code == 422
    assert client.patch(f"/files/{rec['id']}/metadata", json={"k": "v" * 1000}).status_code == 200


def test_request_bodies_over_the_limit_get_413(client: TestClient) -> None:
    padding = {"path": "a.dat", "hash": "0" * 32, "size": 1, "x": "y" * LIMIT}
    assert client.post("/projects/demo/files", json=padding).status_code == 413

    def chunks() -> Iterator[bytes]:  # no Content-Length: counted as it arrives
        yield b'{"path": "a.dat", "x": "'
        for _ in range(LIMIT // 1000 + 1):
            yield b"y" * 1000
        yield b'"}'

    r = client.post(
        "/projects/demo/files", content=chunks(), headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 413


def test_upload_content_is_not_capped_by_the_request_limit(client: TestClient) -> None:
    data = b"z" * (LIMIT * 2)
    body = {"path": "big/c.dat", "hash": hashlib.md5(data).hexdigest(), "size": len(data)}
    reserved = client.post("/projects/demo/uploads", json=body)
    assert reserved.status_code in (200, 201), reserved.text
    token = reserved.json()["token"]
    r = client.put(f"/uploads/{token}/content", content=data)
    assert r.status_code < 400, r.text


def test_the_ui_caps_form_bodies_too() -> None:
    browser = ui(AuthFactory(), max_request_size=LIMIT)
    assert login(browser, password="p" * (LIMIT + 1)).status_code == 413
