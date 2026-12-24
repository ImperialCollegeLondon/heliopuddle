"""Globs match in time linear in the path, whatever the glob (UI-06, SVC-04)."""

from __future__ import annotations

import random
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from heliopuddle.globs import MAX_GLOB_LENGTH, compile_glob, glob_match, glob_match_tree
from tests.unit import _files_api_helpers as _fixtures
from tests.unit._files_api_helpers import _add

client = _fixtures.client
config_dir = _fixtures.config_dir
no_verify = _fixtures.no_verify

PATH = "science/mag/l2/2026/01/imap_mag_l2_norm-dsrf_20260101_v001.cdf"

# Near-misses that make a backtracking regex take exponential time in the
# number of wildcards: ``**?**?…**X`` took 5 s per path at 7 terms.
NEAR_MISSES = ["**?" * 12 + "**X", "*a" * 40 + "b", "**/" * 30 + "*.nope", "?**" * 20 + "Z"]


@pytest.mark.req("UI-06")
@pytest.mark.parametrize("pattern", NEAR_MISSES)
def test_pathological_globs_match_quickly(pattern: str) -> None:
    started = time.perf_counter()
    for _ in range(20):
        assert not glob_match(PATH, pattern)
        assert not glob_match_tree(PATH, pattern)
    assert time.perf_counter() - started < 1.0


@pytest.mark.req("UI-06")
def test_long_paths_use_the_linear_matcher_too() -> None:
    long_path = "a/" * 3000 + "b.cdf"
    started = time.perf_counter()
    # Two wildcards, but the path is too long for the regex: the automaton runs.
    assert glob_match(long_path, "**/*.cdf")
    assert not glob_match(long_path, "*a" * 400 + "x")
    assert time.perf_counter() - started < 1.0


@pytest.mark.req("UI-06")
def test_globs_longer_than_the_limit_are_refused() -> None:
    compile_glob("a" * MAX_GLOB_LENGTH)
    with pytest.raises(ValueError, match="at most"):
        compile_glob("a" * (MAX_GLOB_LENGTH + 1))


@pytest.mark.req("UI-06")
@pytest.mark.usefixtures("no_verify")
def test_the_file_list_answers_a_near_miss_glob_quickly(client: TestClient, store: Path) -> None:
    for i in range(20):
        _add(client, store, f"science/mag/l2/2026/01/file_{i:03d}_v001.cdf")
    started = time.perf_counter()
    r = client.get("/projects/demo/files", params={"path": "**?" * 12 + "**X"})
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 0
    assert time.perf_counter() - started < 2.0
    too_long = client.get("/projects/demo/files", params={"path": "a" * (MAX_GLOB_LENGTH + 1)})
    assert too_long.status_code == 422


@pytest.mark.req("UI-06")
@pytest.mark.parametrize("pattern", ["data/*/*/*/*.cdf", "*/*/*/*/*", "a*b/*.cdf", "**/*.cdf"])
def test_everyday_globs_use_the_fast_regex(pattern: str) -> None:
    assert compile_glob(pattern).fast is not None


@pytest.mark.req("UI-06")
@pytest.mark.parametrize("pattern", ["*a*b*c", "**/*/*", "**?**?**"])
def test_overlapping_wildcards_use_the_automaton(pattern: str) -> None:
    assert compile_glob(pattern).fast is None


@pytest.mark.req("UI-06")
def test_both_matchers_agree_on_newlines() -> None:
    # Paths stored before control characters were refused may hold one.
    for path in ("a\nb/c.txt", "x/y\n.txt"):
        assert glob_match(path, "**/*.txt") == glob_match(path * 1, "**") is True
        long = "z/" * 600 + path  # too long for the regex: the automaton decides
        assert glob_match(long, "**/*.txt")
        assert glob_match(path, "**/*.txt")


@pytest.mark.req("API-02")
def test_looking_for_the_fixed_parts_first_changes_nothing() -> None:
    """The quick look must never refuse a path that the automaton accepts."""
    rng = random.Random(7)
    tokens = ["a", "b", "/", "*", "**", "**/", "?", "ab"]
    paths = ["".join(rng.choices("ab/", k=rng.randint(1, 8))) for _ in range(300)]
    accepted = 0
    for _ in range(300):
        glob = compile_glob("".join(rng.choices(tokens, k=rng.randint(1, 7))))
        for path in paths:
            if glob._run(path, tree=False):
                accepted += 1
                assert glob._has_parts(path), (glob.parts, path)
    assert accepted > 1000
