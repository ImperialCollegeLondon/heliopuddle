"""file_analysis: what is in each data file, and file_analysis_progress

Revision ID: 0007
Revises: 0006

See docs/design/analysis.md.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
_TIME = sa.DateTime(timezone=True)


def _count(name: str) -> sa.Column:
    return sa.Column(name, sa.Integer(), nullable=False, server_default="0")


def upgrade() -> None:
    """Create both tables."""
    op.create_table(
        "file_analysis",
        sa.Column("id", _ID, primary_key=True),
        sa.Column(
            "file_id", _ID, sa.ForeignKey("file.id", ondelete="CASCADE"),
            nullable=False, unique=True,
        ),
        sa.Column("indexed_date", _TIME, nullable=False, server_default=sa.func.now()),
        sa.Column("file_hash", sa.String(128), nullable=False),
        sa.Column("config_hash", sa.String(64), nullable=True),
        sa.Column("pattern", sa.String(1024), nullable=True),
        sa.Column("error", sa.String(300), nullable=True),
        sa.Column("notes", sa.JSON(), nullable=True),
        sa.Column("incomplete", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("record_count", sa.BigInteger(), nullable=True),
        sa.Column("first_timestamp", _TIME, nullable=True),
        sa.Column("last_timestamp", _TIME, nullable=True),
        sa.Column("has_gaps", sa.Boolean(), nullable=True),
        sa.Column("has_missing_data", sa.Boolean(), nullable=True),
        sa.Column("has_bad_data", sa.Boolean(), nullable=True),
        sa.Column("total_time_without_gaps", sa.Interval(), nullable=True),
        sa.Column("total_gap_duration", sa.Interval(), nullable=True),
        sa.Column("min_delta_between_timestamps", sa.Interval(), nullable=True),
        sa.Column("max_delta_between_timestamps", sa.Interval(), nullable=True),
        sa.Column("avg_delta_between_timestamps", sa.Interval(), nullable=True),
        sa.Column("median_delta_between_timestamps", sa.Interval(), nullable=True),
        sa.Column("gaps", sa.JSON(), nullable=True),
        _count("gap_count"),
        sa.Column("nan_gaps", sa.JSON(), nullable=True),
        _count("nan_gap_count"),
        sa.Column("missing_data_gaps", sa.JSON(), nullable=True),
        _count("missing_data_gap_count"),
        sa.Column("cdf_attributes", sa.JSON(), nullable=True),
        sa.Column("column_stats", sa.JSON(), nullable=True),
    )  # fmt: skip
    op.create_table(
        "file_analysis_progress",
        sa.Column("project_id", _ID, sa.ForeignKey("project.id"), primary_key=True),
        sa.Column("pass_started_at", _TIME, nullable=True),
        _count("runs"),
        _count("total"),
        sa.Column("position", sa.String(2048), nullable=True),
        sa.Column("counts", sa.JSON(), nullable=True),
        sa.Column("left_out", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(16), nullable=True),
        sa.Column("flow_run_id", sa.String(36), nullable=True),
        sa.Column("updated_at", _TIME, nullable=True),
        sa.Column("error", sa.String(1000), nullable=True),
        sa.Column("last_result", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    """Drop both tables; the files are analysed again after the next upgrade."""
    op.drop_table("file_analysis_progress")
    op.drop_table("file_analysis")
