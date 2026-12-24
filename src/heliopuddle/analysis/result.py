"""The result of analysing one file; the columns of the ``file_analysis`` table."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

MAX_RANGES = 1000
"""Gaps and runs kept per file and kind; the counts are of all of them."""


@dataclass
class ColumnResults:
    """What checking the configured columns of a file found.

    Attributes:
        column_stats: per column ``null_count``, ``total_count``, ``bad_data_count`` and,
            where they apply, ``out_of_range_count``, ``min``, ``max`` and ``mean``. A count
            is None if the column was not checked for it.
        nan_gaps: runs of records with missing, bad or out-of-range values.
        missing_data_gaps: runs of records with missing values.
        has_bad_data: whether a column has bad data; None if none was checked for it.
        has_missing_data: likewise for missing values.
    """

    column_stats: dict[str, dict[str, Any]] = field(default_factory=dict)
    nan_gaps: list[dict[str, Any]] = field(default_factory=list)
    nan_gap_count: int = 0
    missing_data_gaps: list[dict[str, Any]] = field(default_factory=list)
    missing_data_gap_count: int = 0
    has_bad_data: bool | None = None
    has_missing_data: bool | None = None

    def keep_earliest(self) -> None:
        """Put the runs of all columns in time order, and keep the first of them."""
        for runs in (self.nan_gaps, self.missing_data_gaps):
            runs.sort(key=lambda run: (run["start_time"] or "~", run["column"]))
            del runs[MAX_RANGES:]


@dataclass
class Timing:
    """The times of a file's records.

    ``has_gaps`` is None without any time, and False with one. ``untimed`` counts
    the records without a time.
    """

    first_timestamp: datetime | None = None
    last_timestamp: datetime | None = None
    has_gaps: bool | None = None
    untimed: int = 0
    gaps: list[dict[str, Any]] = field(default_factory=list)
    gap_count: int = 0
    total_time_without_gaps: timedelta | None = None
    total_gap_duration: timedelta | None = None
    min_delta_between_timestamps: timedelta | None = None
    max_delta_between_timestamps: timedelta | None = None
    avg_delta_between_timestamps: timedelta | None = None
    median_delta_between_timestamps: timedelta | None = None


@dataclass
class AnalysisResult:
    """Everything found in one file.

    ``incomplete`` tells that something was to be checked and could not be; ``notes`` say what.
    """

    record_count: int | None = None
    timing: Timing = field(default_factory=Timing)
    columns: ColumnResults = field(default_factory=ColumnResults)
    cdf_attributes: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)
    incomplete: bool = False

    def not_checked(self, note: str) -> None:
        """Note something that could not be checked."""
        self.notes.append(note)
        self.incomplete = True

    def values(self) -> dict[str, Any]:
        """The ``file_analysis`` columns; empty lists and mappings are None."""
        found = {"record_count": self.record_count, **vars(self.timing), **vars(self.columns)}
        found |= {
            "cdf_attributes": self.cdf_attributes,
            "notes": self.notes,
            "incomplete": self.incomplete,
        }
        return {k: None if v in ([], {}) else v for k, v in found.items()}
