"""index file (project_id, path_lower)

Revision ID: 0004
Revises: 0003

A write refuses a path that differs from a live file's only in letter case
(API-24); this index keeps that lookup from scanning the project's files.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add ``ix_file_project_path_lower``."""
    op.create_index("ix_file_project_path_lower", "file", ["project_id", "path_lower"])


def downgrade() -> None:
    """Drop ``ix_file_project_path_lower``."""
    op.drop_index("ix_file_project_path_lower", table_name="file")
