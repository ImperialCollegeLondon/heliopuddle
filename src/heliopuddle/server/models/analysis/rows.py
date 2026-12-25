"""The rows of the analysis page that people set, instead of one per pattern (ANA-10)."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.orm import Session

from heliopuddle.server.database.orm import AnalysisRowSet, Project, utcnow
from heliopuddle.server.schemas import AnalysisRow, AnalysisRows


def get_display_rows(session: Session, project_id: int) -> AnalysisRows:
    """The rows that were set for the project; none if it shows one per pattern."""
    found = session.get(AnalysisRowSet, project_id)
    if found is None:
        return AnalysisRows()
    return AnalysisRows(
        rows=[AnalysisRow.model_validate(row) for row in found.rows],
        updated_at=found.updated_at,
        updated_by=found.updated_by,
    )


def set_display_rows(
    session: Session, project_id: int, rows: Sequence[AnalysisRow], user: str | None
) -> None:
    """Replace the project's rows; without any, it goes back to one per pattern."""
    # Lock the project, since the first rows have no row of their own to lock.
    session.get(Project, project_id, with_for_update={"key_share": True}, populate_existing=True)
    found = session.get(AnalysisRowSet, project_id)
    if not rows:
        if found is not None:
            session.delete(found)
        return
    if found is None:
        found = AnalysisRowSet(project_id=project_id)
        session.add(found)
    found.rows = [row.model_dump() for row in rows]
    found.updated_at, found.updated_by = utcnow(), user
