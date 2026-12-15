"""storage_location.project_subfolder and pattern hashes

Revision ID: 0005
Revises: 0004

``path_prefix`` is renamed ``project_subfolder`` (values kept, STO-23), and the
hash of the configured file patterns and of the patterns the catalogue was
last pruned to are added (STO-26). ``''`` means no patterns, so an upgrade
with none configured prunes and adopts nothing. ``move_destination_id`` gets an
index: the prune phase (SVC-32) asks, per copy, whether a move names it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Rename ``path_prefix`` and add the two pattern hash columns."""
    with op.batch_alter_table("storage_location", schema=None) as batch_op:
        batch_op.alter_column(
            "path_prefix",
            new_column_name="project_subfolder",
            existing_type=sa.String(length=1024),
            existing_nullable=False,
            existing_server_default="",
        )
        batch_op.add_column(
            sa.Column("file_patterns_hash", sa.String(length=64), nullable=False, server_default="")
        )
        batch_op.add_column(
            sa.Column(
                "patterns_applied_hash", sa.String(length=64), nullable=False, server_default=""
            )
        )
    op.create_index(
        "ix_file_storage_location_move_destination_id",
        "file_storage_location",
        ["move_destination_id"],
    )


def downgrade() -> None:
    """Drop the index and hash columns and rename ``project_subfolder`` back."""
    op.drop_index(
        "ix_file_storage_location_move_destination_id", table_name="file_storage_location"
    )
    with op.batch_alter_table("storage_location", schema=None) as batch_op:
        batch_op.drop_column("patterns_applied_hash")
        batch_op.drop_column("file_patterns_hash")
        batch_op.alter_column(
            "project_subfolder",
            new_column_name="path_prefix",
            existing_type=sa.String(length=1024),
            existing_nullable=False,
            existing_server_default="",
        )
