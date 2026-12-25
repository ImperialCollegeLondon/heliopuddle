"""Open one CDF, CSV or Parquet file and analyse it (ANA-02..ANA-05)."""

from __future__ import annotations

from datetime import timedelta
from typing import cast

import pandas as pd

from heliopuddle.analysis.cdf import read_cdf
from heliopuddle.analysis.result import AnalysisResult
from heliopuddle.analysis.tables import read_csv, read_parquet
from heliopuddle.analysis.timing import find_timing
from heliopuddle.config.models import FileAnalysisConfig, FileAnalysisPatternConfig

MAX_NOTES = 50
READERS = {"cdf": read_cdf, "csv": read_csv, "parquet": read_parquet}


def analyse_file(local_path: str, path: str, config: FileAnalysisConfig) -> AnalysisResult:
    """Analyse one file.

    Args:
        local_path: where to read it.
        path: its path in the project, which decides its type and pattern.
        config: the project's ``file_analysis:`` settings.

    Raises:
        Exception: whatever the reader raises for content it cannot read.
        ValueError: the file is of a type that is not analysed.
    """
    pattern = config.pattern_for(path) or FileAnalysisPatternConfig(pattern="**")
    result = AnalysisResult()
    suffix = path.lower().rpartition(".")[2]
    if suffix not in READERS:
        raise ValueError(f"files of type .{suffix} are not analysed")
    times = READERS[suffix](local_path, pattern, config.nan_sentinel, result)
    expected = pattern.expected_seconds
    threshold = 2 * expected if expected is not None else config.default_gap_threshold_seconds
    notes: list[str] = []
    nanoseconds = cast(timedelta, pd.Timedelta(round(threshold * 1e9), "ns"))
    result.timing = find_timing(times, nanoseconds, notes)
    result.columns.keep_earliest()
    if result.record_count == 0:
        result.not_checked("The file has no records.")
    elif result.timing.has_gaps is None:
        result.incomplete = True
        if not any(note.startswith("The time column") for note in result.notes):
            result.notes.append("Without times, gaps could not be looked for.")
    result.incomplete |= result.timing.untimed > 0
    result.notes = [*notes, *result.notes][:MAX_NOTES]
    return result
