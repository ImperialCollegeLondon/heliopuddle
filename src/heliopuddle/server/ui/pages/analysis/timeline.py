"""Where in a file's time range its records, gaps and bad values are (UI-18)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from heliopuddle.server.schemas import FileAnalysisRead
from heliopuddle.server.ui.shared.format import format_datetime, number, span

MERGE = 0.25
"""Marks closer than this many percent of the width are drawn as one."""
MIN_WIDTH = 0.4
"""The narrowest mark, in percent: a short gap in a long file must still be seen."""
TICKS = 5


@dataclass(frozen=True)
class Mark:
    """A stretch of a lane, in percent of the width."""

    left: float
    width: float
    title: str


@dataclass(frozen=True)
class Lane:
    """One row of the timeline: a kind of problem, or the records themselves."""

    kind: str
    label: str
    marks: list[Mark]
    note: str = ""
    unlisted: float | None = None
    """From where on, in percent, there are more than are listed; None if all are."""


@dataclass(frozen=True)
class Timeline:
    """The lanes of a file, and the times along the bottom."""

    lanes: list[Lane]
    ticks: list[tuple[float, str]]


def timeline(analysis: FileAnalysisRead) -> Timeline | None:
    """The timeline of a file, or None if it has no time range."""
    start, end = analysis.first_timestamp, analysis.last_timestamp
    if start is None or end is None or end <= start:
        return None
    lanes = [
        _lane("gap", "Records", analysis.gaps, analysis.gap_count, start, end),
        *_column_lanes("bad", "Bad data", analysis.nan_gaps, analysis.nan_gap_count, start, end),
        *_column_lanes(
            "lost", "Missing data", analysis.missing_data_gaps, analysis.missing_data_gap_count,
            start, end,
        ),
    ]  # fmt: skip
    return Timeline(lanes, _ticks(start, end))


def _column_lanes(
    kind: str,
    label: str,
    runs: list[dict[str, Any]] | None,
    total: int,
    start: datetime,
    end: datetime,
) -> list[Lane]:
    return [_lane(kind, label, runs, total, start, end)] if runs else []


def _lane(
    kind: str,
    label: str,
    runs: list[dict[str, Any]] | None,
    total: int,
    start: datetime,
    end: datetime,
) -> Lane:
    listed = runs or []
    note = f"first {number(len(listed))} of {number(total)}" if total > len(listed) else ""
    unlisted = None
    if note:
        ends = [when for run in listed if (when := parse_time(run.get("end_time"))) is not None]
        unlisted = round(100 * ((max(ends, default=start) - start) / (end - start)), 3)
    return Lane(kind, label, _marks(listed, start, end - start), note, unlisted)


def _marks(runs: Iterable[dict[str, Any]], start: datetime, length: timedelta) -> list[Mark]:
    """The runs as marks, in time order; those too close to tell apart become one."""
    found: list[tuple[datetime, datetime, str]] = []
    for run in runs:
        begin, stop = parse_time(run.get("start_time")), parse_time(run.get("end_time"))
        if begin is not None and stop is not None:
            found.append((begin, stop, str(run.get("column") or "")))
    found.sort()
    merged: list[tuple[float, float, datetime, datetime, set[str], int]] = []
    for begin, stop, column in found:
        left = 100 * ((begin - start) / length)
        right = max(100 * ((stop - start) / length), left + MIN_WIDTH)
        if merged and left - merged[-1][1] < MERGE:
            a, b, first, last, columns, count = merged[-1]
            merged[-1] = (a, max(b, right), first, max(last, stop), columns | {column}, count + 1)
        else:
            merged.append((left, right, begin, stop, {column}, 1))
    marks: list[Mark] = []
    for left, right, first, last, columns, count in merged:
        left = min(left, 100 - MIN_WIDTH)
        title = f"{format_datetime(first)} to {format_datetime(last)} UTC, {span(last - first)}"
        if names := ", ".join(sorted(columns - {""})):
            title = f"{names}: {title}"
        if count > 1:
            title += f" ({number(count)} close together)"
        marks.append(Mark(round(left, 3), round(min(right, 100) - left, 3), title))
    return marks


def _ticks(start: datetime, end: datetime) -> list[tuple[float, str]]:
    length = end - start
    form = "%H:%M:%S" if length < timedelta(minutes=10) else "%H:%M"
    if length > timedelta(days=4):
        form = "%Y-%m-%d"
    elif start.date() != end.date():
        form = "%m-%d " + form
    steps = [i / (TICKS - 1) for i in range(TICKS)]
    if length >= timedelta(seconds=40):
        return [(100 * step, (start + step * length).strftime(form)) for step in steps]
    # Whole seconds would show the same time twice, or cut the one between.
    places = 1 if length >= timedelta(seconds=4) else 3
    times = [start + step * length for step in steps]
    return [
        (100 * step, f"{at:{form}}.{at.microsecond // 10 ** (6 - places):0{places}d}")
        for step, at in zip(steps, times, strict=True)
    ]


def parse_time(value: Any) -> datetime | None:
    """A time as stored in the lists of an analysis: ISO text in UTC."""
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
