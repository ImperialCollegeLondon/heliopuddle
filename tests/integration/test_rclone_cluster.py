"""rclone sessions across processes, and refreshed tokens saved to blocks (STO-20, STO-21).

Runs on Prefect's test harness with the real rclone binary:

- two processes sharing one Prefect never hold an rcd on the same config at
  once, while processes on different configs run together (STO-20);
- a token rclone refreshes during a session (from a fake local token endpoint)
  is saved back to the ``RCloneConfigFileBlock`` (STO-21).
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import textwrap
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import ClassVar

import fsspec
import pytest

from heliopuddle.server.services import rclone_hooks
from heliopuddle.storage import rclone
from heliopuddle.storage.rclone import binary

CACHE = Path.home() / ".cache" / "heliopuddle-test" / "bin"
HOLD_S = 2.0
BARRIER_S = 60.0

CHILD = textwrap.dedent(
    """
    import json, os, sys, time
    from heliopuddle.server.services.rclone_hooks import PrefectConfigBlockStore, prefect_lock
    from heliopuddle.storage import rclone

    binary, config, log, tag = sys.argv[1:5]
    rclone.configure(binary=binary, auto_download=False, idle=0.1)
    rclone.set_session_hooks(prefect_lock, PrefectConfigBlockStore())
    hold, barrier, parties = float(sys.argv[5]), sys.argv[6], int(sys.argv[7])
    with rclone.manager.use(rclone.ConfigSource("file", config)):
        start = time.time()
        if barrier:
            # Inside the session: wait until every child is inside its own one.
            open(f"{barrier}/{tag}", "w").close()
            deadline = time.monotonic() + hold
            while len(os.listdir(barrier)) < parties:
                if time.monotonic() > deadline:
                    sys.exit(f"{tag}: the other sessions never opened")
                time.sleep(0.05)
        else:
            time.sleep(hold)
        end = time.time()
    rclone.manager.close(30, force=True)
    with open(log, "a") as f:
        f.write(json.dumps([tag, start, end]) + "\\n")
    """
)


@pytest.fixture(scope="module")
def harness() -> Iterator[str]:
    """A temporary Prefect server; yields its API URL."""
    from prefect.settings import PREFECT_API_URL
    from prefect.testing.utilities import prefect_test_harness

    with prefect_test_harness(server_startup_timeout=180):
        url = PREFECT_API_URL.value()
        assert url
        yield url


@pytest.fixture(scope="module")
def rclone_binary() -> str:
    installed = CACHE / f"rclone-v{binary.RCLONE_VERSION}" / "rclone"
    if not installed.is_file():
        binary.download_rclone(CACHE)
    return str(installed)


def _conf(tmp_path: Path, name: str) -> Path:
    path = tmp_path / f"{name}.conf"
    path.write_text(f"[{name}]\ntype = memory\n")
    return path


def _run_children(
    harness: str, rclone_binary: str, tmp_path: Path, configs: list[Path], *, barrier: bool
) -> list[tuple[str, float, float]]:
    """Run one child per config; each holds its session ``HOLD_S`` or, with
    ``barrier``, until every child holds one (at most ``BARRIER_S``)."""
    script = tmp_path / "child.py"
    script.write_text(CHILD)
    log = tmp_path / f"log-{uuid.uuid4().hex[:6]}.jsonl"
    meeting = tmp_path / f"barrier-{uuid.uuid4().hex[:6]}"
    meeting.mkdir()
    env = {**os.environ, "PREFECT_API_URL": harness}
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                str(script),
                rclone_binary,
                str(c),
                str(log),
                f"p{i}",
                str(BARRIER_S if barrier else HOLD_S),
                str(meeting) if barrier else "",
                str(len(configs)),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        for i, c in enumerate(configs)
    ]
    for p in procs:
        out, _ = p.communicate(timeout=120)
        assert p.returncode == 0, out.decode(errors="replace")
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    return [(str(t), float(s), float(e)) for t, s, e in rows]


def _overlap(a: tuple[str, float, float], b: tuple[str, float, float]) -> bool:
    return a[1] < b[2] and b[1] < a[2]


@pytest.mark.slow
@pytest.mark.req("STO-20")
def test_one_session_per_config_across_processes(
    harness: str, rclone_binary: str, tmp_path: Path
) -> None:
    shared = _conf(tmp_path, "shared")
    first, second = _run_children(harness, rclone_binary, tmp_path, [shared, shared], barrier=False)
    assert not _overlap(first, second), (first, second)

    # Different configs: each child waits inside its session until the other is
    # inside its own, which only happens if they may run together.
    one, two = _conf(tmp_path, "one"), _conf(tmp_path, "two")
    first, second = _run_children(harness, rclone_binary, tmp_path, [one, two], barrier=True)
    assert _overlap(first, second), (first, second)


class _TokenHandler(http.server.BaseHTTPRequestHandler):
    """A fake OAuth token endpoint: every ``POST /token`` returns a new token."""

    calls: ClassVar[list[str]] = []

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.calls.append(self.path)
        body = json.dumps(
            {
                "access_token": "hp-refreshed-access",
                "refresh_token": "hp-refreshed-refresh",
                "token_type": "Bearer",
                "expires_in": 3600,
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def token_endpoint() -> Iterator[str]:
    """A local OAuth token endpoint (rclone runs on this machine); yields its base URL."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TokenHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


@pytest.fixture
def hooks(harness: str, rclone_binary: str) -> Iterator[None]:
    rclone.configure(binary=rclone_binary, auto_download=False, idle=0.1)
    rclone.set_session_hooks(rclone_hooks.prefect_lock, rclone_hooks.PrefectConfigBlockStore())
    yield
    rclone.manager.close(30, force=True)
    rclone.set_session_hooks(None, None)
    rclone.configure(binary=None, auto_download=True)


@pytest.mark.slow
@pytest.mark.req("STO-21", "STO-20")
def test_refreshed_token_is_saved_to_the_block(token_endpoint: str, hooks: None) -> None:
    expired = json.dumps(
        {
            "access_token": "hp-old-access",
            "token_type": "Bearer",
            "refresh_token": "hp-old-refresh",
            "expiry": "2000-01-01T00:00:00Z",
        }
    )
    config = textwrap.dedent(
        f"""\
        [od]
        type = onedrive
        client_id = hp-test-client
        client_secret = hp-test-secret
        auth_url = {token_endpoint}/authorize
        token_url = {token_endpoint}/token
        token = {expired}
        drive_id = hp-test-drive
        drive_type = business
        """
    )
    name = f"rclone-{uuid.uuid4().hex[:8]}"
    block_cls = rclone_hooks.config_block_class()
    block_cls(remote_name="od", config_file_contents=config).save(name, _sync=True)

    fs = fsspec.filesystem("rclone", config_block=name, skip_instance_cache=True)
    # The refresh succeeds (the local token endpoint); the Graph call after it
    # fails: there is no real drive. The new token must be saved all the same.
    with pytest.raises(OSError) as failure:  # an rclone error, not a config error
        fs.ls("od/hp")
    assert not isinstance(failure.value, rclone.RcloneUnavailable), failure.value
    rclone.manager.close(30, force=True)

    assert "/token" in _TokenHandler.calls
    saved = rclone_hooks.PrefectConfigBlockStore().load(name)
    assert "hp-refreshed-access" in saved
    assert "hp-old-access" not in saved


@pytest.mark.req("STO-20")
def test_block_type_is_registered_for_the_prefect_ui(harness: str) -> None:
    from prefect.client.orchestration import get_client

    assert rclone_hooks.register_rclone_block_type() is True
    slug = rclone_hooks.config_block_class().get_block_type_slug()
    with get_client(sync_client=True) as client:
        block_type = client.read_block_type_by_slug(slug)
    assert block_type.name == "RClone Remote Config File [ManagedFileTransfer]"
