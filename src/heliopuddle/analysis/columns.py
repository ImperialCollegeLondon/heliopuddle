"""Missing, bad and out-of-range values of one column (ANA-04)."""

from __future__ import annotations

import math
from datetime import timedelta
from typing import Any

import numpy as np
import pandas as pd

from heliopuddle.analysis.result import MAX_RANGES, ColumnResults
from heliopuddle.analysis.timing import iso, to_datetime64
from heliopuddle.config.models import ColumnCheckConfig

LARGE_NEGATIVE_FILL_THRESHOLD = -1e29
"""Anything below is a fill value (the usual one of a CDF float is -1e31)."""


def check_column(
    results: ColumnResults,
    data: np.ndarray,
    check: ColumnCheckConfig,
    timestamps: pd.Series | pd.DatetimeIndex | None,
    *,
    sentinels: tuple[float | None, ...] = (),
    text_bad: np.ndarray | None = None,
) -> None:
    """Check one column and add what is found to ``results``.

    Args:
        results: gets the statistics and runs of this column.
        data: the values as floats, one record per row; missing ones are NaN.
        check: what to check for.
        timestamps: one per record; without them there are no runs, only counts.
        sentinels: numbers that stand for bad data, such as the fill value.
        text_bad: records whose text stands for bad data (they are NaN in ``data``).
    """
    if text_bad is None:
        text_bad = np.zeros(len(data), dtype=bool)
    with np.errstate(invalid="ignore"):
        missing = np.isnan(data)
        missing[text_bad] = False
        bad = np.zeros(data.shape, dtype=bool)
        if check.check_for_bad_data:
            bad = bad_values(data, sentinels)
            bad[text_bad] = True
    stats = column_stats(data, check, missing, bad)
    results.column_stats[check.column_name] = stats
    times = to_datetime64(timestamps) if timestamps is not None else np.empty(0)
    timed = len(times) == len(data) > 0
    if check.check_for_bad_data and stats["bad_data_count"]:
        results.has_bad_data = True
        if timed:
            runs = find_runs(missing | bad)
            results.nan_gap_count += len(runs)
            room = MAX_RANGES - len(results.nan_gaps)
            results.nan_gaps += [_run(times, check.column_name, *r, True) for r in runs[:room]]
    if check.check_for_empty and stats["null_count"]:
        results.has_missing_data = True
        if timed:
            runs = find_runs(missing)
            results.missing_data_gap_count += len(runs)
            room = MAX_RANGES - len(results.missing_data_gaps)
            results.missing_data_gaps += [
                _run(times, check.column_name, *r, False) for r in runs[:room]
            ]


def bad_values(data: np.ndarray, sentinels: tuple[float | None, ...]) -> np.ndarray:
    """A mask of the values that stand for "no measurement" rather than being one."""
    bad = data < LARGE_NEGATIVE_FILL_THRESHOLD
    for sentinel in sentinels:
        if sentinel is None or math.isnan(sentinel):
            continue
        if sentinel == 0:
            bad |= data == 0
        else:
            # Not ``==``: a value stored as float32 lost some digits of it.
            bad |= np.abs(data - sentinel) / abs(sentinel) < 1e-3
    return bad


def column_stats(
    data: np.ndarray, check: ColumnCheckConfig, missing: np.ndarray, bad: np.ndarray
) -> dict[str, int | float | None]:
    """Count the missing and bad values, and describe the others."""
    stats: dict[str, int | float | None] = {
        "null_count": int(missing.sum()),
        "total_count": int(data.size),
        "bad_data_count": int(bad.sum()),
    }
    valid = data[~bad & ~np.isnan(data)]
    if not len(valid):
        return stats
    if check.expected_range is not None:
        low, high = check.expected_range
        outside = int(((valid < low) | (valid > high)).sum())
        stats["out_of_range_count"] = outside
        stats["bad_data_count"] = int(bad.sum()) + outside
    with np.errstate(invalid="ignore", over="ignore"):
        stats |= {
            "min": _finite(np.min(valid)),
            "max": _finite(np.max(valid)),
            "mean": _finite(np.mean(valid)),
        }
    return stats


def _finite(value: Any) -> float | None:
    """The number, or None for an infinite one, which JSON cannot hold."""
    return float(value) if np.isfinite(value) else None


def find_runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """The first and last record of every run of flagged records.

    A record with more than one value is flagged if any of them is.
    """
    if mask.ndim > 1:
        mask = mask.reshape(mask.shape[0], -1).any(axis=1)
    edges = np.diff(np.concatenate(([False], mask, [False])).astype(np.int8))
    starts, ends = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1) - 1
    return list(zip(starts.tolist(), ends.tolist(), strict=True))


def _run(
    times: np.ndarray, column: str, start: int, end: int, with_duration: bool
) -> dict[str, Any]:
    run: dict[str, Any] = {
        "column": column,
        "start_time": iso(times[start]),
        "end_time": iso(times[end]),
        "count": end - start + 1,
    }
    if with_duration:
        known = run["start_time"] is not None and run["end_time"] is not None
        lasted = pd.Timedelta(times[end] - times[start]) if known else timedelta(0)
        run["duration_seconds"] = lasted.total_seconds()
    return run
