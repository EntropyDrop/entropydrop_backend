"""Record checkout attempts, settled tax, paid invoices and Stripe event receipts.

Revision ID: f4b813c659ad
Revises: c6f30da84279
"""
import sqlalchemy as sa
from alembic import op

revision = "f4b813c659ad"
down_revision = "c6f30da84279"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("digital_checkouts", sa.Column("request_key", sa.String(64)))
    op.add_column("digital_checkouts", sa.Column("request_snapshot", sa.JSON()))
    op.create_index("uq_digital_checkout_attempt", "digital_checkouts", ["user_id", "request_key"], unique=True)
    op.add_column("orders", sa.Column("stripe_tax_cents", sa.Integer()))
    op.add_column("orders", sa.Column("stripe_tax_behavior", sa.String(12)))
    op.add_column("orders", sa.Column("stripe_invoice_id", sa.String(120)))
    op.add_column("orders", sa.Column("stripe_invoice_paid_cents", sa.Integer()))
    op.create_index("ix_orders_stripe_invoice_id", "orders", ["stripe_invoice_id"], unique=True)
    op.create_table(
        "stripe_webhook_events",
        sa.Column("livemode", sa.Boolean(), primary_key=True),
        sa.Column("account", sa.String(120), primary_key=True),
        sa.Column("event_id", sa.String(120), primary_key=True),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("object_id", sa.String(120)),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_stripe_events_state", "stripe_webhook_events", ["state", "updated_at"])


def downgrade():
    op.drop_table("stripe_webhook_events")
    op.drop_index("ix_orders_stripe_invoice_id", table_name="orders")
    for column in ("stripe_invoice_paid_cents", "stripe_invoice_id", "stripe_tax_behavior", "stripe_tax_cents"):
        op.drop_column("orders", column)
    op.drop_index("uq_digital_checkout_attempt", table_name="digital_checkouts")
    op.drop_column("digital_checkouts", "request_snapshot")
    op.drop_column("digital_checkouts", "request_key")
