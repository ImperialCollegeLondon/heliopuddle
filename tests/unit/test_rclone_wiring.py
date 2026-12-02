"""Server wiring of the rclone backend: config rules, API, hooks (STO-05, STO-20, DEP-21)."""

from __future__ import annotations

import contextlib
import shutil
import stat
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from heliopuddle.config import ConfigError, load_project
from heliopuddle.server.api import create_api
from heliopuddle.server.api.errors import install_rclone_busy
from heliopuddle.server.context import AppContext, set_context
from heliopuddle.server.services import rclone_hooks
from heliopuddle.settings import Settings
from heliopuddle.storage import backends, rclone
from heliopuddle.storage import credentials as creds
from heliopuddle.storage.rclone import waits

REMOTE_CONF = "[archive]\ntype = memory\n"


@pytest.fixture
def fake_rclone(tmp_path: Path) -> Path:
    exe = tmp_path / "bin" / "rclone"
    exe.parent.mkdir()
    exe.write_text('#!/bin/sh\n[ "$1" = version ] && echo "rclone v1.76.0"\nexit 0\n')
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe


@pytest.fixture
def installed(settings: Settings, fake_rclone: Path) -> Iterator[Settings]:
    """install_rclone with a fake binary; everything restored afterwards."""
    configured = settings.model_copy(update={"rclone_binary": str(fake_rclone)})
    rclone_hooks.install_rclone(configured)
    yield configured
    creds.unregister_problem_check(rclone_hooks.rclone_problems)
    rclone.set_session_hooks(None, None)
    rclone.configure(binary=None, auto_download=True, max_hold=300, handover=0, spool_dir=None)
    rclone_hooks._installed = False  # pyright: ignore[reportPrivateUsage]


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "rclone-project.yaml"
    path.write_text(body)
    return path


@pytest.mark.req("STO-05")
def test_server_only_is_the_rclone_protocol() -> None:
    assert backends.server_only("rclone://archive/a/b")
    assert backends.server_only("RCLONE://archive")
    assert not backends.server_only("file:///data")
    assert not backends.server_only("prefect-block:x")
    assert not backends.server_only(None)
    assert not backends.server_only("relative/path")


@pytest.mark.req("STO-05")
def test_rclone_cannot_be_the_first_storage_location(tmp_path: Path) -> None:
    body = """\
project: p
storage_locations:
  - name: remote
    url: rclone://archive/p
    storage_options: {config_file: /x/rclone.conf}
  - name: primary
    url: file:///data
"""
    with pytest.raises(ConfigError, match=r"first storage location .* cannot be an rclone") as e:
        load_project(_write(tmp_path, body))
    assert f"storage location 'remote': {backends.FIRST_LOCATION_SERVER_ONLY}" in str(e.value)


@pytest.mark.req("STO-05", "STO-20")
def test_rclone_after_the_first_storage_location_needs_services(tmp_path: Path) -> None:
    body = f"""\
project: p
storage_locations:
  - name: primary
    url: file://{tmp_path}/data
  - name: remote
    url: rclone://archive/p
    storage_options: {{config_file: {tmp_path}/rclone.conf}}
"""
    project = load_project(_write(tmp_path, body))
    primary, remote = project.storage_locations
    assert not primary.needs_services
    assert remote.needs_services


@pytest.mark.req("STO-20")
def test_problems_name_a_missing_binary(settings: Settings, tmp_path: Path) -> None:
    rclone.configure(binary=str(tmp_path / "missing"), auto_download=False)
    try:
        problems = rclone_hooks.rclone_problems(
            "rclone://archive/p", {"config_file": str(tmp_path / "rclone.conf")}
        )
    finally:
        rclone.configure(binary=None, auto_download=True)
    assert len(problems) == 1
    assert "not an executable" in problems[0]


@pytest.mark.req("STO-20", "DEP-21")
def test_problems_name_an_rclone_too_old_to_use(settings: Settings, tmp_path: Path) -> None:
    old = tmp_path / "rclone"
    old.write_text('#!/bin/sh\necho "rclone v1.60.1-DEV"\n')
    old.chmod(0o755)
    rclone.configure(binary=str(old), auto_download=False)
    try:
        problems = rclone_hooks.rclone_problems(
            "rclone://archive/p", {"config_file": str(tmp_path / "rclone.conf")}
        )
    finally:
        rclone.configure(binary=None, auto_download=True)
    assert problems == [f"rclone {str(old)!r} is version 1.60.1; hp needs rclone 1.76.0 or newer"]


@pytest.mark.req("STO-20")
def test_problems_for_config_sources_and_remotes(installed: Settings, tmp_path: Path) -> None:
    conf = tmp_path / "rclone.conf"
    check = rclone_hooks.rclone_problems
    assert check("file:///data", {}) == []
    assert "exactly one of" in check("rclone://archive/p", {})[0]
    assert "does not exist" in check("rclone://archive/p", {"config_file": str(conf)})[0]

    conf.write_text(REMOTE_CONF)
    rclone_hooks._cache.clear()  # pyright: ignore[reportPrivateUsage]
    assert check("rclone://archive/p", {"config_file": str(conf)}) == []
    assert check("rclone://other/p", {"config_file": str(conf)}) == [
        f"rclone remote 'other' is not defined in config file {str(conf)!r}"
    ]
    # parsed by the filesystem itself: its remote names and its options
    assert (
        "not an rclone remote name" in check("rclone://bad$name/p", {"config_file": str(conf)})[0]
    )
    assert "verify" in check("rclone://archive/p", {"config_file": str(conf), "verify": "x"})[0]


@pytest.mark.req("STO-20")
def test_problem_lookups_are_cached(
    installed: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = tmp_path / "rclone.conf"
    conf.write_text(REMOTE_CONF)
    calls: list[str] = []
    real = rclone_hooks.load_config

    def counting(source: Any, store: Any) -> str:
        calls.append(source.name)
        return real(source, store)

    monkeypatch.setattr(rclone_hooks, "load_config", counting)
    for _ in range(3):
        assert rclone_hooks.rclone_problems("rclone://archive/p", {"config_file": str(conf)}) == []
    assert len(calls) == 1


@pytest.mark.req("STO-20", "DEP-21")
def test_install_configures_hooks_and_settings(installed: Settings) -> None:
    assert isinstance(rclone.manager.block_store, rclone_hooks.PrefectConfigBlockStore)
    assert rclone.manager.lock_factory is rclone_hooks.prefect_lock
    assert rclone.find_rclone() == installed.rclone_binary
    assert rclone.manager.max_hold == 300 and rclone.manager.handover == rclone_hooks.HANDOVER
    # Uploads spool under the data dir, not /tmp; rcd's socket dir stays short.
    spool = installed.data_dir / "rclone-spool"
    assert rclone.manager.spool_dir == str(spool) and rclone.manager.tmp_dir is None
    assert stat.S_IMODE(spool.stat().st_mode) == 0o700
    # replace=False keeps an earlier install (a flow-run process, or a test's hooks).
    rclone.set_session_hooks(None, None)
    rclone_hooks.install_rclone(installed, replace=False)
    assert rclone.manager.block_store is None


@pytest.mark.req("STO-20")
def test_prefect_lock_creates_limits_and_holds_every_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[tuple[str, int]] = []
    held: list[tuple[list[str], float | None, bool]] = []

    @contextlib.contextmanager
    def fake_concurrency(names: list[str], **kw: Any) -> Iterator[None]:
        held.append((names, kw["timeout_seconds"], kw["strict"]))
        yield

    monkeypatch.setattr(
        rclone_hooks, "ensure_concurrency_limit", lambda n, s: created.append((n, s))
    )
    monkeypatch.setattr(rclone_hooks, "hp_concurrency", fake_concurrency)
    with rclone_hooks.prefect_lock(["rclone:a", "rclone:b"], 5.0):
        pass
    assert created == [("rclone:a", 1), ("rclone:b", 1)]
    assert held == [(["rclone:a", "rclone:b"], 5.0, True)]


class _FakeBlock:
    store: ClassVar[dict[str, str]] = {}

    def __init__(self, contents: str) -> None:
        self.config_file_contents = contents

    @classmethod
    def load(cls, name: str, _sync: bool = True) -> _FakeBlock:
        if name not in cls.store:
            raise ValueError(f"Unable to find block document named {name}")
        return cls(cls.store[name])

    def save(self, name: str, overwrite: bool = False, _sync: bool = True) -> None:
        assert overwrite
        self.store[name] = self.config_file_contents


@pytest.mark.req("STO-20")
def test_block_store_loads_and_saves_config_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeBlock.store = {"sp": REMOTE_CONF}
    monkeypatch.setattr(rclone_hooks, "config_block_class", lambda: _FakeBlock)
    store = rclone_hooks.PrefectConfigBlockStore()
    assert store.load("sp") == REMOTE_CONF
    store.save("sp", REMOTE_CONF + "token = new\n")
    assert _FakeBlock.store["sp"].endswith("token = new\n")
    with pytest.raises(LookupError):
        store.load("missing")


@pytest.mark.req("STO-20")
def test_block_class_matches_the_managed_file_transfer_block() -> None:
    cls = rclone_hooks.config_block_class()
    assert cls.get_block_type_name() == "RClone Remote Config File [ManagedFileTransfer]"
    assert {"remote_name", "config_file_contents"} <= set(cls.model_fields)


def _busy_app(wait: float) -> FastAPI:
    app = FastAPI()
    install_rclone_busy(app, lambda: wait)

    @app.get("/wait")
    def current_wait() -> dict[str, float | None]:
        return {"wait": waits.remaining(waits.current_deadline())}

    @app.get("/stream")
    def stream() -> StreamingResponse:
        time.sleep(0.6)  # before the response starts: counts against the deadline
        before = waits.remaining(waits.current_deadline())

        def body() -> Iterator[bytes]:
            yield f"{before:.2f} {waits.remaining(waits.current_deadline()):.2f}".encode()

        return StreamingResponse(body())

    @app.get("/busy")
    def busy() -> None:
        raise rclone.RcloneBusyError("config block 'sp' is in use")

    return app


@pytest.mark.req("STO-20")
def test_api_requests_wait_a_bounded_time_and_answer_503() -> None:
    with TestClient(_busy_app(7.5)) as client:
        assert 7.0 < client.get("/wait").json()["wait"] <= 7.5
        response = client.get("/busy")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "8"
    assert response.json()["reason"] == "rclone_busy"


@pytest.mark.req("STO-20")
def test_a_request_shares_one_deadline_until_its_response_streams() -> None:
    with TestClient(_busy_app(2.0)) as client:
        before, streaming = map(float, client.get("/stream").text.split())
    assert before < 1.5  # the time spent in the handler counted
    assert streaming > 1.8  # once streaming, each read waits the limit afresh


@pytest.mark.req("STO-20")
def test_every_wait_of_a_request_shares_one_deadline() -> None:
    from heliopuddle.storage.rclone import ConfigSource, RcloneBusyError, manager, wait_limit

    source = ConfigSource("file", "/nowhere/rclone.conf")
    with manager.lock_factory([source.lock_name], None):  # held "elsewhere"
        started = time.monotonic()
        with wait_limit(0.4):
            for _ in range(3):  # e.g. a delete touching three copies
                with pytest.raises(RcloneBusyError), manager.use(source):
                    pass
        assert time.monotonic() - started < 0.9  # not 3 x 0.4s


@pytest.mark.req("STO-05")
def test_rclone_locations_have_no_direct_access(
    tmp_path: Path, store: Path, settings: Settings, migrated_db: Path
) -> None:
    (settings.config_dir / "p.yaml").write_text(
        f"""\
project: p
storage_locations:
  - name: primary
    url: file://{store}
  - name: remote
    url: rclone://archive/p
    storage_options: {{config_file: {tmp_path}/rclone.conf}}
"""
    )
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(migrated_db, settings.data_dir / "heliopuddle.db")
    ctx = AppContext.from_settings(settings)
    ctx.sync_config()
    try:
        with TestClient(create_api(ctx)) as client:
            rows = {r["name"]: r for r in client.get("/projects/p/storage-locations").json()}
    finally:
        set_context(None)
        ctx.dispose()
    assert rows["primary"]["direct_access"] is True
    assert rows["remote"]["direct_access"] is False


@pytest.mark.req("STO-05")
@pytest.mark.parametrize(
    ("direct_access", "status", "direct"),
    [(True, "ok", True), (False, "ok", False), (True, "incomplete", False)],
)
def test_client_transfers_through_the_api_without_direct_access(
    monkeypatch: pytest.MonkeyPatch, direct_access: bool, status: str, direct: bool
) -> None:
    from heliopuddle.client._base import ClientBase
    from heliopuddle.server.schemas import StorageLocationDetail

    detail = StorageLocationDetail(
        name="remote",
        url="rclone://archive/p",
        accept_external_changes=True,
        active=True,
        status=status,  # pyright: ignore[reportArgumentType]
        direct_access=direct_access,
    )
    client = object.__new__(ClientBase)
    monkeypatch.setattr(client, "get_storage_location", lambda name=None: detail, raising=False)
    found = client._transfer_location("remote")  # pyright: ignore[reportPrivateUsage]
    assert (found is detail) is direct


@pytest.mark.req("STO-05")
def test_registering_rclone_again_does_not_fail() -> None:
    """Older fsspec lists the entry point already; a second import must not raise."""
    import importlib

    from fsspec.registry import known_implementations

    assert "rclone" in known_implementations
    importlib.reload(backends)
    assert "rclone" in known_implementations


class _FakeManager:
    def __init__(self, closed: bool, *errors: list[str], raises: bool = False) -> None:
        self.sessions = tuple(type("S", (), {"writeback_errors": e})() for e in errors)
        self.closed = closed
        self.raises = raises
        self.calls: list[tuple[float | None, bool]] = []

    def close(self, timeout: float | None = None, *, force: bool = False) -> bool:
        self.calls.append((timeout, force))
        if self.raises:
            raise RuntimeError("boom")
        return self.closed


@pytest.mark.req("STO-20")
@pytest.mark.parametrize(
    ("manager", "ok", "logged"),
    [
        (_FakeManager(True), True, None),
        (_FakeManager(True, [], []), True, None),
        (_FakeManager(False, []), False, "did not close"),
        (
            _FakeManager(True, ["saving rclone config block 'sp' failed"]),
            False,
            "not saved on shutdown",
        ),
        (
            _FakeManager(True, [], ["saving rclone config block 'b2' failed"]),
            False,
            "config block 'b2' failed",
        ),
        (
            _FakeManager(True, [], raises=True),
            False,
            "Closing rclone sessions failed",
        ),
    ],
)
def test_close_sessions_reports_lost_write_back(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    manager: _FakeManager,
    ok: bool,
    logged: str | None,
) -> None:
    monkeypatch.setattr(rclone, "manager", manager)
    with caplog.at_level("ERROR"):
        assert rclone_hooks.close_rclone_sessions(5.0) is ok
    assert manager.calls == [(5.0, True)]
    if logged is None:
        assert not caplog.records
    else:
        assert logged in caplog.text


@pytest.mark.req("STO-20")
def test_close_sessions_reports_write_back_errors_of_every_session(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake = _FakeManager(True, ["block 'a' failed"], [], ["block 'b' failed", "block 'c' failed"])
    monkeypatch.setattr(rclone, "manager", fake)
    with caplog.at_level("ERROR"):
        assert rclone_hooks.close_rclone_sessions(5.0) is False
    assert [r.getMessage().rsplit(": ", 1)[1] for r in caplog.records] == [
        "block 'a' failed",
        "block 'b' failed",
        "block 'c' failed",
    ]


@pytest.mark.req("STO-20")
def test_block_type_registration_never_stops_startup(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    registered: list[bool] = []

    class Good:
        @staticmethod
        def register_type_and_schema(_sync: bool = True) -> None:
            registered.append(_sync)

    class Bad:
        @staticmethod
        def register_type_and_schema(_sync: bool = True) -> None:
            raise ConnectionError("prefect is down")

    monkeypatch.setattr(rclone_hooks, "config_block_class", lambda: Good)
    assert rclone_hooks.register_rclone_block_type() is True
    assert registered == [True]
    monkeypatch.setattr(rclone_hooks, "config_block_class", lambda: Bad)
    with caplog.at_level("WARNING"):
        assert rclone_hooks.register_rclone_block_type() is False
    assert "Could not register the rclone config block type" in caplog.text
