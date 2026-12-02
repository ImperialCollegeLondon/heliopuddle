"""In header mode the API refuses unsafe requests a browser sent from another site (AUTH-20)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from heliopuddle.server.api import create_api
from tests.local_auth import local_context
from tests.unit import _files_api_helpers as _fixtures

client = _fixtures.client
config_dir = _fixtures.config_dir

pytestmark = pytest.mark.req("AUTH-20")

BODY = {"path": "a.dat", "hash": "0" * 32}


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Referer": "https://evil.example/page"},
    ],
)
def test_a_cross_site_post_is_refused(client: TestClient, headers: dict[str, str]) -> None:
    r = client.post("/projects/demo/files/check", json=BODY, headers=headers)
    assert r.status_code == 403
    assert "cross-site" in r.text or "another site" in r.text


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Origin": "http://testserver"},
        {"Sec-Fetch-Site": "same-origin", "Origin": "http://testserver"},
        {"Origin": "https://hp.example", "X-Forwarded-Host": "hp.example"},
    ],
)
def test_same_origin_and_non_browser_posts_pass(
    client: TestClient, headers: dict[str, str]
) -> None:
    assert client.post("/projects/demo/files/check", json=BODY, headers=headers).status_code == 200


def test_reads_are_not_checked(client: TestClient) -> None:
    assert client.get("/projects", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200


def test_bearer_modes_are_not_checked(tmp_path: Path, config_dir: Path, migrated_db: Path) -> None:
    # A browser never attaches a bearer token by itself, so no cross-site request is authenticated.
    ctx = local_context(tmp_path, config_dir, migrated_db)
    try:
        with TestClient(create_api(ctx)) as c:
            r = c.post("/auth/token", data={}, headers={"Origin": "https://evil.example"})
            assert r.status_code != 403
    finally:
        ctx.dispose()
