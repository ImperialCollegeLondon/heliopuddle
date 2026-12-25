"""File analysis of awkward but real files: odd times, wrong separators, nested columns."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from cdflib import cdfepoch
from cdflib.cdfwrite import CDF as CDFWriter

from heliopuddle.analysis import times
from heliopuddle.analysis.result import AnalysisResult
from tests.unit._analysis_helpers import FILL, T0, analyse, config, seconds, write_cdf, write_csv

T0_UTC = T0.replace(tzinfo=UTC)
TT2000 = 820497669184000000  # T0


def _csv(tmp_path: Path, text: str, *columns: Any, **settings: Any) -> dict[str, Any]:
    path = tmp_path / "a.csv"
    path.write_text(text)
    return analyse(path, config(*columns, **settings))


def _cdf(path: Path, kind: int, values: np.ndarray, name: str = "epoch") -> Path:
    writer = CDFWriter(str(path), cdf_spec={"Compressed": 0})
    spec = {"Variable": name, "Data_Type": kind, "Num_Elements": 1, "Rec_Vary": True}
    writer.write_var(spec | {"Dim_Sizes": [], "Compress": 0}, {}, values)
    writer.close()
    return path


# --- times ----------------------------------------------------------------------------


@pytest.mark.req("ANA-03", "ANA-05")
def test_whole_seconds_among_fractions_are_times_too(tmp_path: Path) -> None:
    lines = [f"{t.isoformat()},1" for t in seconds(0, 0.5, 1, 1.5, 2)]
    found = _csv(tmp_path, "time,v\n" + "\n".join(lines) + "\n")
    assert found["notes"] is None
    assert found["max_delta_between_timestamps"] == timedelta(seconds=0.5)


@pytest.mark.req("ANA-05")
@pytest.mark.parametrize(
    ("column", "values"),
    [
        ("epoch", [TT2000, TT2000 + 10**9]),
        ("epoch_tt2000", [TT2000, TT2000 + 10**9]),
        ("epoch", [63934444800000.0, 63934444801000.0]),
        ("time", [1767225600, 1767225601]),
        ("time", [1767225600000, 1767225601000]),
        ("epoch", [1767225600000000, 1767225601000000]),
        ("epoch", [TT2000, None, TT2000 + 10**9]),
    ],
)
def test_numbers_are_understood_by_their_size(
    tmp_path: Path, column: str, values: list[Any]
) -> None:
    rows = "".join(f"{'' if v is None else v},1\n" for v in values)
    found = _csv(tmp_path, f"{column},v\n{rows}")
    assert abs(found["first_timestamp"] - T0_UTC) < timedelta(microseconds=1)
    assert found["max_delta_between_timestamps"] == timedelta(seconds=1)


@pytest.mark.req("ANA-03", "ANA-05")
@pytest.mark.parametrize("value", [TT2000, 5])
def test_numbers_of_an_unknown_kind_are_no_times(tmp_path: Path, value: int) -> None:
    found = _csv(tmp_path, f"time,v\n{value},1\n{value + 1},1\n")
    assert (found["first_timestamp"], found["has_gaps"], found["incomplete"]) == (None, None, True)
    assert "numbers of an unknown kind" in found["notes"][0]


@pytest.mark.req("ANA-06")
def test_too_little_memory_is_not_taken_for_other_times(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(values: object) -> None:
        raise MemoryError

    monkeypatch.setattr(times.cdflib.cdfepoch, "to_datetime", fail)
    with pytest.raises(MemoryError):
        times.number_times(np.array([TT2000]), "epoch", AnalysisResult())


@pytest.mark.req("ANA-05")
@pytest.mark.parametrize("suffix", ["csv", "parquet"])
def test_a_time_far_away_is_no_time_but_does_not_lose_the_file(tmp_path: Path, suffix: str) -> None:
    at = [T0, T0 + timedelta(seconds=1), datetime(9999, 12, 31), datetime(1, 1, 1)]
    path = tmp_path / f"a.{suffix}"
    if suffix == "csv":
        path.write_text("time,v\n" + "".join(f"{t.isoformat()},1\n" for t in at))
    else:
        pq.write_table(pa.table({"time": pa.array(at, pa.timestamp("us")), "v": [1] * 4}), path)
    found = analyse(path, config("v"))
    assert found["last_timestamp"] == T0_UTC + timedelta(seconds=1)
    assert found["notes"] == ["2 of the 4 records have no time."]
    assert found["incomplete"]


@pytest.mark.req("ANA-05")
@pytest.mark.parametrize(
    ("dates", "first", "last"),
    [
        (["01/02/2026", "02/02/2026", "13/02/2026"], (2026, 2, 1), (2026, 2, 13)),
        (["01/02/2026", "01/13/2026"], (2026, 1, 2), (2026, 1, 13)),
    ],
)
def test_other_dates_say_how_they_were_read(
    tmp_path: Path, dates: list[str], first: tuple[int, ...], last: tuple[int, ...]
) -> None:
    found = _csv(tmp_path, "date,v\n" + "".join(f"{d},1\n" for d in dates))
    assert found["first_timestamp"].timetuple()[:3] == first
    assert found["last_timestamp"].timetuple()[:3] == last
    assert "use YYYY-MM-DD" in found["notes"][0]


@pytest.mark.req("ANA-05")
@pytest.mark.parametrize("kind", [times.CDF_EPOCH, times.CDF_EPOCH16])
def test_the_older_cdf_times(tmp_path: Path, kind: int) -> None:
    parts = [[2026, 1, 1, 0, 0, s, 250] for s in (0, 1)]
    if kind == times.CDF_EPOCH:
        values = np.array([*cdfepoch.compute_epoch(parts), FILL])
    else:
        parts = [[*p, 0, 0, 0] for p in parts]
        values = np.array([*cdfepoch.compute_epoch16(parts), complex(FILL, FILL)])
    found = analyse(_cdf(tmp_path / "a.cdf", kind, values))
    assert found["first_timestamp"] == T0_UTC + timedelta(milliseconds=250)
    assert found["max_delta_between_timestamps"] == timedelta(seconds=1)
    assert found["notes"] == ["1 of the 3 records have no time."]


@pytest.mark.req("ANA-05")
def test_a_real_time_variable_goes_before_one_with_a_similar_name(tmp_path: Path) -> None:
    path = write_cdf(tmp_path / "a.cdf", None, {"epoch_delta": np.ones(2)})
    assert analyse(path)["incomplete"]
    path = tmp_path / "b.cdf"
    writer = CDFWriter(str(path), cdf_spec={"Compressed": 0})
    spec = {"Num_Elements": 1, "Rec_Vary": True, "Dim_Sizes": [], "Compress": 0}
    writer.write_var(spec | {"Variable": "epoch_delta", "Data_Type": 45}, {}, np.ones(2))
    at = np.array([TT2000, TT2000 + 10**9])
    writer.write_var(spec | {"Variable": "Epoch", "Data_Type": 33}, {}, at)
    writer.close()
    assert analyse(path)["first_timestamp"] == T0_UTC


# --- records out of order, and long lists ------------------------------------------------


@pytest.mark.req("ANA-04")
def test_runs_never_go_backwards(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "a.csv", seconds(9, 1, 2, 3), v=[None, None, 1, -1e31])
    found = analyse(path, config("v"))
    runs = [(r["start_time"][-2:], r["end_time"][-2:]) for r in found["nan_gaps"]]
    assert runs == [("01", "01"), ("03", "09")]
    assert all(r["duration_seconds"] >= 0 for r in found["nan_gaps"])


@pytest.mark.req("ANA-02", "ANA-04")
def test_a_long_list_holds_the_earliest_of_every_column(tmp_path: Path) -> None:
    n = 2400
    odd = [None if i % 2 else 1 for i in range(n)]
    path = write_csv(tmp_path / "a.csv", seconds(*range(n)), a=odd, b=odd)
    found = analyse(path, config("a", "b"))
    assert found["missing_data_gap_count"] == n
    assert len(found["missing_data_gaps"]) == 1000
    assert {run["column"] for run in found["missing_data_gaps"]} == {"a", "b"}


# --- columns ------------------------------------------------------------------------------


@pytest.mark.req("ANA-05")
def test_an_extra_separator_does_not_shift_the_columns(tmp_path: Path) -> None:
    found = _csv(tmp_path, "time,a,b\n2026-01-01T00:00:00,1,2,\n2026-01-01T00:00:01,1,2,\n", "b")
    assert found["first_timestamp"] == T0_UTC
    assert found["column_stats"]["b"]["mean"] == 2


@pytest.mark.req("ANA-05")
def test_a_csv_without_column_names_says_so(tmp_path: Path) -> None:
    found = _csv(tmp_path, "2026-01-01T00:00:00,1\n2026-01-01T00:00:01,2\n")
    assert found["incomplete"]
    assert "first line looks like data" in found["notes"][0]


@pytest.mark.req("ANA-04", "ANA-05")
def test_texts_that_stand_for_bad_data_in_a_csv(tmp_path: Path) -> None:
    rows = zip(seconds(*range(6)), ["1.5", "", "-999", "NA", "N/A", "nan"], strict=True)
    text = "time,v\n" + "".join(f"{t.isoformat()},{v}\n" for t, v in rows)
    stats = _csv(tmp_path, text, "v")["column_stats"]["v"]
    assert (stats["bad_data_count"], stats["null_count"]) == (2, 2)
    check = {"column_name": "v", "match_as_bad_data": ["-999"]}
    stats = _csv(tmp_path, text, check)["column_stats"]["v"]
    assert (stats["bad_data_count"], stats["null_count"], stats["min"]) == (1, 4, 1.5)


@pytest.mark.req("ANA-04")
def test_text_where_numbers_are_expected_is_noted(tmp_path: Path) -> None:
    text = "time,v\n2026-01-01T00:00:00,ERROR\n2026-01-01T00:00:01,#REF!\n"
    found = _csv(tmp_path, text, {"column_name": "v", "expected_range": [0, 1]})
    assert (found["has_bad_data"], found["incomplete"]) == (False, True)
    assert "holds text" in found["notes"][0]


@pytest.mark.req("ANA-04")
def test_whole_numbers_near_the_fill_value_are_good(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "a.csv", seconds(0, 1, 2), v=[-32768, -32750, -32736])
    stats = analyse(path, config("v", nan_sentinel=-32768))["column_stats"]["v"]
    assert (stats["bad_data_count"], stats["min"]) == (1, -32750)


@pytest.mark.req("ANA-05")
def test_a_parquet_column_of_lists_is_checked_like_a_vector(tmp_path: Path) -> None:
    lists = [[1.0, 2.0], [FILL, 2.0], None, [3.0, float("nan")]]
    table = pa.table({"time": seconds(0, 1, 2, 3), "v": pa.array(lists, pa.list_(pa.float64()))})
    pq.write_table(table, tmp_path / "a.parquet")
    found = analyse(tmp_path / "a.parquet", config({"column_name": "v", "expected_range": [0, 2]}))
    stats = found["column_stats"]["v"]
    assert (stats["total_count"], stats["null_count"], stats["bad_data_count"]) == (8, 3, 2)
    assert (stats["min"], stats["max"], stats["out_of_range_count"]) == (1, 3, 1)


@pytest.mark.req("ANA-05")
def test_parquet_columns_of_other_kinds(tmp_path: Path) -> None:
    at = pa.array(seconds(0, 1), pa.timestamp("ms"))
    table = pa.table(
        [
            at,
            pa.array([1, None], pa.decimal128(5, 2)),
            pa.array(["x", "y"]).dictionary_encode(),
            pa.array([{"a": 1}, {"a": 2}]),
            pa.array([[1.0], [1.0, 2.0]]),
            pa.array([T0, None], pa.timestamp("ms")),
            pa.array([1, 2]),
            pa.array([1, 2]),
        ],
        names=["time", "decimal", "text", "nested", "uneven", "other", "twice", "twice"],
    )
    pq.write_table(table, tmp_path / "a.parquet")
    names = ["decimal", "text", "nested", "uneven", "other", "twice"]
    found = analyse(tmp_path / "a.parquet", config(*names))
    stats = found["column_stats"]
    assert set(stats) == {"decimal", "text", "other"}
    assert (stats["decimal"]["null_count"], stats["decimal"]["max"]) == (1, 1)
    assert (stats["other"]["null_count"], stats["other"]["min"]) == (1, T0_UTC.timestamp() * 1e9)
    notes = " ".join(found["notes"])
    for text in ("more than one column called twice", "'nested' could not", "'uneven' could not"):
        assert text in notes


@pytest.mark.req("ANA-05")
def test_the_index_of_a_pandas_parquet_file_is_a_column(tmp_path: Path) -> None:
    table = pd.DataFrame({"v": [1, 2]}, index=pd.DatetimeIndex(seconds(0, 1), name="time"))
    table.to_parquet(tmp_path / "a.parquet")
    assert analyse(tmp_path / "a.parquet", config("v"))["first_timestamp"] == T0_UTC


@pytest.mark.req("ANA-02")
def test_what_a_cdf_lacks_is_noted(tmp_path: Path) -> None:
    path = write_cdf(tmp_path / "a.cdf", seconds(0, 1, 2), {"short": np.array([1.0, FILL])})
    found = analyse(path, config("short"))
    assert (found["has_bad_data"], found["nan_gap_count"], found["incomplete"]) == (True, 0, True)
    assert "one record per time" in found["notes"][0]


@pytest.mark.req("ANA-02")
def test_a_file_is_only_partly_checked_if_none_of_the_columns_is_there(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "a.csv", seconds(0, 1), v=[1, 2])
    assert not analyse(path, config("v", "other name of v"))["incomplete"]
    assert analyse(path, config("other"))["incomplete"]
