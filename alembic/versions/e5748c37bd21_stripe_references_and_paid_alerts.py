"""Keep opaque Stripe references intact and track unfulfilled digital payments.

Revision ID: e5748c37bd21
Revises: f4b813c659ad
"""
from alembic import op
import sqlalchemy as sa


revision = "e5748c37bd21"
down_revision = "f4b813c659ad"
branch_labels = None
depends_on = None

# Keep this migration independent of future changes to the runtime models.
_LENGTHS = {
    "users": {"stripe_customer_id": (100, 255)},
    "digital_checkouts": {"stripe_checkout_session_id": (120, 255)},
    "orders": {name: (120, 255) for name in (
        "stripe_checkout_session_id", "stripe_payment_intent_id", "stripe_charge_id",
        "stripe_refund_id", "stripe_invoice_id",
    )},
    "stripe_webhook_events": {name: (120, 255) for name in ("account", "event_id", "object_id")},
    "credit_logs": {"source": (128, 512), "idempotency_key": (180, 512)},
}


def _resize(*, downgrade=False):
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    for table, columns in _LENGTHS.items():
        with op.batch_alter_table(table) as batch:
            for column, (old, new) in columns.items():
                before, after = (new, old) if downgrade else (old, new)
                batch.alter_column(column, existing_type=sa.String(before), type_=sa.String(after))


def upgrade():
    _resize()
    op.add_column("digital_checkouts", sa.Column("paid_observed_at", sa.DateTime(timezone=True)))
    op.add_column("digital_checkouts", sa.Column("alert_sent_at", sa.DateTime(timezone=True)))
    op.create_index("ix_digital_checkouts_paid", "digital_checkouts", ["state", "paid_observed_at"],
                    postgresql_where=sa.text("paid_observed_at IS NOT NULL"))


def downgrade():
    connection = op.get_bind()
    # A rolling application rollback can leave this additive migration in place.
    for table, columns in _LENGTHS.items():
        for column, (old, _) in columns.items():
            if connection.scalar(sa.text(f"SELECT 1 FROM {table} WHERE length({column}) > {old} LIMIT 1")):
                raise RuntimeError(f"Downgrade would truncate {table}.{column}")
    if connection.scalar(sa.text(
        "SELECT 1 FROM digital_checkouts WHERE paid_observed_at IS NOT NULL "
        "AND state NOT IN ('fulfilled', 'refunded', 'dispute_lost') LIMIT 1"
    )):
        raise RuntimeError("Resolve outstanding paid checkouts before downgrading")
    _resize(downgrade=True)
    op.drop_index("ix_digital_checkouts_paid", table_name="digital_checkouts")
    for name in ("alert_sent_at", "paid_observed_at"):
        op.drop_column("digital_checkouts", name)
