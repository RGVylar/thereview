"""key media_cache by meme instead of session, and backfill pending downloads

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-04

Downloads used to belong to a session: rows were keyed (session_id, meme_id)
and files lived in media/<session>/<meme>.mp4, so the same video was fetched
again for every session and thrown away when one finished.  They now belong to
the meme and are fetched when it is added.

media_cache is a cache, so the table is simply recreated rather than migrated,
and the old files — named after sessions — are deleted.  Everything that still
matters is queued again below and downloaded by the re-queue on startup.
"""

import shutil

from alembic import op
import sqlalchemy as sa

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def _recreate(unique_on: list[str]) -> None:
    op.drop_table("media_cache")
    op.create_table(
        "media_cache",
        sa.Column("id", sa.Integer(), primary_key=True),
        *(
            [sa.Column("session_id", sa.Integer(),
                       sa.ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False)]
            if "session_id" in unique_on else []
        ),
        sa.Column("meme_id", sa.Integer(),
                  sa.ForeignKey("memes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("metadata", sa.Text(), nullable=True),
        sa.UniqueConstraint(*unique_on, name="uq_media_" + "_".join(unique_on)),
    )


def upgrade() -> None:
    from app.downloader import MEDIA_ROOT, is_downloadable

    _recreate(["meme_id"])

    shutil.rmtree(MEDIA_ROOT, ignore_errors=True)
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)

    # Queue every meme still waiting to be reviewed. Reviewed ones are never
    # shown again, so they are left alone. The re-queue in main.py picks these
    # up on the next startup and downloads them, six at a time.
    bind = op.get_bind()
    rows = bind.execute(
        sa.text("SELECT id, url FROM memes WHERE reviewed_at IS NULL")
    ).fetchall()
    queued = [row.id for row in rows if is_downloadable(row.url)]
    for meme_id in queued:
        bind.execute(
            sa.text("INSERT INTO media_cache (meme_id, status) VALUES (:id, 'pending')"),
            {"id": meme_id},
        )
    print(f"[0010] queued {len(queued)} downloads of {len(rows)} unreviewed memes")


def downgrade() -> None:
    from app.downloader import MEDIA_ROOT

    _recreate(["session_id", "meme_id"])
    shutil.rmtree(MEDIA_ROOT, ignore_errors=True)
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
