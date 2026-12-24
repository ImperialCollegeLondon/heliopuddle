"""Open one CDF, CSV or Parquet file and analyse it (ANA-02..ANA-05)."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, cast

import cdflib
import numpy as np
import pandas as pd

from heliopuddle.analysis.columns import check_column
from heliopuddle.analysis.result import AnalysisResult
from heliopuddle.analysis.timing import find_timing
from heliopuddle.config.models import (
    ColumnCheckConfig,
    FileAnalysisConfig,
    FileAnalysisPatternConfig,
)

logger = logging.getLogger(__name__)

DATETIME_COLUMN_KEYWORDS = ("epoch", "time", "timestamp", "date")
MAX_NOTES = 50
MAX_ATTRIBUTE_VALUES = 200
MAX_ATTRIBUTE_LENGTH = 1000

Times = pd.Series | pd.DatetimeIndex | None


def analyse_file(local_path: str, path: str, config: FileAnalysisConfig) -> AnalysisResult:
    """Analyse one file.

    Args:
        local_path: where to read it.
        path: its path in the project, which decides its type and pattern.
        config: the project's ``file_analysis:`` settings.

    Raises:
        Exception: whatever the reader raises for content it cannot read.
        ValueError: the file is of a type that is not analysed.
    """
    pattern = config.pattern_for(path) or FileAnalysisPatternConfig(pattern="**")
    result = AnalysisResult()
    suffix = path.lower().rpartition(".")[2]
    if suffix == "cdf":
        times = _read_cdf(local_path, pattern, config, result)
    elif suffix in ("csv", "parquet"):
        times = _read_table(local_path, suffix == "parquet", pattern, config, result)
    else:
        raise ValueError(f"files of type .{suffix} are not analysed")
    expected = pattern.expected_interval
    threshold = (
        expected * 2
        if expected is not None
        else timedelta(seconds=config.default_gap_threshold_seconds)
    )
    result.timing = find_timing(times, threshold, result.notes)
    del result.notes[MAX_NOTES:]
    return result


def find_datetime_column(names: list[str], pattern: FileAnalysisPatternConfig) -> str | None:
    """The configured column in any case, else the first whose name looks like a time."""
    if pattern.datetime_column:
        wanted = pattern.datetime_column.lower()
        return next((n for n in names if n.lower() == wanted), None)
    return next((n for kw in DATETIME_COLUMN_KEYWORDS for n in names if kw in n.lower()), None)


def _datetime_column(
    names: list[str], pattern: FileAnalysisPatternConfig, result: AnalysisResult
) -> str | None:
    column = find_datetime_column(names, pattern)
    if column is None and pattern.datetime_column:
        result.notes.append(f"The time column {pattern.datetime_column!r} is not in the file.")
    return column


def _checks(
    names: list[str], pattern: FileAnalysisPatternConfig, result: AnalysisResult
) -> list[ColumnCheckConfig]:
    """The checks whose column is in the file; the others are noted."""
    absent = [c.column_name for c in pattern.columns_to_check if c.column_name not in names]
    if absent:
        result.notes.append(f"Not in the file, so not checked: {', '.join(absent)}.")
    return [c for c in pattern.columns_to_check if c.column_name in names]


def _failed(result: AnalysisResult, what: str, error: Exception) -> None:
    """A column that cannot be read must not lose the rest of the analysis."""
    if isinstance(error, MemoryError):
        raise error
    logger.debug("%s could not be read", what, exc_info=error)
    result.notes.append(f"{what} could not be read ({type(error).__name__}).")


# --- CDF ----------------------------------------------------------------------------


def _read_cdf(
    local_path: str,
    pattern: FileAnalysisPatternConfig,
    config: FileAnalysisConfig,
    result: AnalysisResult,
) -> Times:
    with cdflib.CDF(local_path) as cdf:
        names = list(cdf.cdf_info().zVariables)
        times = _cdf_times(cdf, names, _datetime_column(names, pattern, result), result)
        for check in _checks(names, pattern, result):
            name = check.column_name
            try:
                data = cdf.varget(name)
                if data is None:
                    continue
                fill = _float_or_none(cdf.varattsget(name).get("FILLVAL"))
                values = np.asarray(data, dtype=float)
                sentinels = (config.nan_sentinel, fill)
                check_column(result.columns, values, check, times, sentinels=sentinels)
                del data, values
            except Exception as error:
                _failed(result, f"Column {name!r}", error)
        if pattern.cdf_attributes_to_index:
            result.cdf_attributes = _cdf_attributes(cdf, pattern.cdf_attributes_to_index, result)
    return times


def _cdf_times(
    cdf: cdflib.CDF, names: list[str], column: str | None, result: AnalysisResult
) -> Times:
    """Set the record count and return the times, one per record (a fill value is ``NaT``)."""
    if column is not None:
        try:
            epochs = cdf.varget(column)
            if epochs is None or len(epochs) == 0:
                result.record_count = 0
                return None
            times = pd.to_datetime(cdflib.cdfepoch.to_datetime(cast(Any, epochs)), utc=True)
            result.record_count = len(times)
            return times
        except Exception as error:
            _failed(result, f"The time column {column!r}", error)
    # Without times, the CDF itself says how many records it has.
    for name in names:
        try:
            info = cdf.varinq(name)
        except Exception:
            logger.debug("CDF variable %s has no description", name, exc_info=True)
            continue
        if info.Rec_Vary:
            result.record_count = int(info.Last_Rec) + 1
            break
    return None


def _cdf_attributes(
    cdf: cdflib.CDF, wanted: list[str], result: AnalysisResult
) -> dict[str, Any] | None:
    try:
        attributes = cdf.globalattsget()
    except Exception as error:
        _failed(result, "The global attributes", error)
        return None
    found: dict[str, Any] = {}
    for name in wanted:
        if name in attributes:
            value = attributes[name]
            found[name] = (
                [_json_value(v) for v in value[:MAX_ATTRIBUTE_VALUES]]
                if isinstance(value, list)
                else _json_value(value)
            )
    return found


def _json_value(value: Any) -> str | int | float | bool | None:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float) and np.isfinite(value):
        return float(value)
    return str(value).replace("\x00", "")[:MAX_ATTRIBUTE_LENGTH]


def _float_or_none(value: Any) -> float | None:
    try:
        return float(np.asarray(value).ravel()[0])
    except (TypeError, ValueError, IndexError):
        return None


# --- CSV and Parquet -----------------------------------------------------------------


def _read_table(
    local_path: str,
    parquet: bool,
    pattern: FileAnalysisPatternConfig,
    config: FileAnalysisConfig,
    result: AnalysisResult,
) -> Times:
    try:
        table = pd.read_parquet(local_path) if parquet else pd.read_csv(local_path)
    except pd.errors.EmptyDataError:
        result.record_count = 0
        return None
    names = [str(name) for name in table.columns]
    table.columns = pd.Index(names)
    result.record_count = len(table)
    time_column = _datetime_column(names, pattern, result)
    times = _table_times(table, time_column, result) if time_column else None
    for check in _checks(names, pattern, result):
        name = check.column_name
        try:
            column = cast(pd.Series, table[name])
            if name == time_column and times is not None and not _is_number(column):
                column = times.astype("int64").where(times.notna())
            bad = _bad_texts(column, check)
            values = _numbers(column.where(~bad))
            check_column(
                result.columns, values, check, times,
                sentinels=(config.nan_sentinel,), text_bad=bad,
            )  # fmt: skip
        except Exception as error:
            _failed(result, f"Column {name!r}", error)
    return times


def _is_number(column: pd.Series) -> bool:
    return pd.api.types.is_numeric_dtype(column.dtype)


def _bad_texts(column: pd.Series, check: ColumnCheckConfig) -> np.ndarray:
    """The records whose text stands for bad data. Looked for before reading them as numbers."""
    if not check.check_for_bad_data or not check.match_as_bad_data:
        return np.zeros(len(column), dtype=bool)
    return column.astype(str).str.strip().isin(check.match_as_bad_data).to_numpy(dtype=bool)


def _numbers(column: pd.Series) -> np.ndarray:
    """The values as floats; what is no number is missing, except in a column of texts."""
    numbers = cast(pd.Series, pd.to_numeric(column, errors="coerce"))
    values = numbers.to_numpy(dtype=float, na_value=np.nan)
    present = column.notna().to_numpy()
    if present.any() and np.isnan(values).all():
        # Texts, such as a status: only an empty one is missing.
        return np.where(present, np.inf, np.nan)
    return values


def _table_times(table: pd.DataFrame, column: str, result: AnalysisResult) -> pd.Series | None:
    """The times, one per record: ``NaT`` where there is none, so that rows still line up."""
    values = table[column].reset_index(drop=True)
    times: pd.Series | None = None
    if column.lower() == "epoch":
        try:  # the number format of CDF files
            converted = cdflib.cdfepoch.to_datetime(values.to_numpy())
            times = pd.Series(pd.to_datetime(converted, utc=True))
        except Exception:
            logger.debug("%s holds no CDF epochs", column, exc_info=True)
    try:
        if times is None:
            times = pd.to_datetime(values, utc=True, errors="coerce")
    except Exception as error:
        _failed(result, f"The time column {column!r}", error)
        return None
    if times.notna().any():
        return times
    if len(times):
        result.notes.append(f"The time column {column!r} holds no times.")
    return None
