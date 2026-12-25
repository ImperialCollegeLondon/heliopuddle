"""Read a CSV or Parquet file for its analysis: only the columns it needs (ANA-02..ANA-05)."""

from __future__ import annotations

import re
import warnings
from typing import Any, cast

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from heliopuddle.analysis.columns import check_column
from heliopuddle.analysis.result import AnalysisResult
from heliopuddle.analysis.select import checks_to_do, could_not_read, datetime_column
from heliopuddle.analysis.times import in_range, number_times, text_times
from heliopuddle.config.models import ColumnCheckConfig, FileAnalysisPatternConfig

compute: Any = pc  # its functions are made at run time: a type checker does not know them

EMPTY_TEXTS = frozenset(
    ("", "#N/A", "N/A", "NA", "<NA>", "NULL", "null", "None", "NaN", "nan", "-NaN", "-nan", "n/a")
)
"""CSV texts that stand for a missing value, unless ``match_as_bad_data`` lists them."""
_LOOKS_LIKE_DATA = re.compile(r"[-+]?\d+(\.\d+)?([eE][-+]?\d+)?|\d{4}-\d\d-\d\d.*")


def read_csv(
    local_path: str, pattern: FileAnalysisPatternConfig, sentinel: float, result: AnalysisResult
) -> np.ndarray | None:
    """Fill in ``result`` and return the time of each record, or None if there are none."""
    try:
        head = pd.read_csv(local_path, nrows=0, index_col=False)
    except pd.errors.EmptyDataError:
        result.record_count = 0
        return None
    names = [str(name) for name in head.columns]
    if any(_LOOKS_LIKE_DATA.fullmatch(name) for name in names):
        result.not_checked("The first line looks like data; it was read as the column names.")
    time_column, checks = datetime_column(names, pattern, result), checks_to_do(
        names, pattern, result
    )  # fmt: skip
    needed = {c.column_name for c in checks} | ({time_column} if time_column else set())
    empty = {name: sorted(EMPTY_TEXTS) for name in needed}
    for check in checks:
        if check.check_for_bad_data:
            empty[check.column_name] = sorted(EMPTY_TEXTS - set(check.match_as_bad_data))
    with warnings.catch_warnings():
        # Rows with more fields than the header: too many are cut off, not shifted.
        warnings.simplefilter("ignore", pd.errors.ParserWarning)
        warnings.simplefilter("ignore", pd.errors.DtypeWarning)
        table = pd.read_csv(
            local_path,
            index_col=False,
            usecols=[names.index(name) for name in needed] or [0],
            na_values=empty,
            keep_default_na=False,
        )
    result.record_count = len(table)

    def column(name: str) -> pd.Series:
        return cast(pd.Series, table[name])

    return _analyse(column, time_column, checks, sentinel, result)


def read_parquet(
    local_path: str, pattern: FileAnalysisPatternConfig, sentinel: float, result: AnalysisResult
) -> np.ndarray | None:
    """Fill in ``result`` and return the time of each record, or None if there are none."""
    with pq.ParquetFile(local_path) as file:
        every = file.schema_arrow.names
        names = [name for name in every if every.count(name) == 1]
        if len(names) < len(every):
            twice = sorted(set(every) - set(names))
            result.not_checked(f"There is more than one column called {', '.join(twice)}.")
        result.record_count = file.metadata.num_rows

        def column(name: str) -> pd.Series | np.ndarray:
            values = file.read(columns=[name]).column(0)
            return _arrow_column(values, values.type)

        time_column = datetime_column(names, pattern, result)
        checks = checks_to_do(names, pattern, result)
        return _analyse(column, time_column, checks, sentinel, result)


def _arrow_column(values: pa.ChunkedArray, kind: pa.DataType) -> pd.Series | np.ndarray:
    """A Parquet column for pandas; one of lists of equal length as one row per record.

    Raises:
        TypeError: it holds something else that is nested.
    """
    if pa.types.is_dictionary(kind):
        values, kind = pc.cast(values, kind.value_type), kind.value_type
    if pa.types.is_decimal(kind):
        values = pc.cast(values, pa.float64())
    if not pa.types.is_nested(kind):
        return values.to_pandas()
    is_list = (pa.types.is_list, pa.types.is_large_list, pa.types.is_fixed_size_list)
    lengths = (
        compute.unique(compute.drop_null(compute.list_value_length(values)))
        if any(check(kind) for check in is_list)
        else []
    )
    if len(lengths) != 1 or pa.types.is_nested(kind.value_type):
        raise TypeError("nested values, or lists of different lengths")
    rows = np.full((len(values), lengths[0].as_py()), np.nan)
    inner = pc.cast(compute.list_flatten(compute.drop_null(values)), pa.float64())
    present = np.asarray(compute.is_valid(values)).astype(bool)
    rows[present] = np.asarray(inner, dtype=float).reshape(-1, rows.shape[1])
    return rows


def _analyse(
    column: Any,
    time_column: str | None,
    checks: list[ColumnCheckConfig],
    sentinel: float,
    result: AnalysisResult,
) -> np.ndarray | None:
    """Read the times, then check one column after the other; ``column(name)`` loads one."""
    times = _times(column, time_column, result) if time_column else None
    for check in checks:
        name = check.column_name
        try:
            _check(column(name), check, sentinel, times, result)
        except Exception as error:
            could_not_read(result, f"Column {name!r}", error)
    return times


def _times(column: Any, name: str, result: AnalysisResult) -> np.ndarray | None:
    try:
        values = column(name)
        if len(values) == 0:
            return None
        if isinstance(values, np.ndarray):
            raise TypeError("a list is no time")
        if pd.api.types.is_datetime64_any_dtype(values.dtype):
            times: np.ndarray | None = in_range(values)
        elif pd.api.types.is_numeric_dtype(values.dtype):
            times = number_times(values.to_numpy(), name, result) if values.notna().any() else None
        else:
            times = text_times(values, name, result)
    except Exception as error:
        could_not_read(result, f"The time column {name!r}", error)
        return None
    if times is None or np.isnat(times).all():
        result.not_checked(f"The time column {name!r} holds no times.")
        return None
    return times


def _check(
    values: pd.Series | np.ndarray,
    check: ColumnCheckConfig,
    sentinel: float,
    times: np.ndarray | None,
    result: AnalysisResult,
) -> None:
    texts, sentinels = _bad_texts(check, sentinel)
    if isinstance(values, np.ndarray):
        check_column(result.columns, values, check, times, sentinels=sentinels)
        return
    if pd.api.types.is_datetime64_any_dtype(values.dtype):
        values = _nanoseconds(values)
    elif pd.api.types.is_timedelta64_dtype(values.dtype):
        values = values.dt.total_seconds()
    values = cast(pd.Series, values)
    bad = None
    if not pd.api.types.is_numeric_dtype(values.dtype):
        bad = values.astype("str").str.strip().isin(texts).to_numpy(dtype=bool)
        values = cast(pd.Series, values.where(~bad))
    numbers = _numbers(values, check, result)
    if np.isposinf(numbers).any() and not np.isfinite(numbers).any():  # texts have no range
        check = check.model_copy(update={"expected_range": None})
    exact = pd.api.types.is_integer_dtype(values.dtype)
    check_column(
        result.columns, numbers, check, times, sentinels=sentinels, text_bad=bad, exact=exact
    )


def _bad_texts(
    check: ColumnCheckConfig, sentinel: float
) -> tuple[list[str], tuple[float | None, ...]]:
    """``match_as_bad_data`` as texts, and those that are numbers also as numbers."""
    numbers: list[float | None] = [sentinel]
    for text in check.match_as_bad_data:
        try:
            numbers.append(float(text))
        except ValueError:
            continue
    return check.match_as_bad_data, tuple(numbers)


def _nanoseconds(values: pd.Series) -> pd.Series:
    """Times as nanoseconds since 1970, whatever unit the file has; missing ones stay missing."""
    times = in_range(values)
    numbers = times.astype("int64").astype(float)
    numbers[np.isnat(times)] = np.nan
    return pd.Series(numbers)


def _numbers(values: pd.Series, check: ColumnCheckConfig, result: AnalysisResult) -> np.ndarray:
    """The values as floats; what is no number is missing, except in a column without any."""
    found = cast(pd.Series, pd.to_numeric(values, errors="coerce"))
    numbers = found.to_numpy(dtype=float, na_value=np.nan)
    present = values.notna().to_numpy()
    if not present.any() or not np.isnan(numbers).all():
        return numbers
    # A look at a few is enough to tell: reading every text as a time is slow.
    some = cast(pd.Series, values[values.notna()]).head(20)
    if not np.isnat(text_times(some, check.column_name, AnalysisResult())).any():
        as_times = text_times(values, check.column_name, AnalysisResult())
        return np.where(np.isnat(as_times), np.nan, as_times.astype("int64").astype(float))
    note = (
        f"Column {check.column_name!r} holds text: only empty values and those that "
        "match_as_bad_data lists were looked for."
    )
    (result.not_checked if check.expected_range is not None else result.notes.append)(note)
    return np.where(present, np.inf, np.nan)
