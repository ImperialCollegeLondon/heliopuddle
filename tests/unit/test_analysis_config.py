"""The ``file_analysis:`` block of a project file (ANA-01)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from heliopuddle.config.models import FileAnalysisConfig, ProjectConfig

pytestmark = pytest.mark.req("ANA-01")


def _config(**values: Any) -> FileAnalysisConfig:
    return FileAnalysisConfig.model_validate({"paths_to_match": ["data/**"], **values})


def test_the_defaults() -> None:
    config = _config(file_patterns=[{"pattern": "**", "columns_to_check": [{"column_name": "b"}]}])
    assert (config.default_gap_threshold_seconds, config.schedule) == (60, None)
    pattern = config.file_patterns[0]
    assert (pattern.datetime_column, pattern.expected_interval) == (None, None)
    check = pattern.columns_to_check[0]
    assert check.check_for_empty and check.check_for_bad_data and check.expected_range is None
    assert "N/A" in check.match_as_bad_data
    project = ProjectConfig.model_validate(
        {"project": "p", "storage_locations": [{"name": "a", "url": "memory://a"}]}
    )
    assert project.file_analysis is None


@pytest.mark.parametrize(
    ("path", "selected"),
    [
        ("data/a.cdf", True), ("data/x/y/a.CSV", True), ("data/a.parquet", True),
        ("data/a.png", False), ("other/a.cdf", False),
    ],
)  # fmt: skip
def test_which_files_are_selected(path: str, selected: bool) -> None:
    assert _config().selects(path) is selected


def test_the_first_matching_pattern_applies() -> None:
    config = _config(file_patterns=[{"pattern": "data/a*"}, {"pattern": "data/**"}])
    found = [config.pattern_for(path) for path in ("data/a.csv", "data/b.csv", "x.csv")]
    assert [p.pattern if p else None for p in found] == ["data/a*", "data/**", None]


@pytest.mark.parametrize(
    ("text", "seconds"), [("00:00:01", 1), ("00:00:00.200", 0.2), ("01:02:03", 3723)]
)
def test_the_expected_interval(text: str, seconds: float) -> None:
    config = _config(file_patterns=[{"pattern": "**", "expected_time_between_records": text}])
    assert config.file_patterns[0].expected_interval == timedelta(seconds=seconds)


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"paths_to_match": []}, "paths_to_match"),
        ({"paths_to_match": ["/data/**"]}, "paths_to_match"),
        ({"file_patterns": [{"pattern": "../**"}]}, "relative paths"),
        ({"max_files_per_run": 500}, "max_files_per_run"),
        ({"schedule": "every day"}, "schedule"),
        ({"default_gap_threshold_seconds": 0}, "default_gap_threshold_seconds"),
        ({"file_patterns": [{"pattern": "**", "expected_time_between_records": "5s"}]}, "HH:MM:SS"),
        ({"file_patterns": [{"pattern": "**", "expected_time_between_records": "00:00:00"}]},
         "above zero"),
        ({"file_patterns": [{"pattern": "**", "columns_to_check": [
            {"column_name": "b", "expected_range": [5, 1]}]}]}, "min <= max"),
    ],
)  # fmt: skip
def test_mistakes_are_refused(values: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _config(**values)
