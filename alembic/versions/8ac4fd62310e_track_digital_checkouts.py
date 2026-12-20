"""Persist digital checkout intents and the immediate Pro grant obligation."""
from alembic import op
import sqlalchemy as sa

revision = "8ac4fd62310e"
down_revision = "f4b8c2d91a30"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "digital_checkouts",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("user_id", sa.String(16), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stripe_checkout_session_id", sa.String(120), unique=True),
        sa.Column("product", sa.JSON(), nullable=False),
        sa.Column("creation_params", sa.JSON()),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.String(64)),
    )
    op.create_index("ix_digital_checkouts_user_id", "digital_checkouts", ["user_id"])
    op.create_index("ix_digital_checkouts_due", "digital_checkouts", ["state", "next_check_at"])
    op.add_column("orders", sa.Column("pro_grant_snapshot", sa.JSON()))
    # "Stripe: " plus the longest supported 120-character checkout ID.
    with op.batch_alter_table("credit_logs") as batch:
        batch.alter_column("source", existing_type=sa.String(100), type_=sa.String(128))


def downgrade():
    with op.batch_alter_table("credit_logs") as batch:
        batch.alter_column("source", existing_type=sa.String(128), type_=sa.String(100))
    op.drop_column("orders", "pro_grant_snapshot")
    op.drop_table("digital_checkouts")
