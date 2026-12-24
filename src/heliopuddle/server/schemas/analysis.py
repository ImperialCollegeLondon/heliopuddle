"""File analysis schemas: one file's result, a project's figures and what is going on.

This module must not import SQLAlchemy or anything from ``heliopuddle.server``
other than the schema modules: the client imports it.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from heliopuddle.server.schemas.indexing import IndexState


class AnalysisFilter(StrEnum):
    """What file analysis found, as a filter of the file list."""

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


class AnalysisDay(BaseModel):
    """The files of one pattern that have data on one day (UTC)."""

    day: date
    files: int
    gaps: int = 0
    bad_data: int = 0
    missing_data: int = 0


class AnalysisGroup(BaseModel):
    """The figures of the files analysed with one pattern."""

    pattern: str | None = Field(default=None, description="null: files that match no pattern")
    in_config: bool = Field(
        default=True, description="False: earlier settings; these files are analysed again"
    )
    totals: AnalysisTotals = Field(default_factory=AnalysisTotals)
    records: int = 0
    days: list[AnalysisDay] = Field(
        default_factory=list, description="Days with files, in the period of the overview"
    )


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
        default_factory=list, description="Per pattern, in the order of the config"
    )
    first_day: date | None = Field(default=None, description="First day of the groups' days")
    last_day: date | None = Field(default=None, description="The latest day with data")
