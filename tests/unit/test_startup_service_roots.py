"""Startup root checks of storage locations that need Prefect (STO-18, STO-19, STO-20).

A storage location configured through Prefect blocks is fixed in the Prefect
UI, which only runs once the server has started, so no error in its root check
stops startup. An rclone storage location's check waits for its config lock at
most the API wait, and a busy or unreachable remote is a warning too.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from heliopuddle.config import ProjectConfig, load_project
from heliopuddle.server import start
from heliopuddle.server.start import StartupError, ensure_storage_roots
from heliopuddle.storage import StorageRootMissingError
from heliopuddle.storage import credentials as creds
from heliopuddle.storage.rclone import RcloneBusyError
from tests.unit.test_storage_credentials import Clock, FakeResolver


@pytest.fixture
def blocks() -> Iterator[FakeResolver]:
    creds.set_clock(Clock())
    resolver = FakeResolver()
    creds.set_block_resolver(resolver)
    yield resolver
    creds.set_block_resolver(None)
    creds.set_clock(None)


def _project(tmp_path: Path, body: str) -> ProjectConfig:
    path = tmp_path / "p.yaml"
    path.write_text(
        f"project: p\nstorage_locations:\n  - name: primary\n    url: memory://p\n{body}"
    )
    return load_project(path)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


@pytest.mark.req("STO-19")
def test_a_block_location_that_fails_its_root_check_is_a_warning(
    tmp_path: Path, blocks: FakeResolver, caplog: pytest.LogCaptureFixture
) -> None:
    project = _project(
        tmp_path,
        "  - name: bad-proto\n    block: bad-proto\n"
        "  - name: no-root\n    block: no-root\n    create_root: false\n",
    )
    blocks.filesystems["bad-proto"] = ("nosuchproto://x/y", {})
    blocks.filesystems["no-root"] = (f"file://{tmp_path / 'missing'}", {})
    ctx = SimpleNamespace(projects={"p": project})
    with caplog.at_level(logging.WARNING, logger="heliopuddle.server.start"):
        ensure_storage_roots(ctx, blocks=True)  # type: ignore[arg-type]
    warnings = _warnings(caplog)
    assert len(warnings) == 2
    assert "'bad-proto' of project 'p'" in warnings[0]
    assert "'no-root' of project 'p'" in warnings[1] and "does not exist" in warnings[1]
    # The unknown protocol is a problem the storage pages show, not only a log line.
    (problem,) = creds.location_problems(project.storage_location("bad-proto"))
    assert "storage_locations.1.block" in problem and "'nosuchproto'" in problem


@pytest.mark.req("STO-08")
def test_a_location_without_blocks_still_fails_fast(tmp_path: Path) -> None:
    project = _project(
        tmp_path, f"  - name: gone\n    url: file://{tmp_path / 'gone'}\n    create_root: false\n"
    )
    with pytest.raises(StartupError, match="'gone' of project 'p'"):
        ensure_storage_roots(SimpleNamespace(projects={"p": project}))  # type: ignore[arg-type]


RCLONE = (
    "  - name: remote\n    url: rclone://archive/p\n    storage_options: {config_file: /x.conf}\n"
)


@pytest.mark.req("STO-20")
def test_an_rclone_check_waits_at_most_the_limit_and_busy_is_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    limits: list[float | None] = []
    active: list[float | None] = []

    @contextmanager
    def wait_limit(seconds: float | None) -> Iterator[None]:
        limits.append(seconds)
        active.append(seconds)
        try:
            yield
        finally:
            active.pop()

    def busy(cfg: Any) -> Any:
        assert active == [12.5], "the check must run inside the wait limit"
        raise RcloneBusyError("rclone config /x.conf is busy (in use elsewhere)")

    monkeypatch.setattr(start, "wait_limit", wait_limit)
    monkeypatch.setattr(start, "open_location", busy)
    ctx = SimpleNamespace(projects={"p": _project(tmp_path, RCLONE)})
    with caplog.at_level(logging.WARNING, logger="heliopuddle.server.start"):
        ensure_storage_roots(ctx, blocks=True, rclone_wait=12.5)  # type: ignore[arg-type]
    assert limits == [12.5]
    (warning,) = _warnings(caplog)
    assert "'remote' of project 'p'" in warning and "busy" in warning


@pytest.mark.req("STO-20")
def test_a_missing_rclone_root_without_blocks_still_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Missing:
        def ensure_root(self) -> None:
            raise StorageRootMissingError("rclone://archive/p")

    monkeypatch.setattr(start, "open_location", lambda cfg: Missing())
    ctx = SimpleNamespace(projects={"p": _project(tmp_path, RCLONE)})
    with pytest.raises(StartupError, match="'remote' of project 'p'"):
        ensure_storage_roots(ctx, blocks=True, rclone_wait=1.0)  # type: ignore[arg-type]
