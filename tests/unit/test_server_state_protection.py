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
        assert _mode(data_dir / "heliopuddle.db") == 0o600
        wal = data_dir / "heliopuddle.db-wal"
        assert not wal.exists() or _mode(wal) == 0o600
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


@pytest.mark.req("DEP-10")
@pytest.mark.usefixtures("loose_umask")
def test_an_existing_database_file_keeps_its_mode(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    data_dir = tmp_path / "state"
    data_dir.mkdir()
    (data_dir / "heliopuddle.db").touch(mode=0o644)
    os.chmod(data_dir / "heliopuddle.db", 0o644)
    prepare_database(_settings(tmp_path, root, data_dir)).dispose()
    assert _mode(data_dir / "heliopuddle.db") == 0o644


@pytest.mark.req("STO-08")
def test_roots_inside_server_state_are_refused_except_the_default_storage(tmp_path: Path) -> None:
    data_dir, config_dir = tmp_path / "state", tmp_path / "config"
    protected = {"data directory": data_dir, "config directory": config_dir}
    exempt = [data_dir / "primary-storage"]

    def problems(root: Path) -> list[str]:
        return protected_roots.protected_root_problems(
            f"file://{root}", {}, protected=protected, exempt=exempt
        )

    assert problems(data_dir / "prefect") != []  # the Prefect database and its block secrets
    assert problems(config_dir / "sub") != []
    assert problems(data_dir / "primary-storage") == []
    assert problems(data_dir / "primary-storage" / "x") == []


@pytest.mark.req("STO-08")
def test_a_root_containing_a_sqlite_database_elsewhere_stops_startup(tmp_path: Path) -> None:
    root = tmp_path / "share"
    root.mkdir()
    settings = _settings(tmp_path, root, tmp_path / "state")
    settings = Settings(
        config_dir=settings.config_dir,
        data_dir=settings.data_dir,
        database_url=f"sqlite:///{root / 'hp.db'}",
    )
    with pytest.raises(StartupError, match="database"):
        prepare_database(settings)


@pytest.mark.req("STO-24")
def test_rclone_local_paths_follow_the_servers_local_root_rules(tmp_path: Path) -> None:
    from heliopuddle.storage.rclone.config import (
        parse_sections,
        refused_remotes,
        set_local_path_check,
    )

    allowed = tmp_path / "allowed"
    settings = Settings(
        config_dir=tmp_path / "config",
        data_dir=tmp_path / "state",
        allowed_local_roots=str(tmp_path),
    )
    protected_roots.install_protected_roots(settings)
    set_local_path_check(protected_roots.local_path_problem)
    conf = (
        f"[state]\ntype = alias\nremote = {tmp_path / 'state'}\n\n"
        f"[outside]\ntype = alias\nremote = /etc\n\n"
        f"[ok]\ntype = alias\nremote = {allowed}\n"
    )
    refused = refused_remotes(parse_sections(conf))
    assert set(refused) == {"state", "outside"}
    assert "data directory" in refused["state"]
    assert "HELIOPUDDLE_ALLOWED_LOCAL_ROOTS" in refused["outside"]
