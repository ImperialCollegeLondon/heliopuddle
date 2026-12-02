"""Local reads, writes, moves and cleanups never follow a link swapped in after the check (STO-15).

Each test disables the up-front check (as if the link appeared just after it)
and plants ``root/d`` as a link to a directory outside the root.
"""

from __future__ import annotations

import io
from pathlib import Path

import numpy as np
import pytest

from heliopuddle.storage import StorageLocation
from heliopuddle.storage.paths import SymlinkError

pytestmark = pytest.mark.req("STO-15")


@pytest.fixture
def loc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StorageLocation:
    (tmp_path / "root").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.txt").write_text("SECRET")
    (tmp_path / "root" / "d").symlink_to(outside)
    (tmp_path / "root" / "ok").mkdir()
    (tmp_path / "root" / "ok" / "a.txt").write_text("a")
    monkeypatch.setattr(StorageLocation, "refuse_symlink", lambda self, path: None)
    return StorageLocation(f"file://{tmp_path / 'root'}")


def test_a_read_does_not_follow(loc: StorageLocation) -> None:
    with pytest.raises(SymlinkError):
        loc.open_read("d/f.txt")
    with loc.open_read("ok/a.txt") as f:
        assert f.read() == b"a"


def test_a_read_of_a_fifo_is_refused_without_blocking(loc: StorageLocation, tmp_path: Path) -> None:
    import os

    os.mkfifo(tmp_path / "root" / "ok" / "pipe")
    with pytest.raises(SymlinkError):
        loc.open_read("ok/pipe")


def test_a_write_does_not_follow(loc: StorageLocation, tmp_path: Path) -> None:
    with pytest.raises(SymlinkError):
        loc.write("d/f.txt", io.BytesIO(b"PWNED"))
    assert (tmp_path / "outside" / "f.txt").read_text() == "SECRET"
    loc.write("new/dir/b.txt", io.BytesIO(b"b"))  # missing directories are still created
    assert (tmp_path / "root" / "new" / "dir" / "b.txt").read_bytes() == b"b"


def test_a_failed_write_cleans_up_without_following(loc: StorageLocation, tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "w").mkdir()

    class Swaps(io.RawIOBase):
        """Fails part-way, after ``w`` was swapped for a link to the outside directory."""

        def readinto(self, b: bytearray) -> int:  # type: ignore[override]
            if (root / "w").is_dir() and not (root / "w").is_symlink():
                (root / "w" / "f.txt").unlink()
                (root / "w").rmdir()
                (root / "w").symlink_to(tmp_path / "outside")
            raise OSError("source failed")

    with pytest.raises(OSError, match="source failed"):
        loc.write("w/f.txt", Swaps())  # type: ignore[arg-type]
    assert (tmp_path / "outside" / "f.txt").read_text() == "SECRET"


def test_a_move_does_not_follow(loc: StorageLocation, tmp_path: Path) -> None:
    with pytest.raises(SymlinkError):
        loc.move("ok/a.txt", "d/f.txt")
    with pytest.raises(SymlinkError):
        loc.move("d/f.txt", "ok/stolen.txt")
    assert (tmp_path / "outside" / "f.txt").read_text() == "SECRET"
    loc.move("ok/a.txt", "ok/c.txt")
    assert (tmp_path / "root" / "ok" / "c.txt").read_text() == "a"


def test_a_local_preview_does_not_follow(tmp_path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    from heliopuddle.preview import build_preview

    root, outside = tmp_path / "root", tmp_path / "outside"
    (root / "d").mkdir(parents=True)
    outside.mkdir()
    pq.write_table(pa.table({"secret": np.arange(3)}), outside / "x.parquet")
    (root / "d").rmdir()
    (root / "d").symlink_to(outside)
    preview = build_preview(
        file_id=1,
        name="d/x.parquet",
        opener=lambda: (outside / "x.parquet").open("rb"),
        size=(outside / "x.parquet").stat().st_size,
        max_bytes=10**9,
        local_path=str(root / "d" / "x.parquet"),
        local_root=str(root),
    )
    assert preview.kind == "error"
    assert "SymlinkError" in (preview.message or "")
