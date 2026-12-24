"""What the analysis page and a file's analysis card show, in words and numbers (UI-18)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from heliopuddle.server.schemas import (
    AnalysisGroup,
    AnalysisStatus,
    FileAnalysisRead,
    ProjectAnalysis,
)
from heliopuddle.server.ui.pages.analysis.timeline import parse_time, timeline
from heliopuddle.server.ui.shared.format import number, relative_time, span

ACTIVE_REFRESH_S = 5
IDLE_REFRESH_S = 15
MAX_ROWS = 100
"""Gaps listed on the page; the API has more."""


# --- one file -------------------------------------------------------------------------


def file_view(found: FileAnalysisRead) -> dict[str, Any]:
    """Everything the analysis card of a file shows."""
    return {
        "a": found,
        "tiles": _tiles(found),
        "timeline": timeline(found),
        "columns": _columns(found),
        "gaps": _rows(found.gaps),
        "nan_gaps": _rows(found.nan_gaps),
        "missing": _rows(found.missing_data_gaps),
        "attributes": {
            name: ", ".join(map(str, value)) if isinstance(value, list) else value
            for name, value in (found.cdf_attributes or {}).items()
        },
    }


def _tiles(found: FileAnalysisRead) -> list[tuple[str, str, str]]:
    """``(label, value, note)`` of each figure that the file has."""
    tiles = [("Records", number(found.record_count) or "—", "")]
    if found.first_timestamp and found.last_timestamp:
        whole = found.last_timestamp - found.first_timestamp
        tiles.append(("Time span", span(whole), "first to last record"))
        if whole and found.total_time_without_gaps is not None:
            share = 100 * (found.total_time_without_gaps / whole)
            lost = found.total_gap_duration or timedelta()
            note = f"{span(lost)} in gaps" if lost else "no gaps"
            tiles.append(("Covered", _percent(share), note))
    if found.median_delta_between_timestamps is not None:
        low, high = found.min_delta_between_timestamps, found.max_delta_between_timestamps
        note = ""
        if low is not None and high is not None:
            note = "the same throughout" if low == high else f"{span(low)} to {span(high)}"
        tiles.append(("Typical interval", span(found.median_delta_between_timestamps), note))
    return tiles


def _percent(value: float) -> str:
    """A share that never rounds a small problem away: 99.99… is not 100%."""
    if 99.9 < value < 100:
        return ">99.9%"
    if 0 < value < 0.1:
        return "<0.1%"
    return f"{value:.1f}".removesuffix(".0") + "%"


def _columns(found: FileAnalysisRead) -> list[dict[str, Any]]:
    rows = []
    for name, stats in (found.column_stats or {}).items():
        total = stats.get("total_count") or 0
        lost, bad = stats.get("null_count") or 0, stats.get("bad_data_count") or 0
        rows.append(
            {
                "name": name,
                "total": total,
                "lost": lost,
                "bad": bad,
                "checked": {
                    "lost": stats.get("null_count") is not None,
                    "bad": stats.get("bad_data_count") is not None,
                },
                "outside": stats.get("out_of_range_count") or 0,
                "lost_share": 100 * lost / total if total else 0,
                "bad_share": 100 * bad / total if total else 0,
                "lost_text": _percent(100 * lost / total) if total else "",
                "bad_text": _percent(100 * bad / total) if total else "",
                "figures": [
                    (_figure(stats.get(key)), stats.get(key)) for key in ("min", "mean", "max")
                ],
            }
        )
    return rows


def _figure(value: Any) -> str:
    """A number short enough for the table; its title has all of it."""
    if value is None:
        return "—"
    return f"{value:.5g}" if abs(value) < 1e-4 or abs(value) >= 1e7 else f"{value:,.6g}"


def _rows(runs: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [
        {
            "column": run.get("column"),
            "start": parse_time(run.get("start_time")),
            "end": parse_time(run.get("end_time")),
            "seconds": run.get("duration_seconds"),
            "span": span(timedelta(seconds=run["duration_seconds"]))
            if run.get("duration_seconds") is not None
            else "",
            "count": run.get("count"),
        }
        for run in (runs or [])[:MAX_ROWS]
    ]


# --- the project ------------------------------------------------------------------------


def status_view(status: AnalysisStatus) -> dict[str, Any]:
    """What the status card shows: a pill, a sentence, counts and a bar."""
    tone, label = _pill(status)
    current = status.counts if status.started_at else status.last and status.last.counts
    counts = [(number(current.analysed), "analysed")] if current else []
    if current:
        for value, what in (
            (current.with_issues, "with issues"),
            (current.failed, "could not be analysed"),
            (current.skipped, "left for the next run"),
        ):
            if value:
                counts.append((number(value), what))
    active = status.state in ("running", "waiting")
    return {
        "status": status,
        "tone": tone,
        "label": label,
        "sentence": _sentence(status),
        "counts": counts,
        "active": active,
        "refresh": ACTIVE_REFRESH_S if active else IDLE_REFRESH_S,
    }


def _pill(status: AnalysisStatus) -> tuple[str, str]:
    percent = "" if status.percent is None else f" {status.percent}%"
    return {
        "running": ("pending", f"analysing{percent}"),
        "waiting": ("pending", f"analysing{percent}"),
        "retrying": ("unknown", "retrying"),
        "stalled": ("unknown", "stopped"),
        "failed": ("missing", "failed"),
        "never": ("none", "not started"),
        "finished": ("unknown", "some left")
        if status.last and status.last.counts.skipped
        else ("available", "up to date"),
    }[status.state]


def _sentence(status: AnalysisStatus) -> str:
    if status.state == "finished" and status.last is not None:
        last = status.last
        runs = "1 run" if last.runs == 1 else f"{last.runs} runs"
        took = span(last.finished_at - last.started_at)
        return f"Last finished {relative_time(last.finished_at)}, in {took} and {runs}."
    ago = relative_time(status.updated_at)
    return {
        "running": "Reading new and changed files, one at a time.",
        "waiting": "The last run stopped to let other work go first, or used up its time. "
        "The next one continues.",
        "retrying": f"The last run failed {ago}. It is tried again within 5 minutes.",
        "stalled": f"The last run stopped {ago}. The next change or index continues.",
        "failed": f"The last run failed {ago}. The next change or index continues.",
        "never": "Files are analysed within a few minutes after they are added or change.",
        "finished": "Every file is analysed.",
    }[status.state]


def groups_view(overview: ProjectAnalysis) -> list[dict[str, Any]]:
    """Per pattern: its figures, and one cell per day."""
    days = _days(overview.first_day, overview.last_day)
    return [
        {
            "pattern": group.pattern,
            "in_config": group.in_config,
            "totals": group.totals,
            "records": group.records,
            "cells": (cells := _cells(group, days)),
            "summary": _summary(cells),
        }
        for group in overview.groups
    ]


def _summary(cells: list[tuple[str, str]]) -> str:
    """The row of days in words, for those who do not see it."""
    kinds = [kind for kind, _ in cells]
    parts = [
        f"{kinds.count(kind)} {what}"
        for kind, what in (
            ("clean", "without issues"),
            ("gap", "with gaps"),
            ("bad", "with bad data"),
            ("lost", "with missing data"),
            ("none", "without data"),
        )
        if kind in kinds
    ]
    return f"{len(cells)} days: {', '.join(parts)}"


def _days(first: date | None, last: date | None) -> list[date]:
    if first is None or last is None:
        return []
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def _cells(group: AnalysisGroup, days: list[date]) -> list[tuple[str, str]]:
    """``(kind, title)`` of each day: the most serious thing found, and all of it in words."""
    found = {day.day: day for day in group.days}
    cells = []
    for day in days:
        entry = found.get(day)
        if entry is None:
            cells.append(("none", f"{day}: no data"))
            continue
        problems = [
            (kind, f"{count} with {what}")
            for kind, count, what in (
                ("bad", entry.bad_data, "bad data"),
                ("gap", entry.gaps, "gaps"),
                ("lost", entry.missing_data, "missing data"),
            )
            if count
        ]
        files = "1 file" if entry.files == 1 else f"{entry.files} files"
        text = ", ".join([files, *(p[1] for p in problems)]) + ("" if problems else ", no issues")
        cells.append((problems[0][0] if problems else "clean", f"{day}: {text}"))
    return cells
