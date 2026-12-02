"""Keep Google profile data private unless the user selects it.

Revision ID: a81e6f73c029
Revises: d7a2f93e5b14
"""

import sqlalchemy as sa
from alembic import op

revision = "a81e6f73c029"
down_revision = "d7a2f93e5b14"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("google_name", sa.String(100), nullable=True))
    op.add_column("users", sa.Column("avatar_source", sa.String(10), server_default="default", nullable=False))
    op.add_column("users", sa.Column("profile_setup_completed", sa.Boolean(), server_default=sa.true(), nullable=False))


def downgrade() -> None:
    op.drop_column("users", "profile_setup_completed")
    op.drop_column("users", "avatar_source")
    op.drop_column("users", "google_name")
