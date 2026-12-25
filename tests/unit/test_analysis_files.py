"""What file analysis finds in CDF, CSV and Parquet files (ANA-02 to ANA-06)."""

from __future__ import annotations

import json
from datetime import UTC, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from heliopuddle.analysis import cdf
from heliopuddle.analysis.columns import find_runs
from heliopuddle.analysis.readers import analyse_file
from heliopuddle.analysis.result import MAX_RANGES
from heliopuddle.analysis.select import find_datetime_column
from heliopuddle.config.models import FileAnalysisPatternConfig
from tests.unit._analysis_helpers import (
    FILL,
    T0,
    analyse,
    config,
    seconds,
    write_cdf,
    write_csv,
)

# --- times and gaps -----------------------------------------------------------------


@pytest.mark.req("ANA-03")
def test_times_gaps_and_deltas(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "a.csv", seconds(0, 1, 2, 12, 13))
    found = analyse(path, config(expected_time_between_records="00:00:01"))
    assert found["record_count"] == 5
    assert found["first_timestamp"] == T0.replace(tzinfo=UTC)
    assert found["last_timestamp"] == T0.replace(tzinfo=UTC) + timedelta(seconds=13)
    assert found["has_gaps"] is True
    assert found["gaps"] == [
        {
            "start_time": "2026-01-01T00:00:02",
            "end_time": "2026-01-01T00:00:12",
            "duration_seconds": 10.0,
        }
    ]
    assert found["gap_count"] == 1
    assert found["total_gap_duration"] == timedelta(seconds=10)
    assert found["total_time_without_gaps"] == timedelta(seconds=3)
    assert found["min_delta_between_timestamps"] == timedelta(seconds=1)
    assert found["max_delta_between_timestamps"] == timedelta(seconds=10)
    assert found["avg_delta_between_timestamps"] == timedelta(seconds=3.25)
    assert found["median_delta_between_timestamps"] == timedelta(seconds=1)
    assert found["notes"] is None


@pytest.mark.req("ANA-03")
def test_a_gap_is_longer_than_twice_the_expected_interval_or_the_default(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "a.csv", seconds(0, 10, 30, 51))
    assert analyse(path, config(expected_time_between_records="00:00:10"))["gap_count"] == 1
    assert analyse(path)["has_gaps"] is False  # 60 s by default
    assert analyse(path, config(default_gap_threshold_seconds=15))["gap_count"] == 2


@pytest.mark.req("ANA-03")
def test_records_out_of_order_are_sorted_first_and_noted(tmp_path: Path) -> None:
    found = analyse(write_csv(tmp_path / "a.csv", seconds(5, 0, 1, 2, 3, 4)))
    assert found["has_gaps"] is False
    assert found["first_timestamp"] == T0.replace(tzinfo=UTC)
    assert found["min_delta_between_timestamps"] == timedelta(seconds=1)
    assert "not in time order" in found["notes"][0]


@pytest.mark.req("ANA-03")
def test_one_record_has_no_gaps_and_no_deltas(tmp_path: Path) -> None:
    found = analyse(write_csv(tmp_path / "a.csv", seconds(0)))
    assert (found["record_count"], found["has_gaps"]) == (1, False)
    assert found["first_timestamp"] == found["last_timestamp"]
    assert found["avg_delta_between_timestamps"] is None


@pytest.mark.req("ANA-03")
def test_a_file_without_times_says_so_with_null(tmp_path: Path) -> None:
    path = tmp_path / "a.csv"
    path.write_text("a,b\n1,2\n3,4\n")
    found = analyse(path)
    assert (found["record_count"], found["has_gaps"]) == (2, None)
    path.write_text("time,b\nx,2\ny,4\n")
    found = analyse(path)
    assert found["has_gaps"] is None
    assert found["notes"] == ["The time column 'time' holds no times."]


@pytest.mark.req("ANA-03")
def test_long_lists_are_cut_but_counted(tmp_path: Path) -> None:
    n = MAX_RANGES + 50
    path = write_csv(tmp_path / "a.csv", seconds(*range(0, n * 100, 100)))
    found = analyse(path)
    assert (len(found["gaps"]), found["gap_count"]) == (MAX_RANGES, n - 1)


@pytest.mark.req("ANA-03")
@pytest.mark.parametrize(
    ("names", "configured", "expected"),
    [
        (["x", "START_TIME", "epoch"], None, "epoch"),
        (["x", "Date", "mytime"], None, "mytime"),
        (["x", "y"], None, None),
        (["Shcoarse", "epoch"], "shcoarse", "Shcoarse"),
        (["epoch"], "absent", None),
    ],
)
def test_the_time_column(names: list[str], configured: str | None, expected: str | None) -> None:
    pattern = FileAnalysisPatternConfig(pattern="**", datetime_column=configured)
    assert find_datetime_column(names, pattern) == expected


# --- bad and missing data -------------------------------------------------------------


@pytest.mark.req("ANA-04")
def test_missing_and_bad_values_of_a_csv(tmp_path: Path) -> None:
    path = write_csv(
        tmp_path / "a.csv", seconds(*range(8)), v=[1, None, None, -999, 5, "BAD", 7, 50]
    )
    check = {"column_name": "v", "match_as_bad_data": ["BAD"], "expected_range": [0, 10]}
    found = analyse(path, config(check, nan_sentinel=-999))
    assert found["column_stats"]["v"] == {
        "null_count": 2,
        "total_count": 8,
        "bad_data_count": 3,
        "out_of_range_count": 1,
        "min": 1.0,
        "max": 50.0,
        "mean": 15.75,
    }
    assert (found["has_bad_data"], found["has_missing_data"]) == (True, True)
    assert found["nan_gaps"] == [
        {
            "column": "v",
            "start_time": "2026-01-01T00:00:01",
            "end_time": "2026-01-01T00:00:03",
            "count": 3,
            "duration_seconds": 2.0,
        },
        {
            "column": "v",
            "start_time": "2026-01-01T00:00:05",
            "end_time": "2026-01-01T00:00:05",
            "count": 1,
            "duration_seconds": 0.0,
        },
        {
            "column": "v",
            "start_time": "2026-01-01T00:00:07",
            "end_time": "2026-01-01T00:00:07",
            "count": 1,
            "duration_seconds": 0.0,
        },
    ]
    assert found["missing_data_gaps"] == [
        {
            "column": "v",
            "start_time": "2026-01-01T00:00:01",
            "end_time": "2026-01-01T00:00:02",
            "count": 2,
        }
    ]
    assert (found["nan_gap_count"], found["missing_data_gap_count"]) == (3, 1)


@pytest.mark.req("ANA-04")
def test_checks_can_be_switched_off(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "a.csv", seconds(0, 1, 2), v=[1, None, -1e31])
    check = {"column_name": "v", "check_for_bad_data": False, "check_for_empty": False}
    found = analyse(path, config(check))
    assert (found["has_bad_data"], found["has_missing_data"]) == (None, None)
    stats = found["column_stats"]["v"]
    assert (stats["null_count"], stats["bad_data_count"]) == (None, None)  # not checked


@pytest.mark.req("ANA-04")
def test_a_clean_column_reports_no_problem(tmp_path: Path) -> None:
    found = analyse(write_csv(tmp_path / "a.csv", seconds(0, 1), v=[1, 2]), config("v"))
    assert (found["has_bad_data"], found["has_missing_data"]) == (False, False)
    assert found["column_stats"]["v"]["mean"] == 1.5
    assert not found["incomplete"]


@pytest.mark.req("ANA-04")
def test_a_text_column_is_missing_only_where_it_is_empty(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "a.csv", seconds(0, 1, 2), mode=["on", None, "off"])
    stats = analyse(path, config("mode"))["column_stats"]["mode"]
    assert stats["null_count"] == 1
    assert (stats["min"], stats["mean"]) == (None, None)


@pytest.mark.req("ANA-04")
def test_the_time_column_itself_can_be_checked(tmp_path: Path) -> None:
    found = analyse(write_csv(tmp_path / "a.csv", seconds(0, 1), v=[1, 2]), config("time"))
    assert found["has_missing_data"] is False


@pytest.mark.req("ANA-04")
def test_infinite_values_do_not_reach_the_json(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "a.csv", seconds(0, 1), v=[1, "inf"])
    found = analyse(path, config("v"))
    json.dumps(found["column_stats"], allow_nan=False)
    assert found["column_stats"]["v"]["max"] is None


@pytest.mark.req("ANA-04")
def test_a_column_that_is_not_there_is_noted(tmp_path: Path) -> None:
    found = analyse(write_csv(tmp_path / "a.csv", seconds(0), v=[1]), config("v", "w"))
    assert list(found["column_stats"]) == ["v"]
    assert found["notes"] == ["Not in the file, so not checked: w."]


@pytest.mark.req("ANA-04")
def test_runs_of_records_with_several_values() -> None:
    mask = np.array([[0, 0], [1, 0], [0, 1], [0, 0], [1, 1]], dtype=bool)
    assert find_runs(mask) == ([(1, 2), (4, 4)], 2)
    assert find_runs(np.zeros(3, dtype=bool)) == ([], 0)


# --- formats ---------------------------------------------------------------------------


@pytest.mark.req("ANA-05")
def test_a_cdf(tmp_path: Path) -> None:
    field = np.array([[1.0, 2.0], [FILL, 2.0], [3.0, np.nan], [4.0, 5.0]])
    path = write_cdf(
        tmp_path / "a.cdf",
        seconds(0, 1, 2, 3),
        {"field": field, "zero": np.zeros(4)},
        {"Project": {0: "demo"}, "Sources": {0: "x", 1: "y"}},
    )
    cfg = config("field", "zero", cdf_attributes_to_index=["Project", "Sources", "Absent"])
    found = analyse(path, cfg)
    assert found["record_count"] == 4
    assert found["first_timestamp"] == T0.replace(tzinfo=UTC)
    assert found["has_gaps"] is False
    stats = found["column_stats"]["field"]
    assert (stats["null_count"], stats["bad_data_count"], stats["total_count"]) == (1, 1, 8)
    assert (stats["min"], stats["max"]) == (1.0, 5.0)
    assert [(g["start_time"][-2:], g["count"]) for g in found["nan_gaps"]] == [("01", 2)]
    assert [(g["start_time"][-2:], g["count"]) for g in found["missing_data_gaps"]] == [("02", 1)]
    assert found["cdf_attributes"] == {"Project": ["demo"], "Sources": ["x", "y"]}


@pytest.mark.req("ANA-05")
def test_a_sentinel_of_zero(tmp_path: Path) -> None:
    path = write_cdf(tmp_path / "a.cdf", seconds(0, 1), {"v": np.array([0.0, 1.0])})
    stats = analyse(path, config("v", nan_sentinel=0))["column_stats"]["v"]
    assert stats["bad_data_count"] == 1


@pytest.mark.req("ANA-05")
def test_a_cdf_without_times_still_has_a_record_count(tmp_path: Path) -> None:
    path = write_cdf(tmp_path / "a.cdf", None, {"v": np.arange(7.0)})
    found = analyse(path, config("v"))
    assert (found["record_count"], found["has_gaps"]) == (7, None)


@pytest.mark.req("ANA-05")
def test_parquet_and_csv_give_the_same(tmp_path: Path) -> None:
    csv = write_csv(tmp_path / "a.csv", seconds(0, 1, 200), v=[1.5, None, 3.0])
    table = pd.read_csv(csv, parse_dates=["time"])
    table.to_parquet(tmp_path / "a.parquet")
    assert analyse(tmp_path / "a.parquet", config("v")) == analyse(csv, config("v"))


@pytest.mark.req("ANA-05")
def test_empty_files_have_no_records(tmp_path: Path) -> None:
    path = tmp_path / "a.csv"
    path.write_text("")
    assert analyse(path)["record_count"] == 0
    path.write_text("time,v\n")
    found = analyse(path, config("v"))
    assert (found["record_count"], found["has_gaps"]) == (0, None)


@pytest.mark.req("ANA-05")
def test_a_csv_with_cdf_epochs(tmp_path: Path) -> None:
    path = tmp_path / "a.csv"
    # 2026-01-01T00:00:00 as TT2000, and a second later
    path.write_text("epoch,v\n820497669184000000,1\n820497670184000000,2\n")
    found = analyse(path)
    assert found["first_timestamp"] == T0.replace(tzinfo=UTC)
    assert found["median_delta_between_timestamps"] == timedelta(seconds=1)


@pytest.mark.req("ANA-06")
def test_content_that_cannot_be_read_raises(tmp_path: Path) -> None:
    path = tmp_path / "a.cdf"
    path.write_bytes(b"not a cdf")
    with pytest.raises(OSError, match="is not a CDF file"):
        analyse(path)
    with pytest.raises(ValueError, match="not analysed"):
        analyse_file(str(path), "a.txt", config())


@pytest.mark.req("ANA-06")
def test_one_unreadable_column_does_not_lose_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_cdf(tmp_path / "a.cdf", seconds(0, 1), {"a": np.ones(2), "b": np.ones(2)})
    real = cdf.cdflib.CDF.varget

    def varget(self: object, name: str, *args: object) -> object:
        if name == "a":
            raise ValueError("broken")
        return real(self, name, *args)

    monkeypatch.setattr(cdf.cdflib.CDF, "varget", varget)
    found = analyse(path, config("a", "b"))
    assert list(found["column_stats"]) == ["b"]
    assert found["notes"] == ["Column 'a' could not be read (ValueError)."]
