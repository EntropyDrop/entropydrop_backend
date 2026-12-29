"""Retire saved addresses after rolling out the Checkout shipping readers.

Revision ID: c6f30da84279
Revises: 7e20c67bd05e
"""
import sqlalchemy as sa
from alembic import op

revision = "c6f30da84279"
down_revision = "7e20c67bd05e"
branch_labels = None
depends_on = None


def upgrade():
    # Contract migration. Drain older API and background tasks before running.
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        connection.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
    # Never infer a historical shipping destination from a mutable profile.
    # Earlier releases froze it on each order. Fail closed if that did not happen.
    orders = sa.table("orders", sa.column("address_id"), sa.column("address_snapshot", sa.JSON()))
    linked = sa.select(orders.c.address_snapshot).where(orders.c.address_id.is_not(None))
    for snapshot in connection.scalars(linked):
        if not isinstance(snapshot, dict) or not snapshot.get("detail_address"):
            raise RuntimeError("Missing shipping snapshot on a linked order. Verify it before retiring saved addresses.")
    op.drop_index("ix_orders_address_id", table_name="orders")
    op.drop_column("orders", "address_id")
    op.drop_column("orders", "shipping_source")
    op.drop_table("shipping_addresses")


def downgrade():
    # Restore the previous schema only. Do not turn orders into reusable addresses.
    op.create_table(
        "shipping_addresses",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("user_id", sa.String(16), nullable=False),
        sa.Column("recipient_name", sa.String(300), nullable=False, server_default=""),
        sa.Column("country", sa.String(100), nullable=False),
        sa.Column("phone", sa.String(50), nullable=False),
        sa.Column("zip_code", sa.String(20), nullable=False),
        sa.Column("state", sa.String(100), nullable=False),
        sa.Column("city", sa.String(100), nullable=False),
        sa.Column("detail_address", sa.Text, nullable=False),
        sa.Column("is_default", sa.Boolean),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_shipping_addresses_id", "shipping_addresses", ["id"])
    op.create_index("ix_shipping_addresses_user_id", "shipping_addresses", ["user_id"])
    op.add_column("orders", sa.Column("address_id", sa.String(16), nullable=True))
    op.create_index("ix_orders_address_id", "orders", ["address_id"])
    op.add_column("orders", sa.Column("shipping_source", sa.String(20), nullable=False, server_default="address_book"))
