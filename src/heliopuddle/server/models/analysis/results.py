"""Save and read what file analysis found in a file (DB-11, ANA-02)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, exists, or_, select
from sqlalchemy.orm import Session

from heliopuddle.server.database.orm import File, FileAnalysis, utcnow
from heliopuddle.server.models.analysis.selection import ASKED_FOR, OLD_SETTINGS
from heliopuddle.server.schemas import AnalysisFilter, FileAnalysisRead, FileAnalysisSummary

GAPS = FileAnalysis.has_gaps.is_(True)
BAD_DATA = FileAnalysis.has_bad_data.is_(True)
MISSING_DATA = FileAnalysis.has_missing_data.is_(True)
FAILED = FileAnalysis.error.is_not(None)
ISSUES = or_(GAPS, BAD_DATA, MISSING_DATA, FAILED)

INCOMPLETE = FileAnalysis.incomplete.is_(True) & ~ISSUES
CLEAN = FileAnalysis.incomplete.is_(False) & ~ISSUES

_FOUND: dict[AnalysisFilter, ColumnElement[bool]] = {
    AnalysisFilter.ANALYSED: FileAnalysis.id.is_not(None),
    AnalysisFilter.ISSUES: ISSUES,
    AnalysisFilter.GAPS: GAPS,
    AnalysisFilter.BAD_DATA: BAD_DATA,
    AnalysisFilter.MISSING_DATA: MISSING_DATA,
    AnalysisFilter.FAILED: FAILED,
    AnalysisFilter.INCOMPLETE: INCOMPLETE,
    AnalysisFilter.CLEAN: CLEAN,
}

_EMPTY = {
    "gap_count": 0,
    "nan_gap_count": 0,
    "missing_data_gap_count": 0,
    "incomplete": False,
}
"""The columns that are never null."""

SUMMARY_COLUMNS = (
    FileAnalysis.file_hash,
    FileAnalysis.config_hash,
    *(getattr(FileAnalysis, n) for n in FileAnalysisSummary.model_fields if n != "out_of_date"),
)
"""What :func:`to_summary` reads: a list of files leaves out the long JSON columns."""


def analysis_condition(found: AnalysisFilter) -> ColumnElement[bool]:
    """The file-list condition for what an analysis found."""
    row = select(FileAnalysis.id).where(FileAnalysis.file_id == File.id)
    if found is AnalysisFilter.NOT_ANALYSED:
        return ~exists(row)
    return exists(row.where(_FOUND[found]))


def save_result(
    session: Session,
    file_id: int,
    file_hash: str,
    *,
    config_hash: str | None,
    pattern: str | None,
    values: dict[str, Any],
    error: str | None = None,
) -> bool:
    """Save the analysis of a file, in place of the one before.

    Args:
        session: a session in a write transaction; the caller commits.
        file_id: the file.
        file_hash: the content that was analysed.
        config_hash: the settings used, or None to have the next run try again.
        pattern: the glob of the pattern used.
        values: the found values by column name; a column left out becomes null.
        error: why there are none.

    Returns:
        False if the file was deleted or changed meanwhile: nothing is saved.
    """
    file = session.get(File, file_id, with_for_update=True, populate_existing=True)
    if file is None or file.deleted_at is not None or file.hash != file_hash:
        return False
    row = session.scalar(select(FileAnalysis).where(FileAnalysis.file_id == file_id))
    if row is None:
        row = FileAnalysis(file_id=file_id)
        session.add(row)
    kept = {"id", "file_id"}
    for column in FileAnalysis.__table__.columns:
        if column.name not in kept:
            setattr(row, column.name, values.get(column.name, _EMPTY.get(column.name)))
    row.indexed_date = utcnow()
    row.file_hash = file_hash
    row.config_hash = config_hash
    row.pattern = pattern
    row.error = error
    return True


def to_summary(row: FileAnalysis | None, file_hash: str) -> FileAnalysisSummary | None:
    """The headline of an analysis for a file's record."""
    if row is None:
        return None
    return FileAnalysisSummary(**_fields(FileAnalysisSummary, row, file_hash))


def get_analysis(session: Session, file_id: int) -> FileAnalysisRead | None:
    """Everything found in a file, or None if it was not analysed."""
    found = session.execute(
        select(FileAnalysis, File.hash).join(File).where(FileAnalysis.file_id == file_id)
    ).one_or_none()
    if found is None:
        return None
    row, file_hash = found
    return FileAnalysisRead(**_fields(FileAnalysisRead, row, file_hash))


def _fields(schema: type[FileAnalysisSummary], row: FileAnalysis, file_hash: str) -> dict[str, Any]:
    fields = {n: getattr(row, n) for n in schema.model_fields if n != "out_of_date"}
    old = row.config_hash in (None, ASKED_FOR, OLD_SETTINGS) or row.file_hash != file_hash
    return fields | {"out_of_date": old}
