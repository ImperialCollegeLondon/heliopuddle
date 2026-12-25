"""Running a function on a file in a limited child process (ANA-06)."""

from __future__ import annotations

import errno
import os
import sys
import tempfile
import time
from multiprocessing.util import get_temp_dir
from pathlib import Path
from types import SimpleNamespace

import pytest

from heliopuddle import sandbox
from heliopuddle.sandbox import ChildFailed, LimitExceeded, Limits, run_limited

pytestmark = pytest.mark.req("ANA-06")

HERE = f"{__name__}:"
LIMITS = Limits(memory=200_000_000, timeout=30)


def describe(path: str, extra: str) -> tuple[str, str, int, int]:
    """Read the file and say where and how."""
    return Path(path).read_text(), extra, os.getpid(), os.nice(0)


def fail(path: str) -> None:
    raise ValueError(f"no good: {os.path.basename(path)}")


def grow(path: str) -> int:
    return len(bytearray(2_000_000_000))


def die(path: str) -> None:
    os._exit(1)


def unpack_and_hang(path: str) -> None:
    """As a library that unpacks a file into the temporary folder."""
    with tempfile.NamedTemporaryFile(delete=False) as unpacked:
        unpacked.write(b"x")
    time.sleep(60)


def sleep(path: str) -> None:
    time.sleep(60)


@pytest.fixture
def file(tmp_path: Path) -> str:
    path = tmp_path / "a.txt"
    path.write_text("content")
    return str(path)


@pytest.mark.parametrize("below_root", [True, False])
def test_the_result_comes_back_from_another_process(file: str, below_root: bool) -> None:
    root = os.path.dirname(file) if below_root else None
    limits = Limits(LIMITS.memory, LIMITS.timeout, background=True)
    text, extra, pid, nice = run_limited(HERE + "describe", file, "x", limits=limits, root=root)
    assert (text, extra) == ("content", "x")
    assert pid != os.getpid() and nice == 19 and os.nice(0) < 19


def test_an_error_comes_back_by_name(file: str) -> None:
    with pytest.raises(ChildFailed) as info:
        run_limited(HERE + "fail", file, limits=LIMITS)
    assert (info.value.name, info.value.text) == ("ValueError", "no good: a.txt")


@pytest.mark.skipif(sys.platform != "linux", reason="RLIMIT_AS works on Linux")
def test_too_much_memory_stops_the_child(file: str) -> None:
    with pytest.raises(LimitExceeded) as info:
        run_limited(HERE + "grow", file, limits=LIMITS)
    assert info.value.limit == "memory"


def test_a_crash_does_not_reach_this_process(file: str) -> None:
    with pytest.raises(LimitExceeded):
        run_limited(HERE + "die", file, limits=LIMITS)


def test_too_much_time_stops_the_child(file: str) -> None:
    started = time.monotonic()
    with pytest.raises(LimitExceeded) as info:
        run_limited(HERE + "sleep", file, limits=Limits(LIMITS.memory, 0.5))
    assert info.value.limit == "time" and time.monotonic() - started < 30


def test_a_link_is_not_followed_below_a_root(file: str, tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "link.txt").symlink_to(file)
    with pytest.raises(ChildFailed):
        run_limited(HERE + "describe", str(root / "link.txt"), "x", limits=LIMITS, root=str(root))


def test_the_child_leaves_no_files_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    get_temp_dir()  # else the sockets of child processes go there too, for all later tests
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with pytest.raises(LimitExceeded):
        run_limited(HERE + "unpack_and_hang", "x", limits=Limits(LIMITS.memory, 1.5))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "error",
    [OSError(errno.ENOMEM, "Cannot allocate memory"), RuntimeError("can't start new thread")],
)
def test_errors_that_mean_no_memory(error: Exception) -> None:
    assert sandbox._is_out_of_memory(error)
    assert not sandbox._is_out_of_memory(OSError(errno.EINVAL, "Invalid argument"))


def test_the_main_module_is_loaded_once_for_all_children(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, wanted in (("prefect.engine", ["prefect.engine"]), ("pytest.__main__", [])):
        main = SimpleNamespace(__spec__=SimpleNamespace(name=name))
        monkeypatch.setitem(sys.modules, "__main__", main)
        assert sandbox._main_module() == wanted
    monkeypatch.setitem(sys.modules, "__main__", SimpleNamespace(__spec__=None))
    assert sandbox._main_module() == []
