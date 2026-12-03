"""Require confirmation of existing Google-linked public profiles.

Revision ID: f27a14d3e086
Revises: a81e6f73c029
"""

import sqlalchemy as sa
from alembic import op

revision = "f27a14d3e086"
down_revision = "a81e6f73c029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("confirmed_google_picture", sa.String(500), nullable=True))
    # The old schema did not track the source of existing nicknames or the
    # particular Google photo a user saw when selecting their public avatar.
    op.execute(sa.text("""
        UPDATE users
        SET profile_setup_completed = FALSE, avatar_source = 'default'
        WHERE google_id IS NOT NULL OR picture IS NOT NULL
    """))


def downgrade() -> None:
    op.drop_column("users", "confirmed_google_picture")
