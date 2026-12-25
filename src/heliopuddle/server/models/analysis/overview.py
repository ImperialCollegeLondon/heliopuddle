"""Figures of file analysis per project, per row and per day, week, month or year (ANA-09)."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, case, func, select
from sqlalchemy.orm import Session

from heliopuddle.globs import glob_match
from heliopuddle.server.database.orm import File, FileAnalysis
from heliopuddle.server.models.analysis import period
from heliopuddle.server.models.analysis.results import (
    BAD_DATA,
    FAILED,
    GAPS,
    INCOMPLETE,
    ISSUES,
    MISSING_DATA,
)
from heliopuddle.server.schemas import (
    AnalysisCell,
    AnalysisGroup,
    AnalysisPeriod,
    AnalysisTotals,
    ProjectAnalysis,
)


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


def _live(project_id: int) -> tuple[ColumnElement[bool], ...]:
    return (File.project_id == project_id, File.deleted_at.is_(None))


def _totals(session: Session, *conditions: ColumnElement[bool]) -> AnalysisTotals:
    query = select(*_TOTALS).join(File, File.id == FileAnalysis.file_id).where(*conditions)
    values = (int(value) for value in session.execute(query).one())
    return AnalysisTotals(**dict(zip(AnalysisTotals.model_fields, values, strict=True)))


def analysis_totals(session: Session, project_id: int) -> AnalysisTotals:
    """How many live files were analysed, and what was found."""
    return _totals(session, *_live(project_id))


@dataclass(frozen=True)
class Wanted:
    """The period that someone asked for; without anything, the latest days."""

    first: date | None = None
    last: date | None = None
    all_time: bool = False


@dataclass
class _File:
    """What the figures need of one analysed file."""

    path: str
    latest: bool
    records: int
    first: datetime | None
    last: datetime | None
    gaps: bool
    bad_data: bool
    missing_data: bool
    failed: bool
    incomplete: bool

    @property
    def issues(self) -> bool:
        return self.gaps or self.bad_data or self.missing_data or self.failed


@dataclass
class _Figures:
    """A group while it is added up."""

    group: AnalysisGroup
    cells: dict[int, AnalysisCell] = field(default_factory=dict)

    def add(self, file: _File, at: range, periods: Sequence[AnalysisPeriod]) -> None:
        _add(self.group.totals, file)
        self.group.records += file.records
        for index in at:
            cell = self.cells.get(index)
            if cell is None:
                cell = self.cells[index] = AnalysisCell(start=periods[index].start)
            cell.files += 1
            cell.gaps += file.gaps
            cell.bad_data += file.bad_data
            cell.missing_data += file.missing_data
            cell.failed += file.failed

    def finished(self) -> AnalysisGroup:
        self.group.cells = [self.cells[index] for index in sorted(self.cells)]
        return self.group


def _add(totals: AnalysisTotals, file: _File) -> None:
    totals.analysed += 1
    totals.issues += file.issues
    totals.gaps += file.gaps
    totals.bad_data += file.bad_data
    totals.missing_data += file.missing_data
    totals.failed += file.failed
    totals.incomplete += file.incomplete and not file.issues


def add_figures(
    session: Session,
    project_id: int,
    answer: ProjectAnalysis,
    *,
    rows: Sequence[AnalysisGroup],
    wanted: Wanted | None = None,
) -> None:
    """Add the figures of a period to ``answer``: totals, groups and cells.

    Args:
        session: an open session.
        project_id: the project.
        answer: what to fill in.
        rows: the rows, still without figures. A file counts in every row it matches.
        wanted: the period. By default the last :data:`period.DAYS` days, or, if they
            have no data, as many up to the latest day that has.
    """
    wanted = wanted or Wanted()
    today = datetime.now(UTC).date()
    known = period.data_days(session, project_id, today)
    answer.latest_day = known[1] if known else None
    first, last = _ends(wanted, known, today)
    answer.first_day, answer.last_day, answer.all_time = first, last, wanted.all_time
    if first is not None and last is not None:
        answer.step, answer.periods = period.cells(first, last)
    groups = [_Figures(row) for row in rows]
    starts = [p.start for p in answer.periods]
    for file in _files(session, project_id, None if wanted.all_time else (first, last)):
        _add(answer.totals, file)
        at = _cells_of(file, starts, last)
        matched = [g for g in groups if any(glob_match(file.path, p) for p in g.group.paths)]
        found = [g for g in matched if file.latest or not g.group.latest_only]
        for figures in found:
            figures.add(file, at, answer.periods)
        if not found:
            _add(answer.older if matched else answer.other, file)
    answer.groups = [figures.finished() for figures in groups]
    answer.undated = _undated(session, project_id)


def _ends(
    wanted: Wanted, known: tuple[date, date] | None, today: date
) -> tuple[date | None, date | None]:
    if wanted.all_time:
        return known or (None, None)
    if wanted.first or wanted.last:
        last = wanted.last or max(today, wanted.first or today)
        return wanted.first or min(known[0] if known else last, last), last
    first = today - timedelta(days=period.DAYS - 1)
    if known and known[1] < first:
        return known[1] - timedelta(days=period.DAYS - 1), known[1]
    return first, today


def _files(
    session: Session, project_id: int, ends: tuple[date | None, date | None] | None
) -> Iterator[_File]:
    query = (
        select(
            File.path,
            File.is_latest,
            FileAnalysis.record_count,
            FileAnalysis.first_timestamp,
            FileAnalysis.last_timestamp,
            File.content_date,
            FileAnalysis.has_gaps,
            FileAnalysis.has_bad_data,
            FileAnalysis.has_missing_data,
            FAILED,
            FileAnalysis.incomplete,
        )
        .join(File, File.id == FileAnalysis.file_id)
        .where(*_live(project_id))
    )
    if ends is not None:
        query = query.where(period.analysed_between(*period.day_bounds(*ends)))
    rows: Any = session.execute(query.execution_options(yield_per=1000))
    for path, latest, records, first, last, content_date, *found in rows:
        yield _File(
            path, latest, records or 0, first or content_date, last or first or content_date,
            *(bool(value) for value in found),
        )  # fmt: skip


def _cells_of(file: _File, starts: Sequence[date], last: date | None) -> range:
    """The indexes of the cells in which the file has data."""
    if file.first is None or file.last is None or not starts or last is None:
        return range(0)
    begins, ends = file.first.date(), file.last.date()
    if ends < starts[0] or begins > last:
        return range(0)
    return range(max(bisect_right(starts, begins) - 1, 0), bisect_right(starts, ends))


def _undated(session: Session, project_id: int) -> AnalysisTotals:
    """The analysed files with neither times nor a content date: no period has them."""
    return _totals(session, *_live(project_id), period.DATED.is_(None))
