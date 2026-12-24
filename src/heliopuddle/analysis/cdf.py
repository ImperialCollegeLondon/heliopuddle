"""Read a CDF file for its analysis (ANA-02..ANA-05)."""

from __future__ import annotations

import logging
from typing import Any

import cdflib
import numpy as np
import pandas as pd

from heliopuddle.analysis.columns import check_column
from heliopuddle.analysis.result import AnalysisResult
from heliopuddle.analysis.select import checks_to_do, could_not_read, datetime_column
from heliopuddle.analysis.times import CDF_TIME_TYPES, cdf_times, number_times, text_times
from heliopuddle.config.models import ColumnCheckConfig, FileAnalysisPatternConfig

logger = logging.getLogger(__name__)

MAX_ATTRIBUTE_VALUES = 200
MAX_ATTRIBUTE_LENGTH = 1000


def read_cdf(
    local_path: str, pattern: FileAnalysisPatternConfig, sentinel: float, result: AnalysisResult
) -> np.ndarray | None:
    """Fill in ``result`` and return the time of each record, or None if there are none."""
    with cdflib.CDF(local_path) as cdf:
        about = _variables(cdf)
        result.record_count = max((v.Last_Rec + 1 for v in about.values() if v.Rec_Vary), default=0)
        timed = [name for name, v in about.items() if v.Data_Type in CDF_TIME_TYPES]
        names = timed + [name for name in about if name not in timed]
        # A variable of a time type goes before one that is only called something like it.
        column = datetime_column(timed, pattern, AnalysisResult()) if timed else None
        column = column or datetime_column(names, pattern, result)
        times = _times(cdf, column, about[column].Data_Type, result) if column else None
        if times is not None:
            result.record_count = len(times)
        for check in checks_to_do(names, pattern, result):
            try:
                _check(cdf, check, sentinel, times, result)
            except Exception as error:
                could_not_read(result, f"Column {check.column_name!r}", error)
        if pattern.cdf_attributes_to_index:
            result.cdf_attributes = _attributes(cdf, pattern.cdf_attributes_to_index, result)
    return times


def _variables(cdf: cdflib.CDF) -> dict[str, Any]:
    info = cdf.cdf_info()
    found = {}
    for name in [*info.zVariables, *info.rVariables]:
        try:
            found[name] = cdf.varinq(name)
        except Exception:
            logger.debug("CDF variable %s has no description", name, exc_info=True)
    return found


def _times(
    cdf: cdflib.CDF, column: str, data_type: int, result: AnalysisResult
) -> np.ndarray | None:
    try:
        values = cdf.varget(column)
        if values is None or len(values) == 0:
            return None
        values = np.asarray(values)
        if data_type in CDF_TIME_TYPES:
            times: np.ndarray | None = cdf_times(values, data_type)
        elif np.issubdtype(values.dtype, np.number):
            times = number_times(values, column, result)
        else:
            times = text_times(pd.Series(values), column, result)
    except Exception as error:
        could_not_read(result, f"The time column {column!r}", error)
        return None
    if times is not None and np.isnat(times).all():
        result.not_checked(f"The time column {column!r} holds no times.")
        return None
    return times


def _check(
    cdf: cdflib.CDF,
    check: ColumnCheckConfig,
    sentinel: float,
    times: np.ndarray | None,
    result: AnalysisResult,
) -> None:
    name = check.column_name
    data = cdf.varget(name)
    if data is None or np.size(data) == 0:
        result.not_checked(f"Column {name!r} has no records.")
        return
    data = np.asarray(data)
    if times is not None and data.shape[:1] != times.shape:
        result.not_checked(
            f"Column {name!r} does not have one record per time ({len(times):,}), so its bad and "
            "missing values are counted, but not when they are."
        )
        times = None
    fill = _float_or_none(cdf.varattsget(name).get("FILLVAL"))
    check_column(
        result.columns,
        np.asarray(data, dtype=float),
        check,
        times,
        sentinels=(sentinel, fill),
        exact=not np.issubdtype(data.dtype, np.floating),
    )


def _attributes(
    cdf: cdflib.CDF, wanted: list[str], result: AnalysisResult
) -> dict[str, Any] | None:
    try:
        attributes = cdf.globalattsget()
    except Exception as error:
        could_not_read(result, "The global attributes", error)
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
