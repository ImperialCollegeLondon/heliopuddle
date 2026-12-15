"""Rules select only what the destination's paths select (SVC-33)."""

from __future__ import annotations

from hashlib import sha256
from types import SimpleNamespace
from typing import Any

import pytest

from heliopuddle.config.models import RuleConfig, RuleSpec
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import File, FileStorageLocation
from heliopuddle.server.schemas import FileState
from heliopuddle.server.services import rule_notify, transfer
from heliopuddle.server.services.rule_checkpoint import rule_spec_hash
from heliopuddle.server.services.rule_types import _Rule
from heliopuddle.storage.path_settings import PathSettings
from tests.unit._rule_engine_helpers import engine, seed
from tests.unit._transfer_helpers import PATH, limits, upload

_FIXTURES = (engine, limits)  # referenced so ruff sees the imports used


def _destination(ctx: AppContext, **paths: Any) -> PathSettings:
    settings = PathSettings(**paths)
    ctx.projects["demo"].storage_location("secondary").paths = settings
    return settings


def _rule(ctx: AppContext, action: str = "copy", **options: Any) -> None:
    ctx.projects["demo"].rules = [
        RuleConfig.model_validate(
            {
                "name": "archive",
                "action": action,
                "source": "primary",
                "destination": "secondary",
                "match": {"paths": ["**"]},
                "options": {"retrigger": False, **options},
            }
        )
    ]


@pytest.mark.req("SVC-33")
@pytest.mark.parametrize("action", ["copy", "move"])
def test_a_rule_selects_only_files_the_destination_includes(
    ctx: AppContext, engine: SimpleNamespace, action: str
) -> None:
    _destination(ctx, include=["**/*.cdf"])
    _rule(ctx, action)
    wanted = {seed(ctx, "a/one.cdf"), seed(ctx, "two.cdf")}
    seed(ctx, "a/skip.csv")
    seed(ctx, "skip.txt")
    engine.module.run_rule.fn("demo", "archive")
    assert set(engine.calls) == wanted
    engine.module.run_rule.fn("demo", "archive")  # the unselected are never retried
    assert sorted(engine.calls) == sorted(wanted)


@pytest.mark.req("SVC-33")
def test_a_limit_counts_only_selected_files(ctx: AppContext, engine: SimpleNamespace) -> None:
    _destination(ctx, include=["z/**"])
    _rule(ctx, batch={"max_files": 2})
    for i in range(6):
        seed(ctx, f"a/{i}.dat")  # sort first, never selected
    wanted = {seed(ctx, f"z/{i}.dat") for i in range(4)}
    engine.module.run_rule.fn("demo", "archive")
    assert len(engine.calls) == 2 and set(engine.calls) <= wanted


@pytest.mark.req("SVC-33")
def test_exclude_overrides_include_and_subfolder_combines_with_patterns(
    ctx: AppContext, engine: SimpleNamespace
) -> None:
    _destination(ctx, project_subfolder="mirror", include=["**/*.cdf"], exclude=["mirror/tmp"])
    _rule(ctx)
    wanted = seed(ctx, "mirror/a/x.cdf")
    seed(ctx, "mirror/tmp/y.cdf")  # excluded
    seed(ctx, "mirror/z.csv")  # not included
    seed(ctx, "other/w.cdf")  # outside the subfolder
    engine.module.run_rule.fn("demo", "archive")
    assert engine.calls == [wanted]


@pytest.mark.req("SVC-33")
def test_a_move_into_an_excluding_destination_leaves_the_source(ctx: AppContext) -> None:
    _destination(ctx, include=["**/*.cdf"])
    file_id = upload(ctx, path="p/data.dat")
    result = transfer.transfer_file.fn(file_id, "primary", "secondary", action="move")
    assert result.outcome == "skipped" and "does not select" in (result.detail or "")
    with ctx.sessionmaker() as session:
        states = {
            c.storage_location.name: c.state
            for c in session.query(FileStorageLocation).filter_by(file_id=file_id)
        }
        assert session.get(File, file_id).deleted_at is None  # type: ignore[union-attr]
    assert states == {"primary": FileState.AVAILABLE}


@pytest.mark.req("SVC-33")
def test_the_transfer_guard_skips_an_unselected_path_and_allows_a_selected_one(
    ctx: AppContext,
) -> None:
    file_id = upload(ctx)
    _destination(ctx, exclude=["p"])
    skipped = transfer.transfer_file.fn(file_id, "primary", "secondary")
    assert skipped.outcome == "skipped"
    with ctx.sessionmaker() as session:
        names = {c.storage_location.name for c in session.query(FileStorageLocation)}
    assert names == {"primary"}  # nothing reserved at the destination
    _destination(ctx)
    assert transfer.transfer_file.fn(file_id, "primary", "secondary").outcome == "copied"
    assert PATH.startswith("p/")


@pytest.mark.req("SVC-33")
def test_notifications_trigger_only_for_selected_files(
    ctx: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    from heliopuddle.server.services import rule_control

    _destination(ctx, include=["**/*.cdf"])
    _rule(ctx)
    ids = {path: seed(ctx, path) for path in ("a.cdf", "b.csv")}
    triggered: list[str] = []
    monkeypatch.setattr(rule_control, "trigger_rule", lambda c, p, n: triggered.append(n))
    rule_notify._notify(ctx, "demo", (ids["b.csv"],))
    assert triggered == []
    rule_notify._notify(ctx, "demo", (ids["a.cdf"],))
    assert triggered == ["archive"]


def _hash_rule(paths: PathSettings | None) -> str:
    spec = RuleSpec.model_validate(
        {"action": "copy", "source": "primary", "destination": "mirror", "match": {"paths": ["**"]}}
    )
    return rule_spec_hash(_Rule("demo", 1, 1, spec, "r", paths))


@pytest.mark.req("SVC-33")
def test_a_pattern_change_invalidates_the_continuation_hash() -> None:
    plain = _hash_rule(PathSettings())
    assert plain == _hash_rule(None)
    spec_only = sha256(
        RuleSpec.model_validate(
            {
                "action": "copy",
                "source": "primary",
                "destination": "mirror",
                "match": {"paths": ["**"]},
            }
        )
        .model_dump_json()
        .encode()
    ).hexdigest()
    assert plain == spec_only  # no subfolder and no patterns: today's hash
    cdf = _hash_rule(PathSettings(include=["**/*.cdf"]))
    assert cdf != plain
    assert cdf != _hash_rule(PathSettings(include=["**/*.csv"]))
    assert cdf != _hash_rule(PathSettings(include=["**/*.cdf"], exclude=["tmp"]))
    assert cdf == _hash_rule(PathSettings(include=["**/*.cdf"]))
    assert _hash_rule(PathSettings(project_subfolder="m", include=["**"])) != _hash_rule(
        PathSettings(project_subfolder="m")
    )


@pytest.mark.req("SVC-33")
def test_a_folder_glob_with_a_trailing_slash_also_selects_a_file_of_that_name(
    ctx: AppContext, engine: SimpleNamespace
) -> None:
    # ``data/`` selects the file ``data`` too (glob_match_tree strips the slash),
    # so the SQL narrowing must not require the slash.
    paths = _destination(ctx, include=["data/"])
    _rule(ctx)
    assert paths.selects("data")
    wanted = {seed(ctx, "data"), seed(ctx, "data/x.dat")}
    seed(ctx, "database.dat")
    engine.module.run_rule.fn("demo", "archive")
    assert set(engine.calls) == wanted
