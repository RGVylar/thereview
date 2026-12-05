"""add sessions.is_test (dry-run sessions that consume nothing)

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-05

A test session plays real memes but never marks them reviewed, never deletes
their downloads and never locks them away from a real session, so the same
memes can be replayed while trying things out.

Guarded by an inspector check in both directions: dev databases get the
column from create_all at startup, so it may already be there.
"""

from alembic import op
import sqlalchemy as sa

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def _has_column(name: str) -> bool:
    bind = op.get_bind()
    columns = sa.inspect(bind).get_columns("sessions")
    return any(column["name"] == name for column in columns)


def upgrade() -> None:
    if not _has_column("is_test"):
        op.add_column(
            "sessions",
            sa.Column(
                "is_test",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
        )


def downgrade() -> None:
    if _has_column("is_test"):
        op.drop_column("sessions", "is_test")
