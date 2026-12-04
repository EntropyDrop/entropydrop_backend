"""Remove auto-renewing Stripe subscription schema and add rolling Pro credit grant schedule.

Revision ID: 9b4e1f7c2a80
Revises: d4b81f92a3c7
Create Date: 2026-12-04 17:15:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "9b4e1f7c2a80"
down_revision: Union[str, Sequence[str], None] = "d4b81f92a3c7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_names(inspector) -> set[str]:
    return set(inspector.get_table_names())


def _column_names(inspector, table: str) -> set[str]:
    return {col["name"] for col in inspector.get_columns(table)} if table in _table_names(inspector) else set()


def _index_names(inspector, table: str) -> set[str]:
    return {idx["name"] for idx in inspector.get_indexes(table)} if table in _table_names(inspector) else set()


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = _table_names(inspector)

    if "stripe_subscriptions" in tables:
        op.drop_table("stripe_subscriptions")

    if "users" in tables:
        user_cols = _column_names(inspector, "users")
        user_indexes = _index_names(inspector, "users")

        if "pro_credit_next_grant_at" not in user_cols:
            op.add_column(
                "users",
                sa.Column("pro_credit_next_grant_at", sa.DateTime(timezone=True), nullable=True),
            )
        if "ix_users_pro_credit_next_grant_at" not in user_indexes:
            op.create_index(
                "ix_users_pro_credit_next_grant_at",
                "users",
                ["pro_credit_next_grant_at"],
                unique=False,
            )
        if "pro_credit_grants_remaining" not in user_cols:
            op.add_column(
                "users",
                sa.Column(
                    "pro_credit_grants_remaining",
                    sa.Integer(),
                    nullable=False,
                    server_default="0",
                ),
            )

        if "ix_users_stripe_subscription_id" in user_indexes:
            op.drop_index("ix_users_stripe_subscription_id", table_name="users")

        drop_cols = [
            col
            for col in (
                "stripe_subscription_id",
                "stripe_subscription_status",
                "subscription_cancel_requested_at",
            )
            if col in user_cols
        ]
        if drop_cols:
            with op.batch_alter_table("users") as batch_op:
                for col in drop_cols:
                    batch_op.drop_column(col)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = _table_names(inspector)

    if "users" in tables:
        user_cols = _column_names(inspector, "users")
        user_indexes = _index_names(inspector, "users")

        if "ix_users_pro_credit_next_grant_at" in user_indexes:
            op.drop_index("ix_users_pro_credit_next_grant_at", table_name="users")

        with op.batch_alter_table("users") as batch_op:
            for col in ("pro_credit_next_grant_at", "pro_credit_grants_remaining"):
                if col in user_cols:
                    batch_op.drop_column(col)
            if "stripe_subscription_id" not in user_cols:
                batch_op.add_column(sa.Column("stripe_subscription_id", sa.String(length=100), nullable=True))
            if "stripe_subscription_status" not in user_cols:
                batch_op.add_column(sa.Column("stripe_subscription_status", sa.String(length=50), nullable=True))
            if "subscription_cancel_requested_at" not in user_cols:
                batch_op.add_column(
                    sa.Column("subscription_cancel_requested_at", sa.DateTime(timezone=True), nullable=True)
                )

        op.create_index("ix_users_stripe_subscription_id", "users", ["stripe_subscription_id"], unique=True)

    if "stripe_subscriptions" not in tables:
        op.create_table(
            "stripe_subscriptions",
            sa.Column("id", sa.String(length=100), primary_key=True),
            sa.Column("user_id", sa.String(length=16), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("stripe_subscription_id", sa.String(length=100), unique=True, nullable=True),
            sa.Column("stripe_checkout_session_id", sa.String(length=120), unique=True, nullable=True),
            sa.Column("stripe_customer_id", sa.String(length=100), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="CREATE_PENDING"),
            sa.Column("price_id", sa.String(length=100), nullable=True),
            sa.Column("request_id", sa.String(length=64), unique=True, nullable=True),
            sa.Column("return_url", sa.Text(), nullable=True),
            sa.Column("checkout_url", sa.Text(), nullable=True),
            sa.Column("cancel_at_period_end", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("create_requested_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("provider_updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.String(length=100), nullable=True),
        )
