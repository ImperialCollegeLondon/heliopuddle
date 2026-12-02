# ruff: noqa: F811
"""STO-22: starting and stopping rcd never leaks a process or signals a stranger."""

from __future__ import annotations

import ctypes
import signal
import subprocess
from pathlib import Path

import pytest

from heliopuddle.storage.rclone import process
from heliopuddle.storage.rclone.client import RcClient
from tests.unit._rclone_helpers import (  # noqa: F401 - fixtures
    RemoteFactory,
    fake_rclone,
    make_remote,
    short_tmp,
)


@pytest.mark.req("STO-22")
def test_the_child_only_calls_a_prctl_resolved_in_the_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[int, ...]] = []

    def no_dlopen(*args: object, **kwargs: object) -> None:
        raise AssertionError("dlopen after fork")

    monkeypatch.setattr(process, "_PRCTL", lambda *args: calls.append(args) or 0)
    monkeypatch.setattr(ctypes, "CDLL", no_dlopen)
    process._parent_death_signal()  # pyright: ignore[reportPrivateUsage]
    assert calls == [(1, signal.SIGKILL, 0, 0, 0)]


@pytest.mark.req("STO-22")
def test_any_failure_while_waiting_for_rcd_stops_it(
    fake_rclone: Path, make_remote: RemoteFactory, short_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def recording(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        started.append(real_popen(*args, **kwargs))  # type: ignore[call-overload]
        return started[-1]

    def broken(self: RcClient, timeout: float) -> dict[str, object]:
        raise ValueError("an unexpected failure")

    monkeypatch.setattr(subprocess, "Popen", recording)
    monkeypatch.setattr(RcClient, "probe", broken)
    directory = short_tmp / "s"
    directory.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="unexpected"):
        process.start_rcd(str(fake_rclone), make_remote(), directory, timeout=10)
    [rcd] = started
    assert rcd.poll() is not None  # stopped and reaped
    assert rcd not in process._live  # pyright: ignore[reportPrivateUsage]


@pytest.mark.req("STO-22")
def test_a_reaped_rcd_is_never_signalled(monkeypatch: pytest.MonkeyPatch) -> None:
    child = subprocess.Popen(["true"], start_new_session=True)
    child.wait(10)
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(process.os, "killpg", lambda pid, sig: sent.append((pid, sig)))
    process._signal(child, signal.SIGKILL)  # pyright: ignore[reportPrivateUsage]
    assert sent == []  # its PID may belong to another process by now
