"""``file_analysis:`` settings: which files are analysed, and how. See docs/design/analysis.md."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

from heliopuddle.config.models.common import relative_glob, validate_cron
from heliopuddle.globs import glob_match

ANALYSED_SUFFIXES = (".cdf", ".csv", ".parquet")
"""The file types that are analysed; others are left out, whatever the patterns select."""

_INTERVAL = re.compile(r"(\d+):(\d+):(\d+(?:\.\d+)?)")
_MAX_INTERVAL_S = 10 * 366 * 86400.0


class ColumnCheckConfig(BaseModel):
    """One column (or CDF variable) to check for missing, bad and out-of-range values."""

    model_config = ConfigDict(extra="forbid")

    column_name: str = Field(min_length=1)
    check_for_empty: bool = Field(default=True, description="Report missing values")
    check_for_bad_data: bool = Field(
        default=True, description="Report fill values and match_as_bad_data texts"
    )
    match_as_bad_data: list[str] = Field(
        default_factory=lambda: ["-9.999999848243207e+30", "NA", "N/A", "-"],
        description="CSV and Parquet texts that stand for bad data",
    )
    expected_range: list[float] | None = Field(
        default=None, description="[min, max]; values outside count as bad data"
    )

    @field_validator("expected_range")
    @classmethod
    def _min_max(cls, v: list[float] | None) -> list[float] | None:
        if v is not None and (len(v) != 2 or not v[0] <= v[1]):
            raise ValueError("must be [min, max] with min <= max")
        return v


class FileAnalysisPatternConfig(BaseModel):
    """How the files matching ``pattern`` are analysed; the first matching pattern applies."""

    model_config = ConfigDict(extra="forbid")

    pattern: str = Field(min_length=1, description="Path glob")
    datetime_column: str | None = Field(
        default=None,
        description="The column with the time of each record, in any case; unset: the first whose "
        "name contains epoch, time, timestamp or date",
    )
    expected_time_between_records: str | None = Field(
        default=None,
        description='Such as "00:00:04" (HH:MM:SS, quoted); more than twice this is a gap',
    )
    cdf_attributes_to_index: list[str] = Field(
        default_factory=list, description="CDF global attributes to keep with the analysis"
    )
    columns_to_check: list[ColumnCheckConfig] = Field(default_factory=list)

    @field_validator("pattern")
    @classmethod
    def _glob(cls, v: str) -> str:
        return _analysis_glob(v)

    @field_validator("expected_time_between_records")
    @classmethod
    def _interval(cls, v: str | None) -> str | None:
        if v is not None and not 0 < _seconds(v) <= _MAX_INTERVAL_S:
            raise ValueError(
                f'{v!r}: must be a time above zero, up to 10 years, such as "00:00:04" (HH:MM:SS)'
            )
        return v

    @property
    def expected_seconds(self) -> float | None:
        """``expected_time_between_records`` in seconds; it may be finer than a microsecond."""
        text = self.expected_time_between_records
        return _seconds(text) if text is not None else None


def _analysis_glob(glob: str) -> str:
    """A path glob, without the ``[...]`` of other glob dialects, which would match nothing."""
    if "[" in glob:
        raise ValueError(f"{glob!r}: [...] is not supported; use *, ? and **")
    return relative_glob(glob)


def _seconds(text: str) -> float:
    match = _INTERVAL.fullmatch(text)
    if match is None:
        return 0
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


class FileAnalysisConfig(BaseModel):
    """Project ``file_analysis:`` settings."""

    model_config = ConfigDict(extra="forbid")

    paths_to_match: list[str] = Field(
        min_length=1, description="Path globs of the files to analyse (.cdf, .csv and .parquet)"
    )
    file_patterns: list[FileAnalysisPatternConfig] = Field(default_factory=list)
    default_gap_threshold_seconds: float = Field(
        default=60,
        gt=0,
        le=_MAX_INTERVAL_S,
        description="A longer time between two records is a gap, where a pattern sets no "
        "expected_time_between_records",
    )
    nan_sentinel: float = Field(
        default=-9.999999848243207e30,
        description="A number stored where there is no measurement; it counts as bad data",
    )
    schedule: str | None = Field(
        default=None,
        description="Cron (UTC) to look for files to analyse, on top of the runs that follow "
        "every index and file change",
    )

    @field_validator("paths_to_match")
    @classmethod
    def _globs(cls, v: list[str]) -> list[str]:
        return [_analysis_glob(glob) for glob in v]

    @field_validator("schedule")
    @classmethod
    def _cron(cls, v: str | None) -> str | None:
        return validate_cron(v)

    def selects(self, path: str) -> bool:
        """Whether the file at ``path`` is analysed."""
        return path.lower().endswith(ANALYSED_SUFFIXES) and any(
            glob_match(path, glob) for glob in self.paths_to_match
        )

    def pattern_for(self, path: str) -> FileAnalysisPatternConfig | None:
        """The first pattern that matches ``path``, or None: then only the defaults apply."""
        return next((p for p in self.file_patterns if glob_match(path, p.pattern)), None)
