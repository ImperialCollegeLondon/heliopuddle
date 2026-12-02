"""Local storage roots are served only when allowed (STO-24)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from heliopuddle.server.services import protected_roots
from heliopuddle.server.start import StartupError, prepare_database
from heliopuddle.settings import Settings
from heliopuddle.storage.credentials import unregister_problem_check

pytestmark = pytest.mark.req("STO-24")

PROJECT = """\
project: demo
storage_locations:
  - name: primary
    url: {url}
"""


@pytest.fixture(autouse=True)
def forget_check() -> Iterator[None]:
    yield
    if protected_roots._check is not None:
        unregister_problem_check(protected_roots._check)
        protected_roots._check = None


def _settings(tmp_path: Path, url: str, allowed: str = "") -> Settings:
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "demo.yaml").write_text(PROJECT.format(url=url))
    return Settings(config_dir=config_dir, data_dir=tmp_path / "state", allowed_local_roots=allowed)


def _starts(settings: Settings) -> None:
    prepare_database(settings).dispose()


def test_a_local_root_stops_startup_unless_it_is_allowed(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    with pytest.raises(StartupError, match="HELIOPUDDLE_ALLOWED_LOCAL_ROOTS") as error:
        _starts(_settings(tmp_path, f"file://{store}"))
    assert str(store) in str(error.value)
    with pytest.raises(StartupError, match="HELIOPUDDLE_ALLOWED_LOCAL_ROOTS"):
        _starts(_settings(tmp_path, str(store)))  # a bare path is local too


def test_an_allowed_directory_and_anything_below_it_is_served(tmp_path: Path) -> None:
    (tmp_path / "store" / "sub").mkdir(parents=True)
    _starts(_settings(tmp_path, f"file://{tmp_path / 'store'}", f"{tmp_path / 'store'}"))
    _starts(_settings(tmp_path, f"file://{tmp_path / 'store' / 'sub'}", f"{tmp_path / 'store'}"))
    # Several directories, comma-separated, with spaces around them.
    _starts(_settings(tmp_path, f"file://{tmp_path / 'store'}", f" /elsewhere , {tmp_path}/ "))


def test_a_sibling_with_the_same_prefix_is_not_allowed(tmp_path: Path) -> None:
    (tmp_path / "store2").mkdir()
    with pytest.raises(StartupError, match="HELIOPUDDLE_ALLOWED_LOCAL_ROOTS"):
        _starts(_settings(tmp_path, f"file://{tmp_path / 'store2'}", f"{tmp_path / 'store'}"))


def test_a_symlink_is_judged_by_where_it_points(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    (allowed / "escape").symlink_to(outside)
    with pytest.raises(StartupError, match="HELIOPUDDLE_ALLOWED_LOCAL_ROOTS"):
        _starts(_settings(tmp_path, f"file://{allowed / 'escape'}", str(allowed)))
    (outside / "inside").symlink_to(allowed)
    _starts(_settings(tmp_path, f"file://{outside / 'inside'}", str(allowed)))


def test_the_default_project_needs_no_allow_list(tmp_path: Path) -> None:
    settings = Settings(
        config_dir=tmp_path / "none", data_dir=tmp_path / "state", allowed_local_roots=""
    )
    _starts(settings)  # its storage is <data_dir>/primary-storage and archive-storage


def test_allowing_a_parent_never_serves_the_data_directory(tmp_path: Path) -> None:
    with pytest.raises(StartupError, match="data directory"):
        _starts(_settings(tmp_path, f"file://{tmp_path}", str(tmp_path)))


def test_remote_roots_are_not_affected(tmp_path: Path) -> None:
    check = protected_roots.unlisted_root_problems
    assert check("memory://store", {}, allowed=()) == []
    assert check("s3://bucket/data", {}, allowed=()) == []
    assert check(f"file://{tmp_path}", {}, allowed=()) != []


def test_the_setting_takes_absolute_paths_only(tmp_path: Path) -> None:
    s = Settings(data_dir=tmp_path, allowed_local_roots=" /a , /b/c/ ,, ")
    assert s.local_roots_allowed == (Path("/a"), Path("/b/c"))
    assert Settings(data_dir=tmp_path, allowed_local_roots="").local_roots_allowed == ()
    with pytest.raises(ValidationError, match="absolute"):
        Settings(data_dir=tmp_path, allowed_local_roots="/a,relative/dir")


def test_the_setting_is_read_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HELIOPUDDLE_ALLOWED_LOCAL_ROOTS", "/srv/data,/mnt/archive")
    assert Settings(data_dir=tmp_path).local_roots_allowed == (
        Path("/srv/data"),
        Path("/mnt/archive"),
    )
