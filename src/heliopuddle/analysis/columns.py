"""Missing, bad and out-of-range values of one column (ANA-04)."""

from __future__ import annotations

import math
from datetime import timedelta
from typing import Any

import numpy as np
import pandas as pd

from heliopuddle.analysis.result import MAX_RANGES, ColumnResults
from heliopuddle.analysis.timing import iso
from heliopuddle.config.models import ColumnCheckConfig

LARGE_NEGATIVE_FILL_THRESHOLD = -1e29
"""Anything below is a fill value (the usual one of a CDF float is -1e31)."""


def check_column(
    results: ColumnResults,
    data: np.ndarray,
    check: ColumnCheckConfig,
    times: np.ndarray | None,
    *,
    sentinels: tuple[float | None, ...] = (),
    text_bad: np.ndarray | None = None,
    exact: bool = False,
) -> None:
    """Check one column and add what is found to ``results``.

    Args:
        results: gets the statistics and runs of this column.
        data: the values as floats, one record per row; missing ones are NaN.
        check: what to check for.
        times: nanosecond times, one per record; without them there are no runs, only counts.
        sentinels: numbers that stand for bad data, such as the fill value.
        text_bad: records whose text stands for bad data (they are NaN in ``data``).
        exact: the file holds whole numbers, so nothing was lost in storing them.
    """
    if text_bad is None:
        text_bad = np.zeros(len(data), dtype=bool)
    with np.errstate(invalid="ignore", over="ignore"):
        missing = np.isnan(data)
        missing[text_bad] = False
        bad = np.zeros(data.shape, dtype=bool)
        outside = np.zeros(data.shape, dtype=bool)
        if check.check_for_bad_data:
            bad = bad_values(data, sentinels, exact=exact)
            bad[text_bad] = True
            if check.expected_range is not None:
                low, high = check.expected_range
                outside = ~bad & ((data < low) | (data > high))
    stats = column_stats(data, check, missing, bad, outside)
    results.column_stats[check.column_name] = stats
    timed = times is not None and len(times) == len(data) > 0
    if times is not None and timed and bool((times[1:] < times[:-1]).any()):
        order = np.argsort(times, kind="stable")
        times, missing, bad, outside = times[order], missing[order], bad[order], outside[order]
    if check.check_for_bad_data:
        results.has_bad_data = bool(results.has_bad_data or stats["bad_data_count"])
        if times is not None and timed and stats["bad_data_count"]:
            runs, count = find_runs(missing | bad | outside)
            results.nan_gap_count += count
            results.nan_gaps += [_run(times, check.column_name, *r, True) for r in runs]
    if check.check_for_empty:
        results.has_missing_data = bool(results.has_missing_data or stats["null_count"])
        if times is not None and timed and stats["null_count"]:
            runs, count = find_runs(missing)
            results.missing_data_gap_count += count
            results.missing_data_gaps += [_run(times, check.column_name, *r, False) for r in runs]


def bad_values(
    data: np.ndarray, sentinels: tuple[float | None, ...], *, exact: bool = False
) -> np.ndarray:
    """A mask of the values that stand for "no measurement" rather than being one."""
    bad = data < LARGE_NEGATIVE_FILL_THRESHOLD
    for sentinel in sentinels:
        if sentinel is None or math.isnan(sentinel):
            continue
        bad |= data == sentinel
        single = np.float32(sentinel)
        if not exact and np.isfinite(single):
            # A value stored in single precision lost some digits.
            bad |= data.astype(np.float32) == single
    return bad


def column_stats(
    data: np.ndarray,
    check: ColumnCheckConfig,
    missing: np.ndarray,
    bad: np.ndarray,
    outside: np.ndarray,
) -> dict[str, int | float | None]:
    """Count the missing and bad values, and describe the others.

    Values out of range are bad data, but they are measurements: min, max and
    mean include them.
    """
    stats: dict[str, int | float | None] = {
        "null_count": int(missing.sum()) if check.check_for_empty else None,
        "total_count": int(data.size),
        "bad_data_count": int((bad | outside).sum()) if check.check_for_bad_data else None,
    }
    if check.check_for_bad_data and check.expected_range is not None:
        stats["out_of_range_count"] = int(outside.sum())
    valid = data[~bad & ~np.isnan(data)]
    if not len(valid):
        return stats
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


def find_runs(mask: np.ndarray) -> tuple[list[tuple[int, int]], int]:
    """The first and last record of the first runs of flagged records, and how many runs there are.

    A record with more than one value is flagged if any of them is.
    """
    if mask.ndim > 1:
        mask = mask.reshape(mask.shape[0], -1).any(axis=1)
    edges = np.diff(np.concatenate(([False], mask, [False])).astype(np.int8))
    starts, ends = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1) - 1
    first = zip(starts[:MAX_RANGES].tolist(), ends[:MAX_RANGES].tolist(), strict=True)
    return list(first), len(starts)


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
