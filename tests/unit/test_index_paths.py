"""The index considers only selected files (SVC-31) and keeps identity under patterns (STO-26)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from heliopuddle.server.context import AppContext
from heliopuddle.server.models import index as index_db
from heliopuddle.server.schemas import FileState
from heliopuddle.server.services.index import index_full, index_incremental
from heliopuddle.storage import StorageLocation, backends
from heliopuddle.storage.path_settings import PathSettings
from tests.unit._index_helpers import OLD, _md5, by_path, copy_state, put, register, stores
from tests.unit._index_paths_helpers import file_paths, set_paths

_FIXTURES = (stores,)  # referenced so ruff sees the imports used

pytestmark = [pytest.mark.req("SVC-31"), pytest.mark.usefixtures("inline_prefect")]

SELECTED = {"science/a.cdf", "science/sub/b.cdf", "science/sub/deep/c.cdf"}


def _tree(root: Path) -> None:
    for path in SELECTED:
        put(root, path, path.encode())
    put(root, "science/skip.tmp", b"tmp")
    put(root, "science/.hidden", b"hidden")
    put(root, "science/sub/.also-hidden.cdf", b"hidden too")
    put(root, ".git/config", b"git")
    put(root, ".git/objects/ab/cdef", b"git object")
    put(root, "other/d.cdf", b"other folder")
    put(root, "calibration/e.cdf", b"calibration")


PATTERNS: dict[str, Any] = {"include": ["science"], "exclude": ["**/.*", "**/*.tmp"]}


def test_full_index_adds_only_selected_files_and_counts_the_rest(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    _tree(stores["primary"])
    set_paths(ctx, **PATTERNS)

    summary = index_full.fn("demo", "primary")

    assert file_paths(ctx) == SELECTED
    assert summary.added == 3
    # skip.tmp, .hidden and .also-hidden.cdf are listed and dropped; .git, other and
    # calibration are never entered.
    assert summary.excluded == 3
    assert not summary.remaining


def test_excluded_directories_are_never_listed(
    ctx: AppContext, stores: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _tree(stores["primary"])
    set_paths(ctx, **PATTERNS)
    listed: list[str] = []
    real = backends.list_dir

    def spy(fs: Any, path: str) -> list[dict[str, Any]]:
        listed.append(path)
        return real(fs, path)

    monkeypatch.setattr(backends, "list_dir", spy)

    index_full.fn("demo", "primary")

    names = {Path(p).name for p in listed}
    assert ".git" not in names
    assert "objects" not in names  # below .git
    assert "other" not in names and "calibration" not in names  # no include reaches them
    assert {"science", "sub", "deep"} <= names


def test_incremental_index_adds_only_selected_files(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    _tree(stores["primary"])
    set_paths(ctx, **PATTERNS)

    summary = index_incremental.fn("demo", "primary")

    assert file_paths(ctx) == SELECTED
    assert summary.excluded == 3
    assert not summary.remaining


def test_incremental_ignores_unselected_changed_db_candidates(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    root = stores["primary"]
    register(ctx, "primary", "science/skip.tmp", b"registered")
    put(root, "science/skip.tmp", b"different content, would be a change")
    put(root, "science/a.cdf", b"a")
    set_paths(ctx, exclude=["**/*.tmp"])

    summary = index_incremental.fn("demo", "primary")

    assert summary.changed == 0 and summary.unknown == 0
    assert by_path(ctx, "science/skip.tmp").hash == _md5(b"registered")
    assert copy_state(by_path(ctx, "science/skip.tmp"), "primary") == FileState.PENDING
    assert "science/a.cdf" in file_paths(ctx)
    assert not summary.remaining


def test_orphan_staging_file_next_to_an_included_file_is_swept(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    root = stores["primary"]
    put(root, "science/a.cdf", b"a")
    orphan = put(root, f"science/a.cdf.{uuid.uuid4()}.hp-tmp", b"partial")
    excluded_orphan = put(root, f"science/x.tmp.{uuid.uuid4()}.hp-tmp", b"partial")
    set_paths(ctx, include=["science"], exclude=["**/*.tmp"])

    summary = index_full.fn("demo", "primary")

    assert summary.swept == 1
    assert not orphan.exists()
    assert excluded_orphan.exists()  # it stands for an excluded file: left alone
    assert summary.excluded == 1


def test_unselected_db_copy_is_not_marked_removed_by_a_full_index(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    register(ctx, "primary", "science/skip.tmp", b"registered, never in the store")
    index_full.fn("demo", "primary")
    assert copy_state(by_path(ctx, "science/skip.tmp", True), "primary") == FileState.DELETED

    # A copy the patterns exclude is absent from the listing because it is excluded.
    register(ctx, "primary", "science/other.tmp", b"registered")
    set_paths(ctx, exclude=["**/*.tmp"])
    summary = index_full.fn("demo", "primary")

    assert summary.removed == 0 and summary.missing == 0
    assert not summary.remaining


def test_a_run_started_under_old_patterns_does_not_advance_progress(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    from heliopuddle.server.services import index_diff

    put(stores["primary"], "science/a.cdf", b"a")
    loc = index_diff.resolve_location(ctx, "demo", "primary")  # under the old (no) patterns
    old_identity = loc.config.identity
    set_paths(ctx, exclude=["**/*.tmp"])

    with ctx.write_session() as session, pytest.raises(RuntimeError, match="changed while"):
        index_db.record_index_progress(
            session,
            loc.storage_location_id,
            "full",
            models_now(),
            expected_identity=old_identity,
        )
    new = index_diff.resolve_location(ctx, "demo", "primary")
    with ctx.write_session() as session:  # the new identity is accepted
        index_db.record_index_progress(
            session,
            new.storage_location_id,
            "full",
            models_now(),
            expected_identity=new.config.identity,
        )


def test_identity_without_patterns_is_what_it_was(ctx: AppContext) -> None:
    cfg = ctx.storage_location_config("demo", "primary")
    assert cfg is not None
    assert cfg.identity == cfg.display_url.rstrip("/")
    cfg.paths = PathSettings(project_subfolder="x", exclude=["*.tmp"])
    assert cfg.identity.startswith(
        f"{cfg.display_url.rstrip('/')} [project_subfolder=x] [patterns="
    )


def models_now() -> Any:
    from heliopuddle.server.database.orm import utcnow

    return utcnow() - timedelta(minutes=1)


def test_list_files_skips_folders_with_a_project_subfolder(tmp_path: Path) -> None:
    root = tmp_path / "root"
    for path in ("keep/a.cdf", "keep/.git/HEAD", "x.cdf", "other/y.cdf"):
        put(root, path, b"1", OLD)
    store = StorageLocation(
        f"file://{root}",
        paths=PathSettings(project_subfolder="up", include=["up/keep"], exclude=["**/.git"]),
    )
    listed: list[str] = []
    real = backends.list_dir
    try:
        backends.list_dir = lambda fs, path: (listed.append(path), real(fs, path))[1]  # type: ignore[assignment]
        paths = [e.path for e in store.list_files("")]
    finally:
        backends.list_dir = real

    # Files directly in a listed folder are still yielded (the index filters them);
    # folders no include reaches, and excluded ones, are not entered.
    assert paths == ["up/x.cdf", "up/keep/a.cdf"]
    assert not any(p.endswith((".git", "other")) for p in listed)
    assert store.selects("up/keep/a.cdf") and not store.selects("up/x.cdf")
