"""Gaps between records, and how far apart records are (ANA-03)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

import numpy as np
import pandas as pd

from heliopuddle.analysis.result import MAX_RANGES, Timing

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def to_datetime64(timestamps: pd.Series | pd.DatetimeIndex) -> np.ndarray:
    """The timestamps as a naive (UTC) nanosecond array; missing ones are ``NaT``."""
    return pd.Series(timestamps).to_numpy(dtype="datetime64[ns]")


def iso(value: np.datetime64) -> str | None:
    """A time as ISO text (UTC, without an offset), or None for ``NaT``."""
    return None if np.isnat(value) else pd.Timestamp(value).isoformat()


def find_timing(
    timestamps: pd.Series | pd.DatetimeIndex | None, gap_threshold: timedelta, notes: list[str]
) -> Timing:
    """Compare every record's time with the one before.

    Records without a time are left out, and records out of order are sorted first.

    Args:
        timestamps: one per record.
        gap_threshold: a longer time between two records is a gap.
        notes: gets a line if records have no time or are out of order.
    """
    if timestamps is None:
        return Timing()
    times = to_datetime64(timestamps)
    unknown = int(np.isnat(times).sum())
    times = times[~np.isnat(times)]
    if len(times) == 0:
        return Timing()
    if unknown:
        notes.append(f"{unknown:,} of the {unknown + len(times):,} records have no time.")
    diffs = np.diff(times)
    if len(diffs) and diffs.min() < np.timedelta64(0, "ns"):
        notes.append("The records are not in time order; gaps were looked for after sorting.")
        times = np.sort(times)
        diffs = np.diff(times)
    timing = Timing(_datetime(times[0]), _datetime(times[-1]), has_gaps=False)
    if len(times) == 1:
        return timing
    at = np.flatnonzero(diffs > np.timedelta64(round(gap_threshold.total_seconds() * 1e9), "ns"))
    timing.gaps = [_gap(times, i) for i in at[:MAX_RANGES]]
    timing.gap_count = len(at)
    timing.has_gaps = len(at) > 0
    timing.total_gap_duration = _timedelta(diffs[at].sum())
    timing.total_time_without_gaps = _timedelta(times[-1] - times[0]) - timing.total_gap_duration
    deltas = pd.Series(diffs)
    timing.min_delta_between_timestamps = _timedelta(deltas.min())
    timing.max_delta_between_timestamps = _timedelta(deltas.max())
    timing.avg_delta_between_timestamps = _timedelta(deltas.mean())
    timing.median_delta_between_timestamps = _timedelta(deltas.median())
    return timing


def _gap(times: np.ndarray, i: int) -> dict[str, Any]:
    return {
        "start_time": iso(times[i]),
        "end_time": iso(times[i + 1]),
        "duration_seconds": pd.Timedelta(times[i + 1] - times[i]).total_seconds(),
    }


def _datetime(value: np.datetime64) -> datetime:
    microseconds = int(value.astype("datetime64[us]").astype("int64"))
    return _EPOCH + timedelta(microseconds=microseconds)


def _timedelta(value: Any) -> timedelta:
    return cast(pd.Timedelta, pd.Timedelta(value)).to_pytimedelta()
