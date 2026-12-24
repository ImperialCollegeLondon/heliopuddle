"""Running a function on a file in a limited child process (ANA-06)."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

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
