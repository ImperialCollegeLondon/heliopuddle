"""Changed file patterns prune the catalogue, never the store (SVC-32)."""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, update

from heliopuddle.config.models import RuleConfig
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import (
    FileStorageLocation,
    IndexProgress,
    RuleState,
    Series,
    utcnow,
)
from heliopuddle.server.models import index as index_db
from heliopuddle.server.schemas import FileState
from heliopuddle.server.services.index import index_full
from tests.unit._index_batches_helpers import limits
from tests.unit._index_batches_helpers import put as put_plain
from tests.unit._index_batches_helpers import runner as runner
from tests.unit._index_helpers import by_path, put, register, stores
from tests.unit._index_paths_helpers import copy_paths, file_paths, hashes, set_paths

_FIXTURES = (stores, runner)  # referenced so ruff sees the imports used

pytestmark = [pytest.mark.req("SVC-32"), pytest.mark.usefixtures("inline_prefect")]

FILES = {"a.cdf": b"a", "b.tmp": b"b", "sub/c.cdf": b"c", "sub/d.tmp": b"d"}


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _adopt_all(ctx: AppContext, root: Path) -> None:
    for path, data in FILES.items():
        put(root, path, data)
    index_full.fn("demo", "primary")
    assert copy_paths(ctx) == set(FILES)


def test_narrowing_removes_rows_and_leaves_the_store_untouched(
    ctx: AppContext, stores: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    root = stores["primary"]
    _adopt_all(ctx, root)
    before = _snapshot(root)
    set_paths(ctx, exclude=["**/*.tmp"])
    assert hashes(ctx)[1] == "" != hashes(ctx)[0]

    with caplog.at_level(logging.WARNING):
        summary = index_full.fn("demo", "primary")

    assert copy_paths(ctx) == {"a.cdf", "sub/c.cdf"}
    assert file_paths(ctx) == {"a.cdf", "sub/c.cdf"}
    assert (summary.pruned, summary.excluded, summary.skipped) == (2, 2, 0)
    assert summary.removed == summary.missing == 0
    assert _snapshot(root) == before  # same bytes, same mtime
    assert hashes(ctx)[1] == hashes(ctx)[0]
    warning = next(r.getMessage() for r in caplog.records if "no longer select" in r.getMessage())
    assert "2 copies" in warning and "2 files were removed from the catalogue entirely" in warning
    assert next(r.levelno for r in caplog.records if "no longer select" in r.getMessage()) == (
        logging.WARNING
    )


def test_a_file_with_a_copy_elsewhere_keeps_its_file_row(
    ctx: AppContext, stores: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    root = stores["primary"]
    _adopt_all(ctx, root)
    register(ctx, "secondary", "b.tmp", b"b")
    set_paths(ctx, exclude=["**/*.tmp"])

    with caplog.at_level(logging.WARNING):
        index_full.fn("demo", "primary")

    assert copy_paths(ctx, "primary") == {"a.cdf", "sub/c.cdf"}
    assert copy_paths(ctx, "secondary") == {"b.tmp"}
    assert "b.tmp" in file_paths(ctx) and "sub/d.tmp" not in file_paths(ctx)
    assert "1 files were removed from the catalogue entirely" in caplog.text


def test_latest_flips_to_the_previous_version_and_an_empty_series_loses_it(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    root = stores["primary"]
    put(root, "sci/a_v1.cdf", b"1")
    put(root, "sci/a_v2.cdf", b"2")
    put(root, "solo/s_v1.cdf", b"s")
    index_full.fn("demo", "primary")
    assert by_path(ctx, "sci/a_v2.cdf").is_latest
    set_paths(ctx, exclude=["sci/a_v2.cdf", "solo/**"])

    index_full.fn("demo", "primary")

    assert file_paths(ctx) == {"sci/a_v1.cdf"}
    assert by_path(ctx, "sci/a_v1.cdf").is_latest
    with ctx.sessionmaker() as session:
        latest = session.scalars(select(Series.latest_file_id)).all()
        assert sorted(x for x in latest if x is not None) == [by_path(ctx, "sci/a_v1.cdf").id]
        assert any(x is None for x in latest)


def test_soft_deleted_history_rows_go_with_their_last_copy(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    root = stores["primary"]
    put(root, "gone.tmp", b"g")
    put(root, "kept.cdf", b"k")
    index_full.fn("demo", "primary")
    (root / "gone.tmp").unlink()
    index_full.fn("demo", "primary")  # the copy becomes deleted, the file is soft-deleted
    assert by_path(ctx, "gone.tmp", True).deleted_at is not None
    set_paths(ctx, exclude=["**/*.tmp"])

    index_full.fn("demo", "primary")

    assert file_paths(ctx) == {"kept.cdf"}


def test_owned_and_in_transition_copies_survive_until_free(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    root = stores["primary"]
    _adopt_all(ctx, root)
    with ctx.write_session() as session:
        session.execute(
            update(FileStorageLocation)
            .where(FileStorageLocation.file_id == by_path(ctx, "b.tmp").id)
            .values(op_token="11111111-1111-1111-1111-111111111111", op_deadline=utcnow() + OLD2)
        )
        session.execute(
            update(FileStorageLocation)
            .where(FileStorageLocation.file_id == by_path(ctx, "sub/d.tmp").id)
            .values(state=FileState.DELETING)
        )
    set_paths(ctx, exclude=["**/*.tmp"])

    first = index_full.fn("demo", "primary")

    assert copy_paths(ctx) == {"a.cdf", "sub/c.cdf", "b.tmp", "sub/d.tmp"}
    assert first.pruned == 0 and first.skipped >= 2
    assert hashes(ctx)[1] == ""  # nothing is recorded as applied

    with ctx.write_session() as session:
        session.execute(
            update(FileStorageLocation).values(
                op_token=None, op_deadline=None, state=FileState.AVAILABLE
            )
        )
    second = index_full.fn("demo", "primary")

    assert copy_paths(ctx) == {"a.cdf", "sub/c.cdf"}
    assert second.pruned == 2
    assert hashes(ctx)[1] == hashes(ctx)[0]


OLD2 = timedelta(hours=1)


def test_a_copy_named_as_a_moves_destination_is_skipped(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    _adopt_all(ctx, stores["primary"])
    dest = by_path(ctx, "b.tmp")
    with ctx.write_session() as session:
        copy_id = session.scalar(
            select(FileStorageLocation.id).where(FileStorageLocation.file_id == dest.id)
        )
        other = session.scalar(
            select(FileStorageLocation).where(
                FileStorageLocation.file_id == by_path(ctx, "a.cdf").id
            )
        )
        assert other is not None
        other.move_destination_id = copy_id
    set_paths(ctx, exclude=["**/*.tmp"])

    summary = index_full.fn("demo", "primary")

    assert "b.tmp" in copy_paths(ctx) and "sub/d.tmp" not in copy_paths(ctx)
    assert summary.pruned == 1 and summary.skipped == 1
    assert hashes(ctx)[1] == ""


def test_widening_re_adopts_the_files_in_the_same_run(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    root = stores["primary"]
    _adopt_all(ctx, root)
    set_paths(ctx, exclude=["**/*.tmp"])
    index_full.fn("demo", "primary")
    assert copy_paths(ctx) == {"a.cdf", "sub/c.cdf"}
    old_id = by_path(ctx, "a.cdf").id

    set_paths(ctx)  # no patterns again
    summary = index_full.fn("demo", "primary")

    assert copy_paths(ctx) == set(FILES)
    assert summary.added == 2 and summary.pruned == 0
    assert by_path(ctx, "a.cdf").id == old_id  # kept files are not re-created
    assert hashes(ctx) == ("", "")


def test_narrowing_and_widening_in_one_run(ctx: AppContext, stores: dict[str, Path]) -> None:
    root = stores["primary"]
    put(root, "old/x.cdf", b"x")
    put(root, "new/y.cdf", b"y")
    set_paths(ctx, include=["old"])
    index_full.fn("demo", "primary")
    assert copy_paths(ctx) == {"old/x.cdf"}

    set_paths(ctx, include=["new"])
    summary = index_full.fn("demo", "primary")

    assert copy_paths(ctx) == {"new/y.cdf"}
    assert summary.pruned == 1 and summary.added == 1


def test_config_sync_drops_progress_and_rule_watermarks_only_on_a_change(
    ctx: AppContext, stores: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    _adopt_all(ctx, stores["primary"])
    project = ctx.projects["demo"]
    project.rules.append(
        RuleConfig.model_validate(
            {
                "name": "into-primary",
                "action": "copy",
                "source": "secondary",
                "destination": "primary",
                "match": {"paths": ["**"]},
            }
        )
    )
    with ctx.write_session() as session:
        session.add(
            RuleState(project_id=1, rule_name="into-primary", watermark_at=utcnow(), watermark_id=5)
        )
    observed = _observations(ctx)

    ctx.sync_config()  # nothing changed
    assert _progress(ctx) is not None and _watermark(ctx) is not None

    with caplog.at_level(logging.INFO):
        set_paths(ctx, exclude=["**/*.tmp"])

    assert _progress(ctx) is None
    assert _watermark(ctx) is None
    assert _observations(ctx) == observed  # copy observations are kept
    assert "file patterns" in caplog.text


def _progress(ctx: AppContext) -> IndexProgress | None:
    with ctx.sessionmaker() as session:
        return session.get(IndexProgress, 1)


def _watermark(ctx: AppContext) -> Any:
    with ctx.sessionmaker() as session:
        return session.scalar(select(RuleState.watermark_at))


def _observations(ctx: AppContext) -> list[tuple[Any, ...]]:
    with ctx.sessionmaker() as session:
        return [
            tuple(r)
            for r in session.execute(
                select(
                    FileStorageLocation.id,
                    FileStorageLocation.state,
                    FileStorageLocation.mtime,
                    FileStorageLocation.last_seen_at,
                    FileStorageLocation.generation,
                ).order_by(FileStorageLocation.id)
            )
        ]


def test_a_changed_pattern_submits_the_adoption_run(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    from heliopuddle.server.services.deploy import storage_locations_to_adopt

    _adopt_all(ctx, stores["primary"])
    adopt = lambda: [t.storage_location for t in storage_locations_to_adopt(ctx)]  # noqa: E731
    assert adopt() == ["secondary"]  # primary was indexed fully

    ctx.sync_config()
    assert adopt() == ["secondary"]  # unchanged patterns: nothing new

    set_paths(ctx, exclude=["**/*.tmp"])
    assert adopt() == ["primary", "secondary"]  # its progress is gone: adoption runs a full index


def test_an_unchanged_pattern_does_no_prune_scan(
    ctx: AppContext, stores: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = stores["primary"]
    _adopt_all(ctx, root)
    scans: list[int] = []
    real = index_db.prune_candidates
    monkeypatch.setattr(
        index_db, "prune_candidates", lambda *a, **k: scans.append(1) or real(*a, **k)
    )

    index_full.fn("demo", "primary")  # no patterns at all
    assert scans == []

    set_paths(ctx, exclude=["**/*.tmp"])
    index_full.fn("demo", "primary")  # applies the change
    assert scans
    scans.clear()

    index_full.fn("demo", "primary")  # the nightly one
    index_full.fn("demo", "primary")
    assert scans == []


def test_a_budget_limited_prune_resumes_from_its_checkpoint(
    ctx: AppContext, stores: dict[str, Path], runner: SimpleNamespace
) -> None:
    root = stores["primary"]
    limits(ctx, max_files=3, retrigger=False, batch_size=1)
    for i in range(6):
        put_plain(root, f"{i}.tmp")
    put_plain(root, "keep.cdf")
    while index_full.fn("demo", "primary").remaining:
        pass
    assert len(copy_paths(ctx)) == 7
    set_paths(ctx, exclude=["**/*.tmp"])

    first = index_full.fn("demo", "primary")

    assert first.remaining and first.pruned == 3
    with ctx.sessionmaker() as session:
        path = session.get_one(IndexProgress, 1).full_cursor_path
    assert path is not None and path.startswith("//prune/")
    assert hashes(ctx)[1] == ""  # not applied yet, and no listing before the prune ends

    pruned = first.pruned
    for _ in range(5):
        step = index_full.fn("demo", "primary")
        pruned += step.pruned
        if not step.remaining:
            break

    assert pruned == 6
    assert copy_paths(ctx) == {"keep.cdf"}
    assert hashes(ctx)[1] == hashes(ctx)[0]


def test_a_skip_in_an_earlier_run_of_the_phase_blocks_the_applied_hash(
    ctx: AppContext, stores: dict[str, Path], runner: SimpleNamespace
) -> None:
    root = stores["primary"]
    for i in range(4):
        put_plain(root, f"{i}.tmp")
    limits(ctx, max_files=2, retrigger=False, batch_size=1)
    while index_full.fn("demo", "primary").remaining:
        pass
    with ctx.write_session() as session:
        session.execute(
            update(FileStorageLocation)
            .where(FileStorageLocation.file_id == by_path(ctx, "0.tmp").id)
            .values(state=FileState.DELETING, op_token=None)
        )
    set_paths(ctx, exclude=["**/*.tmp"])

    while index_full.fn("demo", "primary").remaining:
        pass

    assert copy_paths(ctx) == {"0.tmp"}
    assert hashes(ctx)[1] == ""


def test_the_late_rewalk_ignores_unselected_files_and_never_retriggers(
    ctx: AppContext, stores: dict[str, Path], runner: SimpleNamespace
) -> None:
    root = stores["primary"]
    limits(ctx, batch_size=2)
    for i in range(5):
        put_plain(root, f"{i}.tmp")
        put_plain(root, f"{i}.cdf")
    set_paths(ctx, exclude=["**/*.tmp"])

    summary = index_full.fn("demo", "primary")

    assert not summary.remaining and runner.successors == []
    assert summary.excluded == 5 and summary.added == 5


def _hashes_of(ctx: AppContext, name: str) -> tuple[str, str]:
    from heliopuddle.server.database.orm import StorageLocation as StorageRow

    with ctx.sessionmaker() as session:
        row = session.scalars(select(StorageRow).where(StorageRow.name == name)).one()
        return row.file_patterns_hash, row.patterns_applied_hash


def test_a_new_storage_location_starts_with_its_patterns_applied(ctx: AppContext) -> None:
    from heliopuddle.config.models import StorageLocationConfig

    new = StorageLocationConfig.model_validate(
        {"name": "fresh", "url": "memory://fresh-root", "paths": {"include": ["**/*.cdf"]}}
    )
    ctx.projects["demo"].storage_locations.append(new)
    ctx.sync_config()
    configured, applied = _hashes_of(ctx, "fresh")
    assert configured == applied == new.paths.patterns_hash != ""  # nothing to prune


def test_patterns_changed_and_changed_back_before_the_prune_converge(
    ctx: AppContext, stores: dict[str, Path]
) -> None:
    root = stores["primary"]
    _adopt_all(ctx, root)
    set_paths(ctx, exclude=["**/*.tmp"])
    index_full.fn("demo", "primary")  # A applied: the .tmp records are gone
    assert copy_paths(ctx) == {"a.cdf", "sub/c.cdf"}
    a_hash = _hashes_of(ctx, "primary")[0]

    set_paths(ctx, exclude=["**/*.cdf"])  # B, never applied
    set_paths(ctx, exclude=["**/*.tmp"])  # back to A before any index ran
    assert _hashes_of(ctx, "primary") == (a_hash, a_hash)  # nothing left to prune
    assert _progress(ctx) is None  # but its progress was dropped: adoption runs a full index
    index_full.fn("demo", "primary")
    assert copy_paths(ctx) == {"a.cdf", "sub/c.cdf"}
    assert {p: data for p, (data, _) in _snapshot(root).items()} == FILES  # store untouched
