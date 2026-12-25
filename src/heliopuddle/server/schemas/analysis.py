"""File analysis schemas: one file's result, a project's figures and what is going on.

This module must not import SQLAlchemy or anything from ``heliopuddle.server``
other than the schema modules: the client imports it.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from heliopuddle.config.models.analysis import analysis_glob
from heliopuddle.server.schemas.indexing import IndexState


class AnalysisFilter(StrEnum):
    """What file analysis found, as a filter of the file list."""

    ANALYSED = "analysed"
    ISSUES = "issues"
    GAPS = "gaps"
    BAD_DATA = "bad_data"
    MISSING_DATA = "missing_data"
    FAILED = "failed"
    INCOMPLETE = "incomplete"
    CLEAN = "clean"
    NOT_ANALYSED = "not_analysed"


class FileAnalysisSummary(BaseModel):
    """The headline of a file's analysis, part of every file record."""

    indexed_date: datetime = Field(description="When the file was analysed")
    record_count: int | None = None
    first_timestamp: datetime | None = None
    last_timestamp: datetime | None = None
    has_gaps: bool | None = Field(default=None, description="null: the file has no times")
    gap_count: int = 0
    total_gap_duration: timedelta | None = None
    has_bad_data: bool | None = Field(default=None, description="null: not checked")
    has_missing_data: bool | None = Field(default=None, description="null: not checked")
    error: str | None = Field(default=None, description="Why the file could not be analysed")
    incomplete: bool = Field(
        default=False, description="Something was to be checked and could not be; see notes"
    )
    out_of_date: bool = Field(
        default=False, description="The file or the settings changed since, or it is asked for"
    )

    @property
    def has_issues(self) -> bool:
        """Whether anything needs a look: a gap, bad or missing data, or a failure."""
        return bool(self.has_gaps or self.has_bad_data or self.has_missing_data or self.error)


def analysis_matches(found: AnalysisFilter, summary: FileAnalysisSummary | None) -> bool:
    """Whether a file with this analysis passes the filter (the list itself filters in SQL)."""
    if summary is None:
        return found is AnalysisFilter.NOT_ANALYSED
    return {
        AnalysisFilter.ANALYSED: True,
        AnalysisFilter.ISSUES: summary.has_issues,
        AnalysisFilter.GAPS: bool(summary.has_gaps),
        AnalysisFilter.BAD_DATA: bool(summary.has_bad_data),
        AnalysisFilter.MISSING_DATA: bool(summary.has_missing_data),
        AnalysisFilter.FAILED: summary.error is not None,
        AnalysisFilter.INCOMPLETE: summary.incomplete and not summary.has_issues,
        AnalysisFilter.CLEAN: not summary.incomplete and not summary.has_issues,
        AnalysisFilter.NOT_ANALYSED: False,
    }[found]


class FileAnalysisRead(FileAnalysisSummary):
    """``GET /files/{id}/analysis``: everything found in a file.

    Each list holds the first 1000 entries; its count is of all of them.
    """

    file_id: int
    pattern: str | None = Field(
        default=None, description="The file_analysis.file_patterns entry used; null: the defaults"
    )
    total_time_without_gaps: timedelta | None = None
    min_delta_between_timestamps: timedelta | None = None
    max_delta_between_timestamps: timedelta | None = None
    avg_delta_between_timestamps: timedelta | None = None
    median_delta_between_timestamps: timedelta | None = None
    gaps: list[dict[str, Any]] | None = Field(
        default=None, description="{start_time, end_time, duration_seconds}, times in UTC"
    )
    nan_gaps: list[dict[str, Any]] | None = Field(
        default=None,
        description="Runs of missing, bad or out-of-range values: "
        "{column, start_time, end_time, duration_seconds, count}",
    )
    nan_gap_count: int = 0
    missing_data_gaps: list[dict[str, Any]] | None = Field(
        default=None, description="Runs of missing values: {column, start_time, end_time, count}"
    )
    missing_data_gap_count: int = 0
    cdf_attributes: dict[str, Any] | None = None
    column_stats: dict[str, dict[str, Any]] | None = Field(
        default=None,
        description="Per column null_count, total_count, bad_data_count and, where they apply, "
        "out_of_range_count, min, max and mean; a null count was not checked",
    )
    notes: list[str] | None = Field(default=None, description="What could not be checked, and why")

    def gap_in_window(self, window_start: datetime, window_end: datetime) -> bool:
        """Whether the file lacks records somewhere between two times (naive ones are UTC).

        The first and last record may be twice the typical interval from the ends
        of the window: the last record of a day comes before midnight. True too if
        the file has no times, or more gaps than are listed and the window reaches
        past the last listed one.
        """
        spare = 2 * (self.median_delta_between_timestamps or timedelta(0))
        start, end = _utc(window_start) + spare, _utc(window_end) - spare
        if self.first_timestamp is None or self.last_timestamp is None:
            return True
        if _utc(self.first_timestamp) > start or _utc(self.last_timestamp) < end:
            return True
        gaps = [
            tuple(_utc(datetime.fromisoformat(gap[end])) for end in ("start_time", "end_time"))
            for gap in self.gaps or []
        ]
        if self.gap_count > len(gaps) and (not gaps or end > gaps[-1][1]):
            return True
        return any(gap_start < end and gap_end > start for gap_start, gap_end in gaps)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


class AnalysisTotals(BaseModel):
    """How many live files were analysed, and what was found."""

    analysed: int = Field(default=0, description="Files with an analysis, failed ones included")
    issues: int = Field(default=0, description="Files with any of the below")
    gaps: int = 0
    bad_data: int = 0
    missing_data: int = 0
    failed: int = 0
    incomplete: int = Field(default=0, description="Files without issues, but not fully checked")


class AnalysisStep(StrEnum):
    """What one cell of a row stands for: chosen so that a row has at most about 90,
    but for years: then as many as there are."""

    DAY = "day"
    WEEK = "week"
    MONTH = "month"
    YEAR = "year"


class AnalysisPeriod(BaseModel):
    """The days of one cell, both included."""

    start: date
    end: date


class AnalysisCell(BaseModel):
    """The files of one group that have data in one period; a file may count in several."""

    start: date = Field(description="The start of the period")
    files: int = 0
    gaps: int = 0
    bad_data: int = 0
    missing_data: int = 0
    failed: int = 0


class AnalysisGroup(BaseModel):
    """The figures of a row: of the files that match any of its paths."""

    name: str
    paths: list[str] = Field(description="Globs of its files")
    latest_only: bool = Field(default=False, description="Only the latest version of each file")
    totals: AnalysisTotals = Field(default_factory=AnalysisTotals)
    records: int = 0
    cells: list[AnalysisCell] = Field(
        default_factory=list, description="Only the periods in which it has files"
    )


FIRST_DAY, LAST_DAY = date(1900, 1, 1), date(2200, 12, 31)
"""Figures are only of periods within these: other dates in a file are mistakes."""
MAX_LIST_PATHS = 20
"""How many path globs one request for files may have."""
MAX_ROWS = 50
MAX_ROW_PATHS = 10
MAX_PATHS = 100
"""In all rows together: every analysed file is compared with each."""
MAX_ROW_TEXT = 200
"""Of a name or path: the links of the page repeat them."""


def _printable(text: str) -> str:
    if not text.isprintable():
        raise ValueError("line breaks and other characters that do not print are not allowed")
    return text


class AnalysisRow(BaseModel):
    """A row of the analysis page: a name, and the files it shows."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        default="",
        max_length=MAX_ROW_TEXT,
        description="What the page calls it; empty: its first path",
    )
    paths: list[Annotated[str, Field(max_length=MAX_ROW_TEXT)]] = Field(
        min_length=1,
        max_length=MAX_ROW_PATHS,
        description="Path globs; a file belongs to the row if any matches",
    )
    latest_only: bool = Field(
        default=False, description="Leave out files that are not the latest version"
    )

    @field_validator("paths")
    @classmethod
    def _globs(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(analysis_glob(_printable(glob.strip())) for glob in v))

    @model_validator(mode="after")
    def _named(self) -> AnalysisRow:
        self.name = " ".join(_printable(self.name).split()) or self.paths[0]
        return self


class AnalysisRowsUpdate(BaseModel):
    """``PUT /projects/{p}/analysis/rows``: the rows of the analysis page, in order."""

    model_config = ConfigDict(extra="forbid")

    rows: list[AnalysisRow] = Field(
        max_length=MAX_ROWS, description="Empty: back to one row per pattern of the config"
    )

    @field_validator("rows")
    @classmethod
    def _different(cls, v: list[AnalysisRow]) -> list[AnalysisRow]:
        names = [row.name for row in v]
        twice = next((name for name in names if names.count(name) > 1), None)
        if twice is not None:
            raise ValueError(f"two rows are called {twice!r}")
        if sum(len(row.paths) for row in v) > MAX_PATHS:
            raise ValueError(f"the rows have more than {MAX_PATHS} paths together")
        return v


class AnalysisRows(BaseModel):
    """The rows that people set for a project's analysis page."""

    rows: list[AnalysisRow] = Field(
        default_factory=list, description="Empty: the page has one row per pattern of the config"
    )
    updated_at: datetime | None = None
    updated_by: str | None = None


class AnalysisCounts(BaseModel):
    """What an analysis did, over all the runs it took."""

    analysed: int = 0
    with_issues: int = 0
    failed: int = Field(default=0, description="Files whose content could not be analysed")
    skipped: int = Field(
        default=0, description="Files that could not be read now; tried again by the next run"
    )


class AnalysisRunResult(BaseModel):
    """A finished analysis of the files that were new or changed."""

    started_at: datetime
    finished_at: datetime
    runs: int = 1
    counts: AnalysisCounts = Field(default_factory=AnalysisCounts)


class AnalysisStatus(BaseModel):
    """What analysing a project's files is doing now, and what it last did."""

    state: IndexState = Field(default="never", description="As state of an index")
    started_at: datetime | None = Field(default=None, description="Start of the unfinished one")
    updated_at: datetime | None = None
    runs: int = 0
    total: int = Field(default=0, description="Files to analyse, as far as is known")
    position: str | None = Field(default=None, description="The last file handled")
    counts: AnalysisCounts = Field(default_factory=AnalysisCounts)
    percent: int | None = None
    error: str | None = Field(default=None, description="Why the last run failed")
    flow_run_id: str | None = None
    flow_run_url: str | None = None
    last: AnalysisRunResult | None = None
    schedule: str | None = None
    next_at: datetime | None = None


class ProjectAnalysis(BaseModel):
    """``GET /projects/{p}/analysis``: the state of file analysis in a project."""

    enabled: bool = Field(description="Whether the project sets file_analysis")
    paths_to_match: list[str] = Field(default_factory=list)
    status: AnalysisStatus = Field(default_factory=AnalysisStatus)
    totals: AnalysisTotals = Field(default_factory=AnalysisTotals)
    groups: list[AnalysisGroup] = Field(
        default_factory=list,
        description="The rows that people set, else one per pattern of the config, in order",
    )
    customised: bool = Field(default=False, description="Whether people set the rows")
    other: AnalysisTotals = Field(
        default_factory=AnalysisTotals, description="The files that no row has a path for"
    )
    older: AnalysisTotals = Field(
        default_factory=AnalysisTotals,
        description="The files that are in no row only because they are not the latest version",
    )
    first_day: date | None = Field(default=None, description="The first day of the period")
    last_day: date | None = Field(default=None, description="The last day of the period")
    all_time: bool = Field(
        default=False, description="The totals have every file, whenever its data is from"
    )
    step: AnalysisStep = AnalysisStep.DAY
    periods: list[AnalysisPeriod] = Field(
        default_factory=list, description="The cells of every row, in order"
    )
    latest_day: date | None = Field(default=None, description="The latest day with data")
    undated: AnalysisTotals = Field(
        default_factory=AnalysisTotals,
        description="Analysed files without times or a content date: only in `all_time`",
    )
