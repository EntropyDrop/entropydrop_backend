"""Track in-flight order checkout ownership and independent payment reversals."""
from alembic import op
import sqlalchemy as sa

revision = "c0b9a4df617e"
down_revision = "9b3f6c2e1d4a"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("pro_credit_schedule", sa.JSON(), nullable=True))
    op.add_column("orders", sa.Column("checkout_attempt_id", sa.String(32), nullable=True))
    op.add_column("orders", sa.Column("payment_review_state", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("orders", "payment_review_state")
    op.drop_column("orders", "checkout_attempt_id")
    op.drop_column("users", "pro_credit_schedule")
