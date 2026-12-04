"""add sessions.advance_mode (vote | free)

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-04

The column was previously created by an ALTER TABLE in main.py, so it may
already exist in databases that ran that code. Both directions are therefore
guarded by an inspector check and are safe to run on any existing database.
"""

from alembic import op
import sqlalchemy as sa

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def _has_column(name: str) -> bool:
    bind = op.get_bind()
    columns = sa.inspect(bind).get_columns("sessions")
    return any(column["name"] == name for column in columns)


def upgrade() -> None:
    if not _has_column("advance_mode"):
        op.add_column(
            "sessions",
            sa.Column("advance_mode", sa.String(20), nullable=False, server_default="vote"),
        )


def downgrade() -> None:
    if _has_column("advance_mode"):
        op.drop_column("sessions", "advance_mode")
