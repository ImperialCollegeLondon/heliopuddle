"""Links, FIFOs and other non-files are never indexed, read or followed (STO-15).

SFTP is exercised with a stand-in that behaves like fsspec's SFTP filesystem:
its listing types an entry from ``lstat`` (``link`` for a link, ``file`` for
anything else that is not a directory) and its ``info`` follows links.
"""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fsspec.implementations.local import LocalFileSystem

from heliopuddle.storage import StorageLocation
from heliopuddle.storage.paths import SymlinkError
from heliopuddle.storage.rclone.config import parse_sections, refused_remotes

pytestmark = pytest.mark.req("STO-15")


class FakeSFTP(LocalFileSystem):
    """Local files behind fsspec's SFTP interface (``ftp.lstat``, ``listdir_iter``)."""

    protocol = ("sftp", "ssh")
    cachable = False

    def __init__(self) -> None:
        super().__init__()

        def listdir_iter(path: str) -> list[Any]:
            out = []
            for entry in os.scandir(path):
                st = entry.stat(follow_symlinks=False)
                out.append(SimpleNamespace(
                    filename=entry.name, st_mode=st.st_mode, st_size=st.st_size,
                    st_uid=st.st_uid, st_gid=st.st_gid, st_atime=st.st_atime,
                    st_mtime=st.st_mtime,
                ))  # fmt: skip
            return out

        self.ftp = SimpleNamespace(lstat=os.lstat, listdir_iter=listdir_iter)

    @staticmethod
    def _decode_stat(st: Any, parent_path: str | None = None) -> dict[str, Any]:
        kind = (
            "directory"
            if stat.S_ISDIR(st.st_mode)
            else "link"
            if stat.S_ISLNK(st.st_mode)
            else "file"
        )
        return {
            "name": f"{parent_path.rstrip('/')}/{st.filename}" if parent_path else "",
            "size": st.st_size,
            "type": kind,
            "mtime": datetime.fromtimestamp(st.st_mtime, tz=UTC),
        }

    def ls(self, path: str, detail: bool = False, **kwargs: Any) -> list[Any]:
        stats = [self._decode_stat(s, path) for s in self.ftp.listdir_iter(path)]
        return stats if detail else sorted(s["name"] for s in stats)

    def info(self, path: str, **kwargs: Any) -> dict[str, Any]:
        st = os.stat(path)  # follows links, like paramiko's stat
        kind = "directory" if stat.S_ISDIR(st.st_mode) else "file"
        return {"name": path, "size": st.st_size, "type": kind}


def _tree(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    (root / "sub").mkdir(parents=True)
    (outside / "dir").mkdir(parents=True)
    (outside / "secret.txt").write_text("secret")
    (outside / "dir" / "x.dat").write_text("x")
    (root / "a.dat").write_text("a")
    (root / "sub" / "b.dat").write_text("b")
    (root / "link.txt").symlink_to(outside / "secret.txt")
    (root / "linkdir").symlink_to(outside / "dir")
    os.mkfifo(root / "fifo")
    return root


@pytest.fixture(params=["local", "sftp"])
def loc(request: pytest.FixtureRequest, tmp_path: Path) -> StorageLocation:
    root = _tree(tmp_path)
    location = StorageLocation(f"file://{root}")
    if request.param == "sftp":
        location.fs = FakeSFTP()
    return location


def test_only_regular_files_are_listed(loc: StorageLocation) -> None:
    assert sorted(e.path for e in loc.list_files()) == ["a.dat", "sub/b.dat"]


@pytest.mark.parametrize("path", ["link.txt", "linkdir/x.dat", "fifo"])
def test_links_and_special_files_are_refused(loc: StorageLocation, path: str) -> None:
    with pytest.raises(SymlinkError):
        loc.open_read(path)
    with pytest.raises(SymlinkError):
        loc.info(path)
    with pytest.raises(SymlinkError):
        loc.rm(path)


def test_ordinary_files_still_work(loc: StorageLocation) -> None:
    with loc.open_read("sub/b.dat") as f:
        assert f.read() == b"b"
    assert loc.info("a.dat").size == 1
    assert not loc.exists("missing.dat")


SFTP = "[box]\ntype = sftp\nhost = files.invalid\n"


def test_rclone_sftp_remotes_must_skip_links() -> None:
    refused = refused_remotes(parse_sections(SFTP + "\n[wrap]\ntype = alias\nremote = box:x\n"))
    assert set(refused) == {"box", "wrap"}
    assert "skip_links = true" in refused["box"]
    for value in ("true", "True", "1", "t"):
        assert refused_remotes(parse_sections(SFTP + f"skip_links = {value}\n")) == {}
    assert refused_remotes(parse_sections(SFTP + "skip_links = false\n")) != {}


def test_rclone_inline_and_overridden_sftp_must_skip_links_too() -> None:
    conf = SFTP + "skip_links = true\n"
    conf += "\n[inline]\ntype = crypt\nremote = :sftp,host=files.invalid:/x\n"
    conf += "\n[override]\ntype = alias\nremote = box,skip_links=false:x\n"
    conf += "\n[fine]\ntype = alias\nremote = box:x\n"
    assert set(refused_remotes(parse_sections(conf))) == {"inline", "override"}


@pytest.mark.req("STO-24")
def test_rclone_local_remotes_and_relative_local_paths_are_refused() -> None:
    conf = "[disk]\ntype = local\ncopy_links = true\n\n[plain]\ntype = local\n"
    conf += "\n[rel]\ntype = alias\nremote = data\n"
    conf += "\n[inrel]\ntype = crypt\nremote = :local:etc\n"
    conf += "\n[root]\ntype = alias\nremote = /var/lib/heliopuddle\n"
    conf += "\n[inline]\ntype = crypt\nremote = :local:/etc\n"
    conf += "\n[mixed]\ntype = union\nupstreams = /srv/a:ro\n"
    conf += "\n[mem]\ntype = memory\n"
    refused = refused_remotes(parse_sections(conf))
    # Without the server's local-root rules installed, absolute paths are not refused.
    assert set(refused) == {"disk", "plain", "rel", "inrel"}


@pytest.mark.req("STO-24")
def test_rclone_absolute_local_paths_follow_the_local_root_rules() -> None:
    from heliopuddle.storage.rclone import config

    seen: list[str] = []

    def check(path: str) -> str | None:
        seen.append(path)
        return None if path == "/ok" else "not allowed"

    config.set_local_path_check(check)
    conf = "[root]\ntype = alias\nremote = /var/lib/heliopuddle\n"
    conf += "\n[inline]\ntype = crypt\nremote = :local:/etc\n"
    conf += "\n[mixed]\ntype = union\nupstreams = /srv/a:ro /ok\n"
    conf += "\n[fine]\ntype = alias\nremote = /ok\n"
    refused = refused_remotes(parse_sections(conf))
    assert set(refused) == {"root", "inline", "mixed"}
    assert "not allowed" in refused["root"]
    assert {"/var/lib/heliopuddle", "/etc", "/srv/a", "/ok"} <= set(seen)
