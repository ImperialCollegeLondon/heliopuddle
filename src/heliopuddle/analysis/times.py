"""Read the time of each record, however it is written (ANA-03, ANA-05).

Every function returns nanosecond times in UTC, one per record, with ``NaT``
where there is no time or one outside the years 1678 to 2261.
"""

from __future__ import annotations

import re
import warnings
from typing import Any, cast

import cdflib
import numpy as np
import pandas as pd

from heliopuddle.analysis.result import AnalysisResult

CDF_EPOCH, CDF_EPOCH16, CDF_TT2000 = 31, 32, 33
CDF_TIME_TYPES = (CDF_EPOCH, CDF_EPOCH16, CDF_TT2000)

_YEAR_0_TO_1970_S = 62_167_219_200
_FIRST, _LAST = np.datetime64("1678-01-01", "s"), np.datetime64("2262-01-01", "s")
_MAX_S = 9.2e9
"""Seconds from 1970 that nanosecond times can hold."""
_DAY_OR_MONTH_FIRST = re.compile(r"\s*\d{1,2}[/.-]\d{1,2}[/.-]\d{4}")
_UNIX_UNITS = ((1e8, 1e11, 1, "seconds"), (1e11, 2e13, 1e3, "milliseconds"),
               (1e14, 1e17, 1e6, "microseconds"))  # fmt: skip


def cdf_times(values: np.ndarray, data_type: int) -> np.ndarray:
    """The times of a CDF variable of one of the ``CDF_TIME_TYPES``."""
    if data_type == CDF_TT2000:
        found = np.asarray(cdflib.cdfepoch.to_datetime(cast(Any, values)))
        return found.astype("datetime64[ns]")
    if data_type == CDF_EPOCH16:
        return _from_seconds(np.real(values) - _YEAR_0_TO_1970_S, np.imag(values) / 1e3)
    seconds = np.floor(values / 1e3)
    return _from_seconds(seconds - _YEAR_0_TO_1970_S, (values - seconds * 1e3) * 1e6)


def _from_seconds(seconds: np.ndarray, nanoseconds: np.ndarray | float = 0.0) -> np.ndarray:
    known = np.isfinite(seconds) & np.isfinite(nanoseconds) & (np.abs(seconds) < _MAX_S)
    whole = np.where(known, seconds, 0).astype("int64") * 1_000_000_000
    found = whole + np.round(np.where(known, nanoseconds, 0)).astype("int64")
    times = found.astype("datetime64[ns]")
    times[~known] = np.datetime64("NaT", "ns")
    return times


def number_times(values: np.ndarray, name: str, result: AnalysisResult) -> np.ndarray | None:
    """The times that plain numbers stand for, judged by their size; None if it is not known.

    Args:
        values: numbers; a missing one is NaN.
        name: the column. From 1e17 on, a number is a CDF time (TT2000) only if
            the name says so: it could be nanoseconds since 1970 just as well.
        result: gets a note that says how the numbers were read.
    """
    known = np.isfinite(values.astype(float)) & (np.abs(values.astype(float)) < 9.2e18)
    if not known.any():
        return None
    size = float(np.median(np.abs(values[known].astype(float))))
    if size >= 1e17 and any(word in name.lower() for word in ("epoch", "tt2000")):
        times = np.full(len(values), np.datetime64("NaT", "ns"), dtype="datetime64[ns]")
        times[known] = cdf_times(values[known].astype("int64"), CDF_TT2000)
        return times
    if 6e13 <= size < 7e13:
        result.notes.append(f"The numbers in {name!r} were read as CDF_EPOCH times.")
        return cdf_times(np.where(known, values, np.nan).astype(float), CDF_EPOCH)
    for low, high, per_second, unit in _UNIX_UNITS:
        if low <= size < high:
            result.notes.append(f"The numbers in {name!r} were read as {unit} since 1970.")
            number = np.where(known, values, np.nan).astype(float)
            whole = np.floor(number / per_second)
            return _from_seconds(whole, (number - whole * per_second) * (1e9 / per_second))
    result.not_checked(f"The time column {name!r} holds numbers of an unknown kind.")
    return None


def text_times(values: pd.Series, name: str, result: AnalysisResult) -> np.ndarray:
    """The times written as text: ISO 8601 with or without a fraction, else what pandas reads."""
    present = int(values.notna().sum())
    found = pd.to_datetime(values, utc=True, errors="coerce", format="ISO8601")
    if int(found.notna().sum()) < present:
        texts = values.astype("str").where(values.notna())
        day_or_month_first = bool(texts.str.match(_DAY_OR_MONTH_FIRST).fillna(False).any())
        others = [_guess(texts, day_first=False)]
        if day_or_month_first:
            others.append(_guess(texts, day_first=True))
        best = max(others, key=lambda times: int(times.notna().sum()))
        if int(best.notna().sum()) > int(found.notna().sum()):
            found = best
            if day_or_month_first:
                order = "day" if best is others[-1] else "month"
                result.not_checked(
                    f"The dates in {name!r} were read with the {order} first; use YYYY-MM-DD."
                )
    return in_range(found)


def _guess(texts: pd.Series, *, day_first: bool) -> pd.Series:
    with warnings.catch_warnings():  # that it has to guess is why this is called
        warnings.simplefilter("ignore", UserWarning)
        found = pd.to_datetime(texts, utc=True, errors="coerce", dayfirst=day_first)
    return cast(pd.Series, found)


def in_range(times: pd.Series) -> np.ndarray:
    """A column of times as UTC nanoseconds; what they cannot hold becomes ``NaT``."""
    if times.dt.tz is not None:
        times = times.dt.tz_convert("UTC").dt.tz_localize(None)
    found = times.to_numpy(copy=True)
    with np.errstate(invalid="ignore"):
        found[(found < _FIRST) | (found >= _LAST)] = np.datetime64("NaT", "ns")
    return found.astype("datetime64[ns]")
