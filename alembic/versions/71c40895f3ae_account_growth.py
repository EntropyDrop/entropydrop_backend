"""Limited registration channel and D1/D7 observations. No historical backfill."""
import sqlalchemy as sa
from alembic import op

revision = "71c40895f3ae"
down_revision = "e84072da9c35"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "account_growth",
        sa.Column("user_id", sa.String(16), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("returned_d1", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("returned_d7", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade():
    op.drop_table("account_growth")
