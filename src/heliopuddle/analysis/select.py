"""Which columns of a file are read, and what to say if one cannot be (ANA-02)."""

from __future__ import annotations

import logging

from heliopuddle.analysis.result import AnalysisResult
from heliopuddle.config.models import ColumnCheckConfig, FileAnalysisPatternConfig

logger = logging.getLogger(__name__)

DATETIME_COLUMN_KEYWORDS = ("epoch", "time", "timestamp", "date")


def find_datetime_column(names: list[str], pattern: FileAnalysisPatternConfig) -> str | None:
    """The configured column in any case, else the first whose name looks like a time."""
    if pattern.datetime_column:
        wanted = pattern.datetime_column.lower()
        return next((n for n in names if n.lower() == wanted), None)
    return next((n for kw in DATETIME_COLUMN_KEYWORDS for n in names if kw in n.lower()), None)


def datetime_column(
    names: list[str], pattern: FileAnalysisPatternConfig, result: AnalysisResult
) -> str | None:
    """The time column; a configured one that is not in the file is noted."""
    column = find_datetime_column(names, pattern)
    if column is None and pattern.datetime_column:
        result.not_checked(f"The time column {pattern.datetime_column!r} is not in the file.")
    return column


def checks_to_do(
    names: list[str], pattern: FileAnalysisPatternConfig, result: AnalysisResult
) -> list[ColumnCheckConfig]:
    """The checks whose column is in the file; the others are noted.

    A pattern may list the names that a column has in one file or another, so
    the file only counts as not fully checked if it has none of them.
    """
    absent = [c.column_name for c in pattern.columns_to_check if c.column_name not in names]
    if absent:
        note = f"Not in the file, so not checked: {', '.join(absent)}."
        nothing_left = len(absent) == len(pattern.columns_to_check)
        (result.not_checked if nothing_left else result.notes.append)(note)
    return [c for c in pattern.columns_to_check if c.column_name in names]


def could_not_read(result: AnalysisResult, what: str, error: Exception) -> None:
    """Note a column that cannot be read: it must not lose the rest of the analysis.

    Raises:
        Exception: ``error``, if it only says that the memory is used up.
    """
    if isinstance(error, MemoryError) or "Memory" in type(error).__name__:
        raise error
    logger.debug("%s could not be read", what, exc_info=error)
    result.not_checked(f"{what} could not be read ({type(error).__name__}).")
