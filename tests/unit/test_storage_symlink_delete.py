"""Deletes never follow a symbolic link planted inside a local root (STO-15)."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from heliopuddle.storage import StorageLocation
from heliopuddle.storage.paths import SymlinkError
from tests.unit import _files_api_helpers as _fixtures
from tests.unit._files_api_helpers import _add

client = _fixtures.client
config_dir = _fixtures.config_dir
no_verify = _fixtures.no_verify

pytestmark = pytest.mark.req("STO-15")


def _plant(root: Path, outside: Path, data: bytes = b"x") -> Path:
    """``root/dir`` becomes a link to ``outside/dir``, which holds a lookalike ``f.dat``."""
    (outside / "dir").mkdir(parents=True)
    victim = outside / "dir" / "f.dat"
    victim.write_bytes(data)
    original = root / "dir" / "f.dat"
    if original.exists():
        stat = original.stat()
        os.utime(victim, ns=(stat.st_atime_ns, stat.st_mtime_ns))  # same size and mtime
        shutil.rmtree(root / "dir")
    (root / "dir").symlink_to(outside / "dir")
    return victim


@pytest.fixture
def loc(tmp_path: Path) -> StorageLocation:
    (tmp_path / "root").mkdir()
    return StorageLocation(f"file://{tmp_path / 'root'}")


def test_info_exists_and_rm_refuse_a_linked_directory(loc: StorageLocation, tmp_path: Path) -> None:
    victim = _plant(tmp_path / "root", tmp_path / "outside")
    with pytest.raises(SymlinkError):
        loc.info("dir/f.dat")
    with pytest.raises(SymlinkError):
        loc.exists("dir/f.dat")
    with pytest.raises(SymlinkError):
        loc.rm("dir/f.dat")
    assert victim.exists()


def test_rm_refuses_a_linked_file_and_keeps_both(loc: StorageLocation, tmp_path: Path) -> None:
    target = tmp_path / "secret.txt"
    target.write_text("s")
    (tmp_path / "root" / "link.txt").symlink_to(target)
    with pytest.raises(SymlinkError):
        loc.rm("link.txt")
    assert target.exists()
    assert (tmp_path / "root" / "link.txt").is_symlink()


def test_rm_does_not_follow_a_link_swapped_in_after_the_check(
    loc: StorageLocation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The check passes, then the directory is swapped for a link before the delete.
    (tmp_path / "root" / "dir").mkdir()
    (tmp_path / "root" / "dir" / "f.dat").write_bytes(b"x")
    monkeypatch.setattr(StorageLocation, "refuse_symlink", lambda self, path: None)
    victim = _plant(tmp_path / "root", tmp_path / "outside")
    with pytest.raises(SymlinkError):
        loc.rm("dir/f.dat")
    assert victim.exists()


def test_rm_still_removes_ordinary_files(loc: StorageLocation, tmp_path: Path) -> None:
    (tmp_path / "root" / "a" / "b").mkdir(parents=True)
    (tmp_path / "root" / "a" / "b" / "f.dat").write_bytes(b"x")
    (tmp_path / "root" / "top.dat").write_bytes(b"x")
    loc.rm("a/b/f.dat")
    loc.rm("top.dat")
    assert not (tmp_path / "root" / "a" / "b" / "f.dat").exists()
    assert not (tmp_path / "root" / "top.dat").exists()
    with pytest.raises(FileNotFoundError):
        loc.rm("a/b/f.dat")
    with pytest.raises(FileNotFoundError):
        loc.rm("missing/f.dat")


@pytest.mark.req("API-08")
def test_api_delete_leaves_a_file_behind_a_planted_link(
    client: TestClient, store: Path, tmp_path: Path
) -> None:
    rec = _add(client, store, "dir/f.dat")
    victim = _plant(store, tmp_path / "outside")
    r = client.delete(f"/files/{rec['id']}")
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "unknown"
    assert victim.exists()
