"""Figures of file analysis per project, per pattern and per day (ANA-09)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import ColumnElement, case, func, select
from sqlalchemy.orm import Session

from heliopuddle.server.database.orm import File, FileAnalysis
from heliopuddle.server.models.analysis.results import (
    BAD_DATA,
    FAILED,
    GAPS,
    INCOMPLETE,
    ISSUES,
    MISSING_DATA,
)
from heliopuddle.server.schemas import AnalysisDay, AnalysisGroup, AnalysisTotals

DAYS = 60
"""How many days the overview shows, ending with the latest day that has data."""


def _count(condition: ColumnElement[bool]) -> ColumnElement[int]:
    return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)


_TOTALS = (
    func.count(FileAnalysis.id),
    _count(ISSUES),
    _count(GAPS),
    _count(BAD_DATA),
    _count(MISSING_DATA),
    _count(FAILED),
    _count(INCOMPLETE),
)


def _totals(row: Sequence[Any]) -> AnalysisTotals:
    return AnalysisTotals(
        **dict(zip(AnalysisTotals.model_fields, (int(value) for value in row), strict=True))
    )


def _live(project_id: int) -> tuple[ColumnElement[bool], ...]:
    return (File.project_id == project_id, File.deleted_at.is_(None))


def analysis_totals(session: Session, project_id: int) -> AnalysisTotals:
    """How many live files were analysed, and what was found."""
    query = select(*_TOTALS).join(File, File.id == FileAnalysis.file_id)
    return _totals(session.execute(query.where(*_live(project_id))).one())


def sum_totals(parts: Iterable[AnalysisTotals]) -> AnalysisTotals:
    """The totals of several groups together."""
    rows = [part.model_dump().values() for part in parts]
    return (
        _totals([sum(column) for column in zip(*rows, strict=True)]) if rows else AnalysisTotals()
    )


def analysis_groups(
    session: Session, project_id: int, patterns: Sequence[str], days: int = DAYS
) -> tuple[list[AnalysisGroup], date | None, date | None]:
    """The figures per pattern, and per day in the last ``days`` that have data.

    Args:
        session: an open session.
        project_id: the project.
        patterns: the globs of ``file_patterns``, in order.
        days: the length of the period.

    Returns:
        The groups in the order of ``patterns``, then, if there are any, the files
        that match none and those analysed with a pattern of earlier settings; and
        the first and last day of the period.
    """
    rows = session.execute(
        select(FileAnalysis.pattern, func.sum(FileAnalysis.record_count), *_TOTALS)
        .join(File, File.id == FileAnalysis.file_id)
        .where(*_live(project_id))
        .group_by(FileAnalysis.pattern)
    )
    found = {
        pattern: AnalysisGroup(pattern=pattern, records=int(records or 0), totals=_totals(counts))
        for pattern, records, *counts in rows
    }
    order: list[str | None] = [*dict.fromkeys(patterns)]
    order += [None] if None in found else []
    groups = [found.get(pattern) or AnalysisGroup(pattern=pattern) for pattern in order]
    earlier = sorted(pattern for pattern in found if pattern not in order and pattern)
    groups += [found[pattern].model_copy(update={"in_config": False}) for pattern in earlier]
    now = datetime.now(UTC)
    latest = session.scalar(
        select(func.max(FileAnalysis.first_timestamp))
        .join(File, File.id == FileAnalysis.file_id)
        # A wrong clock in one file must not move the period.
        .where(*_live(project_id), FileAnalysis.first_timestamp <= now)
    )
    if latest is None:
        return groups, None, None
    last_day = latest.date()
    first_day = last_day - timedelta(days=days - 1)
    _add_days(session, project_id, {g.pattern: g for g in groups}, first_day, last_day)
    return groups, first_day, last_day


def _add_days(
    session: Session,
    project_id: int,
    groups: dict[str | None, AnalysisGroup],
    first_day: date,
    last_day: date,
) -> None:
    start = datetime.combine(first_day, time.min, UTC)
    end = datetime.combine(last_day + timedelta(days=1), time.min, UTC)
    rows = session.execute(
        select(
            FileAnalysis.pattern,
            FileAnalysis.first_timestamp,
            FileAnalysis.last_timestamp,
            FileAnalysis.has_gaps,
            FileAnalysis.has_bad_data,
            FileAnalysis.has_missing_data,
        )
        .join(File, File.id == FileAnalysis.file_id)
        .where(*_live(project_id))
        .where(FileAnalysis.last_timestamp >= start, FileAnalysis.first_timestamp < end)
        .execution_options(yield_per=1000)
    )
    found: dict[tuple[str | None, date], AnalysisDay] = {}
    for pattern, first, last, gaps, bad, missing in rows:
        if first is None or last is None:
            continue
        day, until = max(first.date(), first_day), min(last.date(), last_day)
        while day <= until:
            entry = found.setdefault((pattern, day), AnalysisDay(day=day, files=0))
            entry.files += 1
            entry.gaps += bool(gaps)
            entry.bad_data += bool(bad)
            entry.missing_data += bool(missing)
            day += timedelta(days=1)
    for (pattern, _), entry in sorted(found.items(), key=lambda item: item[0][1]):
        if pattern in groups:
            groups[pattern].days.append(entry)
