"""index_progress: one unfinished index per storage location, with its live progress

Revision ID: 0006
Revises: 0005

The full and incremental indexes became one (docs/design/indexing.md), so the
incremental columns go and the full ones are renamed. An unfinished full index
that was still listing files continues where it stopped; one in a later step
(a ``//`` cursor) starts again. A copy the index could not read keeps the reason
(``file_storage_location.problem``).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TIME = sa.DateTime(timezone=True)
_NEW = (
    ("last_result", sa.JSON()),
    ("last_all_result", sa.JSON()),
    ("expected_files", sa.BigInteger()),
    ("pass_scope", sa.String(length=16)),
    ("phase", sa.String(length=16)),
    ("counts", sa.JSON()),
    ("problems", sa.JSON()),
    ("status", sa.String(length=16)),
    ("run_started_at", _TIME),
    ("flow_run_id", sa.String(length=36)),
    ("updated_at", _TIME),
    ("error", sa.String(length=1000)),
)
_GONE = (
    ("last_incremental_at", _TIME),
    ("incremental_started_at", _TIME),
    ("incremental_since", _TIME),
    ("incremental_cursor_path", sa.String(length=2048)),
    ("incremental_cursor_at", _TIME),
    ("incremental_cursor_id", sa.BigInteger()),
)


def _rename(batch_op, old: str, new: str, type_: sa.types.TypeEngine) -> None:
    batch_op.alter_column(old, new_column_name=new, existing_type=type_, existing_nullable=True)


def upgrade() -> None:
    """Rename the full-index columns, add the progress ones, drop the incremental ones."""
    op.add_column("file_storage_location", sa.Column("problem", sa.String(300), nullable=True))
    with op.batch_alter_table("index_progress", schema=None) as batch_op:
        _rename(batch_op, "full_started_at", "pass_started_at", _TIME)
        _rename(batch_op, "full_cursor_path", "cursor", sa.String(length=2048))
        batch_op.add_column(sa.Column("runs", sa.Integer(), nullable=False, server_default="0"))
        for name, type_ in _NEW:
            batch_op.add_column(sa.Column(name, type_, nullable=True))
        for name, _ in _GONE:
            batch_op.drop_column(name)
    op.execute(
        "UPDATE index_progress SET pass_started_at = NULL, cursor = NULL "
        "WHERE cursor IS NULL OR cursor = '' OR cursor LIKE '//%'"
    )
    op.execute(
        "UPDATE index_progress SET pass_scope = 'all', phase = 'files', status = 'waiting' "
        "WHERE pass_started_at IS NOT NULL"
    )


def downgrade() -> None:
    """Restore the full and incremental columns; an unfinished index is forgotten."""
    op.execute("UPDATE index_progress SET pass_started_at = NULL, cursor = NULL")
    with op.batch_alter_table("index_progress", schema=None) as batch_op:
        for name, type_ in _GONE:
            batch_op.add_column(sa.Column(name, type_, nullable=True))
        for name, _ in _NEW:
            batch_op.drop_column(name)
        batch_op.drop_column("runs")
        _rename(batch_op, "pass_started_at", "full_started_at", _TIME)
        _rename(batch_op, "cursor", "full_cursor_path", sa.String(length=2048))
    with op.batch_alter_table("file_storage_location", schema=None) as batch_op:
        batch_op.drop_column("problem")
