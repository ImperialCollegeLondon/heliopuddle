"""The server's own state: a private data directory and roots that never serve it (STO-08)."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from heliopuddle.private_dir import ensure_private_dir
from heliopuddle.server.services import protected_roots
from heliopuddle.server.start import StartupError, prepare_database
from heliopuddle.settings import Settings
from heliopuddle.storage.credentials import unregister_problem_check

PROJECT = """\
project: demo
storage_locations:
  - name: primary
    url: file://{root}
"""


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def loose_umask() -> Iterator[None]:
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


@pytest.fixture(autouse=True)
def forget_check() -> Iterator[None]:
    yield
    if protected_roots._check is not None:
        unregister_problem_check(protected_roots._check)
        protected_roots._check = None


@pytest.mark.req("DEP-10")
@pytest.mark.usefixtures("loose_umask")
def test_a_directory_hp_creates_is_private(tmp_path: Path) -> None:
    target = tmp_path / "new" / "data"
    ensure_private_dir(target)
    assert _mode(target) == 0o700


@pytest.mark.req("DEP-10")
@pytest.mark.usefixtures("loose_umask")
def test_an_existing_directory_keeps_its_permissions(tmp_path: Path) -> None:
    target = tmp_path / "data"
    target.mkdir(mode=0o755)
    os.chmod(target, 0o755)
    ensure_private_dir(target)
    assert _mode(target) == 0o755


def _settings(tmp_path: Path, root: Path, data_dir: Path) -> Settings:
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "demo.yaml").write_text(PROJECT.format(root=root))
    return Settings(config_dir=config_dir, data_dir=data_dir)


@pytest.mark.req("DEP-10")
@pytest.mark.usefixtures("loose_umask")
def test_startup_creates_a_private_data_directory_and_database(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    data_dir = tmp_path / "state"
    ctx = prepare_database(_settings(tmp_path, root, data_dir))
    try:
        assert _mode(data_dir) == 0o700
        assert (data_dir / "heliopuddle.db").exists()
    finally:
        ctx.dispose()


@pytest.mark.req("STO-08")
@pytest.mark.parametrize("where", ["data directory", "config directory"])
def test_a_root_containing_server_state_stops_startup(tmp_path: Path, where: str) -> None:
    # The root is tmp_path, which holds both the data and the config directory.
    settings = _settings(tmp_path, tmp_path, tmp_path / ".heliopuddle")
    with pytest.raises(StartupError, match=where):
        prepare_database(settings)


@pytest.mark.req("STO-08")
def test_a_root_inside_the_data_directory_is_allowed(tmp_path: Path) -> None:
    data_dir = tmp_path / "state"
    root = data_dir / "primary-storage"  # the default project's layout
    root.mkdir(parents=True)
    ctx = prepare_database(_settings(tmp_path, root, data_dir))
    ctx.dispose()


@pytest.mark.req("STO-08")
def test_the_check_ignores_remote_and_sibling_roots(tmp_path: Path) -> None:
    protected = {"data directory": tmp_path / "state"}
    check = protected_roots.protected_root_problems
    assert check("s3://bucket/state", {}, protected=protected) == []
    assert check(f"file://{tmp_path / 'stat'}", {}, protected=protected) == []
    assert check(f"file://{tmp_path / 'state-other'}", {}, protected=protected) == []
    assert check(f"file://{tmp_path}", {}, protected=protected) != []
    assert check(str(tmp_path / "state"), {}, protected=protected) != []
