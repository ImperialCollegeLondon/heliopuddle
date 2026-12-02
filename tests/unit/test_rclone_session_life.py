# ruff: noqa: F811
"""STO-20, STO-21: a session survives a dead rcd, gives up its lock, and saves tokens promptly."""

from __future__ import annotations

import io
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from heliopuddle.storage import StorageLocation
from heliopuddle.storage.rclone import ConfigSource, configure, manager, set_session_hooks
from heliopuddle.storage.rclone import session as session_module
from heliopuddle.storage.rclone.config import source_from_options
from heliopuddle.storage.rclone.process import Rcd
from tests.unit._rclone_helpers import (  # noqa: F401 - fixtures
    RemoteFactory,
    fake_rclone,
    make_remote,
    short_tmp,
)
from tests.unit.test_rclone_session import MemoryBlocks


def _file(config: Path) -> ConfigSource:
    return source_from_options({"config_file": str(config)})


def _until(check: Callable[[], bool], timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


class CountingLocks:
    """The default local lock, recording each time it is taken."""

    def __init__(self) -> None:
        self.inner = session_module.LocalLocks()
        self.taken: list[float] = []
        self.left: list[float] = []

    @contextmanager
    def __call__(self, names: list[str], timeout: float | None) -> Iterator[None]:
        with self.inner(names, timeout):
            self.taken.append(time.monotonic())
            try:
                yield
            finally:
                self.left.append(time.monotonic())


@pytest.mark.req("STO-20")
def test_a_dead_rcd_is_replaced_by_the_next_call(make_remote: RemoteFactory) -> None:
    config = make_remote()
    locks = CountingLocks()
    set_session_hooks(lock_factory=locks)
    configure(idle=60)  # only the dead rcd may close the session
    loc = StorageLocation("rclone://remote/root", {"config_file": str(config)}, create_root=True)
    loc.write("f.txt", io.BytesIO(b"payload"))
    [first] = manager.sessions
    assert first.rcd is not None
    first.rcd.process.kill()
    first.rcd.process.wait(5)
    # Calls right away: the first one cannot reach rcd and is retried in a new session.
    for _ in range(5):
        assert loc.exists("f.txt")
    assert first.done.wait(5) and first.state == "closed"
    [second] = manager.sessions
    assert second is not first and second.rcd is not None
    assert len(locks.taken) == 2 and len(locks.left) == 1  # the slot was released


@pytest.mark.req("STO-20")
def test_a_dead_rcd_closes_its_session_without_any_call(make_remote: RemoteFactory) -> None:
    configure(idle=60)
    with manager.use(_file(make_remote())) as session:
        assert session.rcd is not None
        session.rcd.process.kill()
        assert session.done.wait(5)  # closed while a caller still held it
    assert manager.sessions == ()


@pytest.mark.req("STO-20")
def test_a_session_gives_up_its_lock_after_max_hold(make_remote: RemoteFactory) -> None:
    source = _file(make_remote())
    locks = CountingLocks()
    set_session_hooks(lock_factory=locks)
    configure(idle=60, max_hold=0.3, handover=0.3)
    inside = threading.Event()
    release = threading.Event()

    def long_call() -> None:
        with manager.use(source):
            inside.set()
            release.wait(10)

    holder = threading.Thread(target=long_call)
    holder.start()
    assert inside.wait(10)
    [first] = manager.sessions
    assert _until(lambda: first.draining)  # past max_hold: no new caller joins
    joined: list[object] = []
    caller = threading.Thread(target=lambda: joined.append(_session_of(source)))
    caller.start()
    time.sleep(0.2)
    assert not joined  # it waits: the call inside finishes first
    release.set()
    holder.join(10)
    caller.join(10)
    assert joined and joined[0] is not first
    assert len(locks.taken) == 2
    # The lock was free for the handover before this process took it again.
    assert locks.taken[1] - locks.left[0] >= 0.25


@pytest.mark.req("STO-20")
def test_a_nested_use_joins_its_draining_session(make_remote: RemoteFactory) -> None:
    source = _file(make_remote())
    configure(max_hold=0.1)
    with manager.use(source) as outer:
        assert _until(lambda: outer.draining)
        with manager.use(source, wait=2) as inner:  # never waits for itself
            assert inner is outer


def _session_of(source: ConfigSource) -> object:
    with manager.use(source) as session:
        return session


@pytest.mark.req("STO-20", "STO-21")
def test_a_refreshed_token_is_saved_while_the_session_is_open(make_remote: RemoteFactory) -> None:
    config = make_remote(refresh="true")
    configure(idle=60)
    with manager.use(_file(config)) as session:
        assert _until(lambda: "token = refreshed" in config.read_text())
        assert session.state == "open"


@pytest.mark.req("STO-20", "STO-21")
@pytest.mark.parametrize("admin_token", [None, "admin-set"])
def test_write_back_keeps_edits_made_to_the_block_meanwhile(
    make_remote: RemoteFactory, caplog: pytest.LogCaptureFixture, admin_token: str | None
) -> None:
    text = make_remote("boxy", refresh="true").read_text()
    blocks = MemoryBlocks(cfg=text)
    set_session_hooks(block_store=blocks)
    manager.poll = 60  # only the final write-back
    with manager.use(ConfigSource("block", "cfg")):
        # An admin edits the block while the session runs.
        edit = text + "description = edited by an admin\n"
        if admin_token:
            edit += f"token = {admin_token}\n"
        blocks.blocks["cfg"] = edit
    manager.close(5)
    saved = blocks.blocks["cfg"]
    assert "description = edited by an admin" in saved
    if admin_token:  # changed on both sides: the block's value wins, nothing to save
        assert "token = admin-set" in saved and "refreshed" not in saved
        assert "boxy.token was changed by rclone" in caplog.text
        assert blocks.saved == []
    else:
        assert "token = refreshed" in saved
        assert len(blocks.saved) == 1


@pytest.mark.req("STO-20", "STO-21")
def test_write_back_survives_a_failed_rcd_stop(
    make_remote: RemoteFactory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    config = make_remote(refresh="true")
    real_stop = Rcd.stop

    def failing_stop(self: Rcd, grace: float = 5.0) -> None:
        real_stop(self, grace)
        raise RuntimeError("stop failed")

    monkeypatch.setattr(Rcd, "stop", failing_stop)
    manager.poll = 60  # only the final write-back
    caplog.set_level(logging.WARNING)
    with manager.use(_file(config)) as session:
        pass
    manager.close(5)
    assert "token = refreshed" in config.read_text()
    assert session.writeback_errors == [] and session.error is None
    assert "stop failed" in caplog.text


@pytest.mark.req("STO-20")
def test_an_unparsable_session_config_is_a_writeback_error(make_remote: RemoteFactory) -> None:
    manager.poll = 60
    with manager.use(_file(make_remote())) as session:
        assert session.directory is not None
        (session.directory / "rclone.conf").write_text("not = a section\n")
    manager.close(5)
    assert session.writeback_errors == [
        "reading the session config failed: rclone session config is not a valid config "
        "(MissingSectionHeaderError)"
    ]
    assert session.error is None


@pytest.mark.req("STO-20")
def test_an_interrupted_acquire_drops_its_reference(
    make_remote: RemoteFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _file(make_remote())
    real = session_module._remaining  # pyright: ignore[reportPrivateUsage]
    calls = iter(range(100))

    def interrupting(deadline: float | None) -> float | None:
        if next(calls) == 1:  # the wait for the session to be ready
            raise KeyboardInterrupt
        return real(deadline)

    monkeypatch.setattr(session_module, "_remaining", interrupting)
    with pytest.raises(KeyboardInterrupt):
        manager.acquire(source)
    monkeypatch.setattr(session_module, "_remaining", real)
    # No reference was left behind: the session closes instead of being held forever.
    assert _until(lambda: manager.sessions == ())
    with manager.use(source, wait=5) as session:
        assert session.refs == 1
