"""normalise existing meme URLs to their canonical form

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-04

Writes now go through app.urlnorm.canonical_url, so rows stored before that
would never match a freshly imported duplicate.  This rewrites them.

Rows whose canonical form is already taken by another meme of the same user
are left untouched: updating them would violate UNIQUE(user_id, url), and
merging them would mean deleting a meme that votes and sessions point at.
"""

from alembic import op
import sqlalchemy as sa

from app.urlnorm import canonical_url

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, user_id, url FROM memes")).fetchall()

    taken = {(row.user_id, row.url) for row in rows}
    updated = 0
    collisions: list[str] = []

    for row in rows:
        new_url = canonical_url(row.url)
        if new_url == row.url:
            continue
        if (row.user_id, new_url) in taken:
            collisions.append(f"meme {row.id} (user {row.user_id}): {row.url}")
            continue
        bind.execute(
            sa.text("UPDATE memes SET url = :url WHERE id = :id"),
            {"url": new_url, "id": row.id},
        )
        taken.discard((row.user_id, row.url))
        taken.add((row.user_id, new_url))
        updated += 1

    print(f"[0009] canonical URLs: {updated} rewritten, {len(collisions)} left as duplicates")
    for line in collisions:
        print(f"[0009]   duplicate: {line}")


def downgrade() -> None:
    """No-op: the original URLs are gone and the canonical ones still resolve."""
