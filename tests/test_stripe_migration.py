"""Verify Alembic migration d4b81f92a3c7 switches schema to Stripe and cleans up legacy data."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
import sqlalchemy as sa


def test_stripe_and_creator_cleanup_migration_preserves_users_credits_and_restores_holds(monkeypatch):
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/d4b81f92a3c7_switch_to_stripe_and_remove_creators.py"
    )
    spec = spec_from_file_location("stripe_switch_migration", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE users (
                id VARCHAR(16) PRIMARY KEY,
                email VARCHAR(100),
                credits INTEGER NOT NULL DEFAULT 0,
                is_creator BOOLEAN NOT NULL DEFAULT 0,
                paypal_subscription_id VARCHAR(100),
                paypal_subscription_status VARCHAR(30),
                subscription_cancel_requested_at TIMESTAMP
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE credit_logs (
                id VARCHAR(16) PRIMARY KEY,
                user_id VARCHAR(16),
                amount INTEGER NOT NULL,
                action VARCHAR(50) NOT NULL
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE model_sales_limits (
                id VARCHAR(16) PRIMARY KEY,
                model_type VARCHAR(100) NOT NULL,
                order_type VARCHAR(20) NOT NULL,
                stock INTEGER NOT NULL,
                price FLOAT NOT NULL
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE orders (
                id VARCHAR(16) PRIMARY KEY,
                user_id VARCHAR(16),
                order_type VARCHAR(20) NOT NULL,
                status VARCHAR(20) NOT NULL,
                inventory_reserved BOOLEAN NOT NULL DEFAULT 0,
                inventory_consumed BOOLEAN NOT NULL DEFAULT 0,
                paypal_order_id VARCHAR(100),
                paypal_capture_id VARCHAR(100),
                paypal_refund_id VARCHAR(100),
                paypal_shipping JSON,
                creator_code VARCHAR(32),
                creator_offer_version INTEGER,
                creator_discount_bps INTEGER NOT NULL DEFAULT 0,
                creator_commission_bps INTEGER NOT NULL DEFAULT 0,
                creator_commission FLOAT NOT NULL DEFAULT 0,
                creator_commission_cents INTEGER NOT NULL DEFAULT 0,
                shipping_source VARCHAR(20) NOT NULL DEFAULT 'paypal'
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE order_items (
                id VARCHAR(16) PRIMARY KEY,
                order_id VARCHAR(16) NOT NULL,
                model_type VARCHAR(100) NOT NULL,
                price FLOAT NOT NULL
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE forum_notifications (
                id VARCHAR(16) PRIMARY KEY,
                user_id VARCHAR(16) NOT NULL,
                type VARCHAR(30) NOT NULL,
                order_id VARCHAR(16)
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE external_ledger_entries (
                id VARCHAR(255) PRIMARY KEY,
                provider VARCHAR(30) NOT NULL,
                amount FLOAT NOT NULL
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE ledger_sync_runs (
                id VARCHAR(16) PRIMARY KEY,
                provider VARCHAR(30) NOT NULL,
                status VARCHAR(20) NOT NULL
            )
            """
        )
        for retired_table in (
            "creator_payout_events",
            "creator_payouts",
            "user_creator_referrals",
            "creator_codes",
            "paypal_subscriptions",
        ):
            conn.exec_driver_sql(f"CREATE TABLE {retired_table} (id VARCHAR(16) PRIMARY KEY)")
            conn.exec_driver_sql(f"INSERT INTO {retired_table} VALUES ('legacy-row')")

        conn.exec_driver_sql(
            "INSERT INTO users VALUES ('u1', 'keep@example.test', 135, 1, 'I-OLD-PAYPAL', 'ACTIVE', '2026-01-01T00:00:00Z')"
        )
        conn.exec_driver_sql("INSERT INTO credit_logs VALUES ('cl1', 'u1', 135, 'daily_login')")
        conn.exec_driver_sql(
            "INSERT INTO model_sales_limits VALUES ('m1', 'Cute DIY Kit', 'print', 298, 30.0)"
        )
        # Order 1: unconsumed reserved hold (2 kits) -> should restore stock back to 300!
        conn.exec_driver_sql(
            """
            INSERT INTO orders (id, user_id, order_type, status, inventory_reserved, inventory_consumed, paypal_order_id, creator_code)
            VALUES ('o_reserved', 'u1', 'print', 'pending_payment', 1, 0, 'OLD-PP-1', 'ALPHA')
            """
        )
        conn.exec_driver_sql("INSERT INTO order_items VALUES ('i1', 'o_reserved', 'Cute DIY Kit', 30.0)")
        conn.exec_driver_sql("INSERT INTO order_items VALUES ('i2', 'o_reserved', 'Cute DIY Kit', 30.0)")
        # Order 2: already consumed paid test order -> stock stays 300
        conn.exec_driver_sql(
            """
            INSERT INTO orders (id, user_id, order_type, status, inventory_reserved, inventory_consumed, paypal_order_id)
            VALUES ('o_paid', 'u1', 'print', 'paid', 0, 1, 'OLD-PP-2')
            """
        )
        conn.exec_driver_sql("INSERT INTO order_items VALUES ('i3', 'o_paid', 'Cute DIY Kit', 30.0)")
        conn.exec_driver_sql(
            "INSERT INTO forum_notifications VALUES ('n_order', 'u1', 'figure_approved', 'o_paid')"
        )
        conn.exec_driver_sql(
            "INSERT INTO forum_notifications VALUES ('n_forum', 'u1', 'comment_reply', NULL)"
        )
        conn.exec_driver_sql("INSERT INTO external_ledger_entries VALUES ('pp:1', 'paypal', 19.01)")
        conn.exec_driver_sql("INSERT INTO external_ledger_entries VALUES ('aws:1', 'aws', -3.42)")
        conn.exec_driver_sql("INSERT INTO ledger_sync_runs VALUES ('r_pp', 'paypal', 'ok')")
        conn.exec_driver_sql("INSERT INTO ledger_sync_runs VALUES ('r_aws', 'aws', 'ok')")

        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(conn)))
        migration.upgrade()

        inspector = sa.inspect(conn)
        tables = set(inspector.get_table_names())
        for retired in (
            "creator_payout_events",
            "creator_payouts",
            "user_creator_referrals",
            "creator_codes",
            "paypal_subscriptions",
        ):
            assert retired not in tables
        assert "stripe_subscriptions" in tables

        # User & credit balances preserved; Stripe columns present; PayPal columns dropped
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        assert {"stripe_customer_id", "stripe_subscription_id", "stripe_subscription_status"} <= user_cols
        assert "paypal_subscription_id" not in user_cols
        assert conn.exec_driver_sql("SELECT credits FROM users WHERE id = 'u1'").scalar_one() == 135
        assert conn.exec_driver_sql("SELECT count(*) FROM credit_logs").scalar_one() == 1

        # Inventory hold restored, test orders wiped, Stripe columns added
        assert conn.exec_driver_sql("SELECT stock FROM model_sales_limits WHERE id = 'm1'").scalar_one() == 300
        assert conn.exec_driver_sql("SELECT count(*) FROM orders").scalar_one() == 0
        assert conn.exec_driver_sql("SELECT count(*) FROM order_items").scalar_one() == 0
        order_cols = {c["name"] for c in inspector.get_columns("orders")}
        assert {
            "stripe_checkout_session_id",
            "stripe_payment_intent_id",
            "stripe_charge_id",
            "stripe_refund_id",
            "shipping_carrier",
        } <= order_cols
        assert order_cols.isdisjoint({"paypal_order_id", "creator_code", "creator_commission"})

        # Only order-linked notifications and PayPal ledger rows removed
        assert [r[0] for r in conn.exec_driver_sql("SELECT id FROM forum_notifications").all()] == ["n_forum"]
        assert [r[0] for r in conn.exec_driver_sql("SELECT id FROM external_ledger_entries").all()] == ["aws:1"]
        assert [r[0] for r in conn.exec_driver_sql("SELECT id FROM ledger_sync_runs").all()] == ["r_aws"]
    engine.dispose()


def test_reference_migration_preserves_ids_and_refuses_truncation(monkeypatch):
    import pytest

    path = Path(__file__).resolve().parents[1] / "alembic/versions/e5748c37bd21_stripe_references_and_paid_alerts.py"
    spec = spec_from_file_location("stripe_references_migration", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        for table, fields in migration._LENGTHS.items():
            columns = ", ".join(f"{name} VARCHAR({old})" for name, (old, _) in fields.items())
            conn.exec_driver_sql(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, state VARCHAR(20), {columns})")
        conn.exec_driver_sql("CREATE UNIQUE INDEX attempt ON digital_checkouts (stripe_checkout_session_id)")
        conn.exec_driver_sql("INSERT INTO digital_checkouts (id, state, stripe_checkout_session_id) "
                             "VALUES (1, 'pending', 'existing')")
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(conn)))
        migration.upgrade()
        assert conn.scalar(sa.text("SELECT stripe_checkout_session_id FROM digital_checkouts")) == "existing"
        assert {i["name"] for i in sa.inspect(conn).get_indexes("digital_checkouts")} == {
            "attempt", "ix_digital_checkouts_paid",
        }
        conn.exec_driver_sql("UPDATE digital_checkouts SET paid_observed_at = CURRENT_TIMESTAMP")
        with pytest.raises(RuntimeError, match="Resolve outstanding"):
            migration.downgrade()
        conn.exec_driver_sql("UPDATE digital_checkouts SET state = 'fulfilled'")
        conn.exec_driver_sql("INSERT INTO credit_logs (id, source) VALUES (1, ?)", ("Stripe: " + "a" * 255,))
        with pytest.raises(RuntimeError, match="truncate credit_logs.source"):
            migration.downgrade()
        assert conn.scalar(sa.text("SELECT length(source) FROM credit_logs")) == 263
        conn.exec_driver_sql("UPDATE credit_logs SET source = 'Stripe: existing'")
        migration.downgrade()
        assert conn.scalar(sa.text("SELECT stripe_checkout_session_id FROM digital_checkouts")) == "existing"
        assert {i["name"] for i in sa.inspect(conn).get_indexes("digital_checkouts")} == {"attempt"}
        assert "paid_observed_at" not in {c["name"] for c in sa.inspect(conn).get_columns("digital_checkouts")}
