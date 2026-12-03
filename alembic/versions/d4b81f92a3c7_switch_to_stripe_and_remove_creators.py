"""Switch payment schema to Stripe and retire PayPal and creator referrals.

Revision ID: d4b81f92a3c7
Revises: f27a14d3e086
"""

import sqlalchemy as sa
from alembic import op

revision = "d4b81f92a3c7"
down_revision = "f27a14d3e086"
branch_labels = None
depends_on = None


def _drop_columns_with_dependencies(table_name: str, columns: list[str]) -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    existing_cols = {c["name"] for c in insp.get_columns(table_name)}
    present_cols = [c for c in columns if c in existing_cols]
    if not present_cols:
        return
    target_cols = set(present_cols)

    for idx in insp.get_indexes(table_name):
        idx_name = idx.get("name")
        idx_cols = set(idx.get("column_names") or [])
        if idx_name and not idx.get("duplicates_constraint") and (idx_cols & target_cols):
            op.drop_index(idx_name, table_name=table_name)

    insp = sa.inspect(bind)
    fks_to_drop = [
        fk["name"]
        for fk in insp.get_foreign_keys(table_name)
        if fk.get("name") and (set(fk.get("constrained_columns") or []) & target_cols)
    ]
    uqs_to_drop = [
        uq["name"]
        for uq in insp.get_unique_constraints(table_name)
        if uq.get("name") and (set(uq.get("column_names") or []) & target_cols)
    ]

    with op.batch_alter_table(table_name) as batch:
        for fk_name in fks_to_drop:
            batch.drop_constraint(fk_name, type_="foreignkey")
        for uq_name in uq_name_list(uqs_to_drop):
            batch.drop_constraint(uq_name, type_="unique")
        for col in present_cols:
            batch.drop_column(col)


def uq_name_list(names: list[str]) -> list[str]:
    return [n for n in names if n]


def upgrade() -> None:
    bind = op.get_bind()

    orders_tbl = sa.table(
        "orders",
        sa.column("id", sa.String),
        sa.column("order_type", sa.String),
        sa.column("status", sa.String),
        sa.column("inventory_reserved", sa.Boolean),
    )
    order_items_tbl = sa.table(
        "order_items",
        sa.column("order_id", sa.String),
        sa.column("model_type", sa.String),
    )
    stock_tbl = sa.table(
        "model_sales_limits",
        sa.column("model_type", sa.String),
        sa.column("order_type", sa.String),
        sa.column("stock", sa.Integer),
    )

    reserved_counts = bind.execute(
        sa.select(order_items_tbl.c.model_type, sa.func.count().label("cnt"))
        .select_from(
            order_items_tbl.join(orders_tbl, orders_tbl.c.id == order_items_tbl.c.order_id)
        )
        .where(
            orders_tbl.c.order_type == "print",
            orders_tbl.c.status == "pending_payment",
            orders_tbl.c.inventory_reserved == sa.true(),
        )
        .group_by(order_items_tbl.c.model_type)
    ).fetchall()
    for model_type, cnt in reserved_counts:
        bind.execute(
            stock_tbl.update()
            .where(
                stock_tbl.c.model_type == model_type,
                stock_tbl.c.order_type == "print",
            )
            .values(stock=stock_tbl.c.stock + int(cnt))
        )

    op.execute(sa.text("DELETE FROM forum_notifications WHERE order_id IS NOT NULL"))
    op.execute(sa.text("DELETE FROM order_items"))
    op.execute(sa.text("DELETE FROM orders"))
    op.execute(sa.text("DELETE FROM external_ledger_entries WHERE provider = 'paypal'"))
    op.execute(sa.text("DELETE FROM ledger_sync_runs WHERE provider = 'paypal'"))
    user_col_names = {c["name"] for c in sa.inspect(bind).get_columns("users")}
    if "subscription_cancel_requested_at" in user_col_names:
        op.execute(sa.text("UPDATE users SET subscription_cancel_requested_at = NULL"))

    op.drop_table("creator_payout_events")
    op.drop_table("creator_payouts")
    op.drop_table("user_creator_referrals")
    op.drop_table("creator_codes")
    op.drop_table("paypal_subscriptions")

    _drop_columns_with_dependencies(
        "users",
        ["is_creator", "paypal_subscription_id", "paypal_subscription_status"],
    )
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("stripe_customer_id", sa.String(100), nullable=True))
        batch.add_column(sa.Column("stripe_subscription_id", sa.String(100), nullable=True))
        batch.add_column(sa.Column("stripe_subscription_status", sa.String(50), nullable=True))
    op.create_index("ix_users_stripe_customer_id", "users", ["stripe_customer_id"], unique=True)
    op.create_index("ix_users_stripe_subscription_id", "users", ["stripe_subscription_id"], unique=True)

    _drop_columns_with_dependencies(
        "orders",
        [
            "creator_code",
            "creator_user_id",
            "creator_snapshot",
            "creator_commission",
            "creator_commission_cents",
            "paypal_order_id",
            "paypal_capture_id",
            "paypal_refund_id",
        ],
    )
    with op.batch_alter_table("orders") as batch:
        batch.add_column(sa.Column("stripe_checkout_session_id", sa.String(120), nullable=True))
        batch.add_column(sa.Column("stripe_payment_intent_id", sa.String(120), nullable=True))
        batch.add_column(sa.Column("stripe_charge_id", sa.String(120), nullable=True))
        batch.add_column(sa.Column("stripe_refund_id", sa.String(120), nullable=True))
        batch.add_column(sa.Column("shipping_carrier", sa.String(100), nullable=True))
    op.create_index(
        "ix_orders_stripe_checkout_session_id",
        "orders",
        ["stripe_checkout_session_id"],
        unique=True,
    )
    op.create_index(
        "ix_orders_stripe_payment_intent_id",
        "orders",
        ["stripe_payment_intent_id"],
    )
    op.create_index(
        "uq_orders_stripe_refund_id",
        "orders",
        ["stripe_refund_id"],
        unique=True,
    )

    op.create_table(
        "stripe_subscriptions",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column("user_id", sa.String(16), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stripe_subscription_id", sa.String(100), unique=True, nullable=True),
        sa.Column("stripe_checkout_session_id", sa.String(120), unique=True, nullable=True),
        sa.Column("stripe_customer_id", sa.String(100), nullable=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("price_id", sa.String(100), nullable=True),
        sa.Column("request_id", sa.String(64), unique=True, nullable=True),
        sa.Column("return_url", sa.Text(), nullable=True),
        sa.Column("checkout_url", sa.Text(), nullable=True),
        sa.Column("cancel_at_period_end", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("create_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(100), nullable=True),
    )
    op.create_index("ix_stripe_subscriptions_user_id", "stripe_subscriptions", ["user_id"])
    op.create_index("ix_stripe_subscriptions_next_check_at", "stripe_subscriptions", ["next_check_at"])


def downgrade() -> None:
    op.drop_table("stripe_subscriptions")

    _drop_columns_with_dependencies(
        "orders",
        [
            "stripe_checkout_session_id",
            "stripe_payment_intent_id",
            "stripe_charge_id",
            "stripe_refund_id",
            "shipping_carrier",
        ],
    )
    with op.batch_alter_table("orders") as batch:
        batch.add_column(sa.Column("creator_code", sa.String(32), nullable=True))
        batch.add_column(sa.Column("creator_user_id", sa.String(16), nullable=True))
        batch.add_column(sa.Column("creator_snapshot", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("creator_commission", sa.Float(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("creator_commission_cents", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("paypal_order_id", sa.String(100), nullable=True))
        batch.add_column(sa.Column("paypal_capture_id", sa.String(100), nullable=True))
        batch.add_column(sa.Column("paypal_refund_id", sa.String(100), nullable=True))
        batch.create_foreign_key("fk_orders_creator_user", "users", ["creator_user_id"], ["id"])
    op.create_index("ix_orders_creator_code", "orders", ["creator_code"])
    op.create_index("ix_orders_creator_user_id", "orders", ["creator_user_id"])
    op.create_index("ix_orders_paypal_order_id", "orders", ["paypal_order_id"], unique=True)
    op.create_index("uq_orders_paypal_refund_id", "orders", ["paypal_refund_id"], unique=True)

    _drop_columns_with_dependencies(
        "users",
        ["stripe_customer_id", "stripe_subscription_id", "stripe_subscription_status"],
    )
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("is_creator", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("paypal_subscription_id", sa.String(100), nullable=True))
        batch.add_column(sa.Column("paypal_subscription_status", sa.String(50), nullable=True))
    op.create_index("ix_users_paypal_subscription_id", "users", ["paypal_subscription_id"], unique=True)

    op.create_table(
        "paypal_subscriptions",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column("user_id", sa.String(16), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("paypal_id", sa.String(100), unique=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("plan_id", sa.String(100)),
        sa.Column("request_id", sa.String(38), unique=True),
        sa.Column("return_url", sa.Text()),
        sa.Column("approval_url", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("create_requested_at", sa.DateTime(timezone=True)),
        sa.Column("provider_updated_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True)),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        sa.Column("next_check_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.String(100)),
    )
    op.create_index("ix_paypal_subscriptions_user_id", "paypal_subscriptions", ["user_id"])
    op.create_index("ix_paypal_subscriptions_next_check_at", "paypal_subscriptions", ["next_check_at"])
