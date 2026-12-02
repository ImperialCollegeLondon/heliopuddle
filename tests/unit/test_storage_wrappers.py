"""Storage roots that wrap another filesystem are refused (STO-24, STO-25).

A chained (``a::b``) or wrapping fsspec URL (caches, ``dir``, ``reference``,
archives) reaches whatever filesystem it wraps, so it could serve local files
or this machine without any check seeing a local or SSH root.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from heliopuddle.server.services import protected_roots
from heliopuddle.server.start import StartupError, prepare_database
from heliopuddle.settings import Settings
from heliopuddle.storage.credentials import unregister_problem_check

pytestmark = [pytest.mark.req("STO-24"), pytest.mark.req("STO-25")]


@pytest.fixture(autouse=True)
def forget_check() -> Iterator[None]:
    yield
    if protected_roots._check is not None:
        unregister_problem_check(protected_roots._check)
        protected_roots._check = None


@pytest.mark.parametrize(
    ("url", "options"),
    [
        ("simplecache::file:///etc", {}),
        ("blockcache::file:///etc", {}),
        ("filecache::sftp://localhost/etc", {}),
        ("simplecache:///etc", {"target_protocol": "file"}),
        ("dir://", {"path": "/etc", "target_protocol": "file"}),
        ("zip://x.csv", {"fo": "/srv/a.zip"}),
        ("memory://x", {"target_protocol": "file"}),
        ("s3://bucket/x", {"fs": "anything"}),
    ],
)
def test_wrapping_roots_are_refused(url: str, options: dict[str, Any]) -> None:
    problems = protected_roots.wrapper_problems(url, options)
    assert problems and "wrap" in problems[0]


@pytest.mark.parametrize(
    "url", ["file:///data", "/data", "s3://bucket/x", "rclone://remote/x", "sftp://h/x"]
)
def test_plain_roots_are_not(url: str) -> None:
    assert protected_roots.wrapper_problems(url, {}) == []


def test_a_cached_local_root_stops_startup(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    data_dir = tmp_path / "state"
    (config_dir / "demo.yaml").write_text(
        f"project: demo\nstorage_locations:\n  - name: primary\n"
        f"    url: simplecache::file://{data_dir}\n"
    )
    with pytest.raises(StartupError, match="wrap"):
        prepare_database(Settings(config_dir=config_dir, data_dir=data_dir))
