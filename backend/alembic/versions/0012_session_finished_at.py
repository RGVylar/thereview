"""add sessions.finished_at (how long the review ran)

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-06

/finish stamps it, and with started_at it is the length of the review, which
was the one thing nobody could look up afterwards.

Left NULL for sessions that finished before this existed: their end was never
recorded and guessing it from the last vote would be a number we made up.

Guarded by an inspector check in both directions: dev databases get the
column from create_all at startup, so it may already be there.
"""

from alembic import op
import sqlalchemy as sa

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def _has_column(name: str) -> bool:
    bind = op.get_bind()
    columns = sa.inspect(bind).get_columns("sessions")
    return any(column["name"] == name for column in columns)


def upgrade() -> None:
    if not _has_column("finished_at"):
        op.add_column(
            "sessions",
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    if _has_column("finished_at"):
        op.drop_column("sessions", "finished_at")
