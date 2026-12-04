"""Add Pro-only Credits redemption fields to orders and update Cute DIY Kit price to $15 USD.

Revision ID: c7a2d9e41b05
Revises: 9b4e1f7c2a80
Create Date: 2026-12-04 18:30:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c7a2d9e41b05"
down_revision: Union[str, Sequence[str], None] = "9b4e1f7c2a80"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "orders" in tables:
        order_cols = {c["name"] for c in inspector.get_columns("orders")}
        if "payment_method" not in order_cols:
            op.add_column(
                "orders",
                sa.Column("payment_method", sa.String(length=20), nullable=False, server_default="usd"),
            )
        if "credits_charged" not in order_cols:
            op.add_column(
                "orders",
                sa.Column("credits_charged", sa.Integer(), nullable=False, server_default="0"),
            )
        if "credits_refunded" not in order_cols:
            op.add_column(
                "orders",
                sa.Column("credits_refunded", sa.Boolean(), nullable=False, server_default=sa.false()),
            )

    if "model_sales_limits" in tables:
        op.execute(
            sa.text(
                "UPDATE model_sales_limits SET price = 15.0 "
                "WHERE model_type = 'Cute DIY Kit' AND order_type = 'print'"
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "orders" in tables:
        order_cols = {c["name"] for c in inspector.get_columns("orders")}
        if "credits_refunded" in order_cols:
            op.drop_column("orders", "credits_refunded")
        if "credits_charged" in order_cols:
            op.drop_column("orders", "credits_charged")
        if "payment_method" in order_cols:
            op.drop_column("orders", "payment_method")
