"""PathSettings: the project subfolder and include/exclude globs (STO-26)."""

from __future__ import annotations

import json
import re

import pytest
from pydantic import ValidationError

from heliopuddle.storage.path_settings import PathSettings

TOKEN = "0b6f1c1e-2d3a-4c5b-8d7e-9f0a1b2c3d4e"


def ps(**kw: object) -> PathSettings:
    return PathSettings.model_validate(kw)


@pytest.mark.req("STO-26")
@pytest.mark.parametrize(
    ("settings", "path", "expected"),
    [
        ({}, "a/b.txt", True),
        ({"include": ["**/*.cdf"]}, "a/b.cdf", True),
        ({"include": ["**/*.cdf"]}, "b.cdf", True),
        ({"include": ["**/*.cdf"]}, "a/b.txt", False),
        ({"exclude": ["**/.*"]}, ".hidden", False),
        ({"exclude": ["**/.*"]}, "a/.git/config", False),
        ({"exclude": ["**/.*"]}, "a/.env", False),
        ({"exclude": ["**/.*"]}, "a/b.txt", True),
        ({"exclude": ["**/.git"]}, "a/.git/config", False),
        ({"exclude": ["**/.git"]}, "a/gitlike/config", True),
        ({"include": ["science", "calibration"]}, "science/x/y.cdf", True),
        ({"include": ["science", "calibration"]}, "calibration/y", True),
        ({"include": ["science", "calibration"]}, "other/y", False),
        ({"include": ["science/**"], "exclude": ["**/*.tmp"]}, "science/a.tmp", False),
        ({"include": ["science/**"], "exclude": ["**/*.tmp"]}, "science/a.cdf", True),
        ({"project_subfolder": "mirror"}, "mirror/a.txt", True),
        ({"project_subfolder": "mirror"}, "other/a.txt", False),
        ({"project_subfolder": "mirror"}, "mirror", False),
        ({"project_subfolder": "mirror", "include": ["mirror/**/*.cdf"]}, "mirror/a/b.cdf", True),
        ({"project_subfolder": "mirror", "include": ["mirror/**/*.cdf"]}, "mirror/a.txt", False),
        ({"include": ["**/*.cdf"]}, f"a/x.cdf.{TOKEN}.hp-tmp", True),
        ({"include": ["**/*.cdf"]}, f"a/x.txt.{TOKEN}.hp-tmp", False),
        ({"include": ["**/*.cdf"]}, f"a/x.cdf.{TOKEN}.hp-old.hp-tmp", True),
    ],
)
def test_selects_truth_table(settings: dict[str, object], path: str, expected: bool) -> None:
    assert ps(**settings).selects(path) is expected


@pytest.mark.req("STO-26")
def test_rejection_messages() -> None:
    assert ps(project_subfolder="upload_mirror").rejection("a/b") == (
        "outside project_subfolder 'upload_mirror'"
    )
    assert ps(include=["science/**", "*.cdf"]).rejection("x/y.txt") == (
        "matches no include glob (science/**, *.cdf)"
    )
    assert ps(exclude=["**/.*"]).rejection("a/.env") == "matches exclude glob '**/.*'"
    assert ps().rejection("a/b") is None


_SETTINGS = [
    {},
    {"include": ["**/*.cdf"]},
    {"include": ["science", "calibration"]},
    {"include": ["science/**/*.cdf", "cal/*"]},
    {"include": ["a/b/c.txt"]},
    {"exclude": ["**/.*", "**/__pycache__"]},
    {"exclude": ["a/b"], "include": ["a/**"]},
    {"project_subfolder": "mirror", "include": ["mirror/**/*.cdf"]},
    {"project_subfolder": "a/b"},
    {"project_subfolder": "a/b", "exclude": ["a/b/x"]},
    {"include": ["**"]},
]
_PATHS = [
    "a.cdf",
    "science/x.cdf",
    "science/sub/x.cdf",
    "calibration/c.txt",
    "cal/c",
    "a/b/c.txt",
    "a/b/x/y",
    "a/b/z",
    "a/.git/config",
    "a/__pycache__/x.pyc",
    "mirror/a/b.cdf",
    "mirror/x.txt",
    "other/x",
    "sciencefoo/x.cdf",
]


def _folders(paths: list[str]) -> set[str]:
    out = {""}
    for p in paths:
        parts = p.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            out.add("/".join(parts[:i]))
    return out


@pytest.mark.req("STO-26")
@pytest.mark.parametrize("settings", _SETTINGS)
def test_may_contain_is_sound(settings: dict[str, object]) -> None:
    s = ps(**settings)
    for folder in _folders(_PATHS):
        if not s.may_contain(folder):
            below = [p for p in _PATHS if folder == "" or p.startswith(folder + "/")]
            assert not any(s.selects(p) for p in below), (settings, folder)


@pytest.mark.req("STO-26")
def test_may_contain_prunes() -> None:
    s = ps(include=["science/**"], exclude=["**/.git"])
    assert s.may_contain("") and s.may_contain("science") and s.may_contain("science/a")
    assert not s.may_contain("other")
    assert not s.may_contain("science/.git")
    assert not ps(exclude=["**/.git"]).may_contain("a/.git")
    sub = ps(project_subfolder="a/b")
    assert sub.may_contain("a") and sub.may_contain("a/b/c") and not sub.may_contain("x")


@pytest.mark.req("STO-26")
def test_patterns_hash_is_stable() -> None:
    assert ps().patterns_hash == "" and not ps().has_patterns
    assert ps(project_subfolder="m").patterns_hash == ""
    a = ps(include=["a", "b"], exclude=["x", "y"])
    b = ps(include=["b", "a", "a"], exclude=["y", "x"], project_subfolder="m")
    assert a.patterns_hash == b.patterns_hash and len(a.patterns_hash) == 64
    assert a.patterns_hash != ps(include=["a"], exclude=["x", "y"]).patterns_hash
    assert ps(exclude=["x"]).patterns_hash != ps(include=["x"]).patterns_hash
    assert ps(exclude=["x"]).has_patterns


@pytest.mark.req("STO-26")
def test_json_round_trip_uses_lists() -> None:
    s = ps(include=["a"], exclude=["b"], project_subfolder="m")
    data = json.loads(s.model_dump_json())
    assert data == {"project_subfolder": "m", "include": ["a"], "exclude": ["b"]}
    assert PathSettings.model_validate(data) == s
    assert s.model_dump(mode="json")["include"] == ["a"]


@pytest.mark.req("DEP-07")
@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"include": []}, "include: [] would exclude every file; omit include"),
        ({"include": [""]}, "include: a glob must be a non-empty string"),
        ({"include": ["/abs"]}, "'/abs'"),
        ({"exclude": ["a\\b"]}, "must be relative"),
        ({"exclude": ["a//b"]}, "'a//b'"),
        ({"exclude": ["a/../b"]}, "'a/../b'"),
        ({"exclude": ["./a"]}, "'./a'"),
        ({"include": ["x" * 2000]}, "at most 1024"),
        ({"project_subfolder": "../x"}, "project_subfolder"),
        ({"project_subfolder": "a*"}, "project_subfolder"),
        ({"bogus": 1}, "bogus"),
    ],
)
def test_invalid_settings_name_the_problem(settings: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=re.escape(message)):
        PathSettings.model_validate(settings)


@pytest.mark.req("STO-26")
def test_trailing_slash_glob_is_valid() -> None:
    assert ps(exclude=["a/.git/"]).selects("a/x")


def _load(tmp_path, body: str):  # type: ignore[no-untyped-def]
    from heliopuddle.config.loader import load_project

    path = tmp_path / "p.yaml"
    path.write_text("project: p\nstorage_locations:\n  - name: s\n    url: file:///x\n" + body)
    return path, load_project(path)


@pytest.mark.req("DEP-07")
def test_paths_block_loads(tmp_path) -> None:  # type: ignore[no-untyped-def]
    _, cfg = _load(
        tmp_path,
        "    paths:\n      project_subfolder: m/\n      include: ['**/*.cdf']\n"
        "      exclude: ['**/.*']\n",
    )
    loc = cfg.storage_locations[0]
    assert loc.project_subfolder == "m" and loc.paths.include == ("**/*.cdf",)
    assert loc.identity == f"file:///x [project_subfolder=m] [patterns={loc.paths.patterns_hash}]"


@pytest.mark.req("DEP-07")
@pytest.mark.parametrize(
    ("body", "field"),
    [
        ("    paths:\n      include: ['/abs']\n", "include"),
        ("    paths:\n      exclude: ['a//b']\n", "exclude"),
        ("    paths:\n      include: []\n", "include"),
        ("    paths:\n      project_subfolder: '../x'\n", "project_subfolder"),
        ("    path_prefix: upload_mirror\n", "paths: {project_subfolder: <folder>}"),
    ],
)
def test_bad_paths_stop_loading_naming_the_field(tmp_path, body: str, field: str) -> None:  # type: ignore[no-untyped-def]
    from heliopuddle.config.loader import ConfigError

    with pytest.raises(ConfigError) as e:
        _load(tmp_path, body)
    assert "p.yaml" in str(e.value) and field in str(e.value)
