"""Writes cannot create another name for an existing object (API-24).

On case-insensitive or normalising storage (SMB, Windows, macOS) ``d.csv``,
``D.CSV``, ``d.csv.``, ``d.csv `` and the NFD spelling of a name are one object.
"""

from __future__ import annotations

import hashlib
import unicodedata
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from heliopuddle.storage.paths import alias_problem, path_problem
from tests.unit import _files_api_helpers as _fixtures
from tests.unit._files_api_helpers import _add, _put

client = _fixtures.client
config_dir = _fixtures.config_dir

pytestmark = pytest.mark.req("API-24")

NFD = unicodedata.normalize("NFD", "café.csv")

ALIASES = [
    "d.csv.",
    "d.csv ",
    "dir./x.csv",
    "dir /x.csv",
    "CON",
    "con.txt",
    "Aux.tar.gz",
    "nul .txt",
    "com1",
    "LPT9.log",
    NFD,
]


@pytest.mark.parametrize("path", ALIASES)
def test_alias_spellings_are_refused_for_writes(path: str) -> None:
    assert alias_problem(path) is not None
    assert path_problem(path) is None  # an existing object may have such a name


@pytest.mark.parametrize(
    "path", ["d.csv", "console.txt", "auxiliary.dat", "com10.txt", "café.csv", "a.b/c"]
)
def test_ordinary_names_are_fine(path: str) -> None:
    assert alias_problem(path) is None


@pytest.mark.parametrize("path", ["d.csv.", "CON.txt", NFD])
def test_register_and_reserve_refuse_alias_spellings(client: TestClient, path: str) -> None:
    body = {"path": path, "hash": hashlib.md5(b"x").hexdigest(), "size": 1}
    assert client.post("/projects/demo/files", json=body).status_code == 422
    assert client.post("/projects/demo/uploads", json=body).status_code == 422


def test_a_path_differing_only_in_case_is_a_conflict(client: TestClient, store: Path) -> None:
    first = _add(client, store, "data/d.csv")
    other = _put(store, "data/D.CSV", b"other")
    r = client.post("/projects/demo/files", json=other)
    assert r.status_code == 409, r.text
    assert "letter case" in r.text
    assert client.post("/projects/demo/uploads", json=other).status_code == 409
    # The file itself can still be registered again.
    same = {"path": "data/d.csv", "hash": first["hash"], "size": first["size"]}
    assert client.post("/projects/demo/files", json=same).json()["id"] == first["id"]
    # Once it is deleted the other spelling is free.
    assert client.delete(f"/files/{first['id']}").status_code == 200
    again = client.post("/projects/demo/files", json=other)
    assert again.status_code == 201, again.text


def test_the_index_still_adopts_names_that_exist(client: TestClient, store: Path) -> None:
    # Objects already in a store are not aliases there: indexing takes them as they are.
    from heliopuddle.server import models

    ctx = client.app.state.ctx  # type: ignore[attr-defined]
    with ctx.write_session() as session:
        for path in ("x/A.dat", "x/a.dat", NFD, "x/con.txt"):
            models.register_file(
                session, project="demo", storage_location="primary", path=path,
                hash="0" * 32, size=1, rules=[],
            )  # fmt: skip
