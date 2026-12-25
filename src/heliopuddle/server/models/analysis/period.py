"""The period that the analysis figures cover, and its cells: days, weeks, months or years."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.orm import Session

from heliopuddle.server.database.orm import File, FileAnalysis
from heliopuddle.server.schemas import AnalysisPeriod, AnalysisStep
from heliopuddle.server.schemas.analysis import FIRST_DAY

DAYS = 90
"""How many days are shown if nobody asks for others."""
MAX_CELLS = 92
"""More cells than this in a row are too narrow: a cell then covers a longer time."""

_STARTS = FileAnalysis.first_timestamp
_ENDS = func.coalesce(FileAnalysis.last_timestamp, FileAnalysis.first_timestamp)
DATED = func.coalesce(FileAnalysis.first_timestamp, File.content_date)
"""When a file's data starts: by its records, else by the date in its name."""


def day_bounds(first: date | None, last: date | None) -> tuple[datetime | None, datetime | None]:
    """The first and last moment of a period of whole days (UTC)."""
    return (
        datetime.combine(first, time.min, UTC) if first else None,
        datetime.combine(last, time.max, UTC) if last else None,
    )


def _between(
    begins: ColumnElement[Any],
    ends: ColumnElement[Any],
    start: datetime | None,
    end: datetime | None,
) -> ColumnElement[bool]:
    conditions: list[ColumnElement[bool]] = [begins.is_not(None)]
    if start is not None:
        conditions.append(ends >= start)
    if end is not None:
        conditions.append(begins <= end)
    return and_(*conditions)


def _named(start: datetime | None, end: datetime | None) -> ColumnElement[bool]:
    content = File.content_date.expression
    return _between(content, content, start, end)


def analysed_between(start: datetime | None, end: datetime | None) -> ColumnElement[bool]:
    """Whether a file joined with its analysis has data in the period, both ends included.

    A file without known times counts by its content date.
    """
    return or_(
        _between(_STARTS.expression, _ENDS, start, end), and_(_STARTS.is_(None), _named(start, end))
    )


def data_between(start: datetime | None, end: datetime | None) -> ColumnElement[bool]:
    """The same for a query of files alone."""
    row = select(FileAnalysis.id).where(FileAnalysis.file_id == File.id)
    return or_(
        exists(row.where(_between(_STARTS.expression, _ENDS, start, end))),
        and_(~exists(row.where(_STARTS.is_not(None))), _named(start, end)),
    )


def data_days(session: Session, project_id: int, today: date) -> tuple[date, date] | None:
    """The first and the latest day with data, up to today.

    Data that starts in the future, or before :data:`FIRST_DAY`, comes from wrong clocks.
    """
    ends = func.coalesce(_ENDS, File.content_date)
    query = (
        select(func.min(DATED), func.max(DATED), func.max(ends))
        .select_from(FileAnalysis)
        .join(File, File.id == FileAnalysis.file_id)
        .where(File.project_id == project_id, File.deleted_at.is_(None))
        .where(DATED.between(*day_bounds(FIRST_DAY, today)))
    )
    first, latest, end = session.execute(query).one()
    if first is None:
        return None
    return _day(first), min(max(_day(latest), _day(end)), today)


def _day(value: datetime | str) -> date:
    """SQLite gives a computed time as text."""
    return (datetime.fromisoformat(value) if isinstance(value, str) else value).date()


def cells(first: date, last: date) -> tuple[AnalysisStep, list[AnalysisPeriod]]:
    """Divide a period into at most about :data:`MAX_CELLS` days, weeks or months, or into years."""
    days = (last - first).days + 1
    step = AnalysisStep.YEAR
    if days <= MAX_CELLS:
        step = AnalysisStep.DAY
    elif days <= MAX_CELLS * 7:
        step = AnalysisStep.WEEK
    elif days <= MAX_CELLS * 30:
        step = AnalysisStep.MONTH
    found = []
    start = first
    while start <= last:
        end = min(_last_day_of(start, step), last)
        found.append(AnalysisPeriod(start=start, end=end))
        start = end + timedelta(days=1)
    return step, found


def _last_day_of(day: date, step: AnalysisStep) -> date:
    """The end of the day, calendar week (from Monday), month or year that ``day`` is in."""
    if step is AnalysisStep.DAY:
        return day
    if step is AnalysisStep.WEEK:
        return day + timedelta(days=6 - day.weekday())
    if step is AnalysisStep.MONTH:
        return (day.replace(day=1) + timedelta(days=31)).replace(day=1) - timedelta(days=1)
    return day.replace(month=12, day=31)
