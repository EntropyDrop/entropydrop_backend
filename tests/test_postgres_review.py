"""Opt-in PostgreSQL migration and race tests, isolated in random databases.

Set REVIEW_POSTGRES_URL to a disposable database, then run this module.
"""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session
from fastapi import HTTPException

import backend_utils
import credit_payments
import models
import subscription_billing
from database import Base
from order_inventory import lock_order
from routers import order as orders

pytestmark = pytest.mark.skipif(not os.environ.get("REVIEW_POSTGRES_URL"), reason="Requires disposable PostgreSQL")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def postgres():
    url = sa.engine.make_url(os.environ["REVIEW_POSTGRES_URL"])
    admin = sa.create_engine(url, isolation_level="AUTOCOMMIT")
    database_name = "ed_review_" + uuid4().hex
    with admin.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{database_name}"'))
    isolated_url = url.set(database=database_name)
    engine = sa.create_engine(isolated_url)
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        yield engine, isolated_url
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE "{database_name}" WITH (FORCE)'))
        admin.dispose()


def migrate(url, action, revision):
    env = {**os.environ, "ENV_FILE": "/dev/null", "DATABASE_URL": url.render_as_string(hide_password=False), "SPACE_STANDALONE": "false"}
    result = subprocess.run([sys.executable, "-m", "alembic", action, revision], cwd=ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]


@pytest.mark.parametrize("legacy", [False, True])
def test_empty_and_legacy_database_upgrade_to_head(postgres, legacy):
    engine, url = postgres
    if legacy:
        spec = importlib.util.spec_from_file_location("baseline", ROOT / "alembic/versions/40d182b3a053_initial_schema.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module._historical_metadata().create_all(engine)
        with engine.begin() as conn:
            conn.execute(sa.text("INSERT INTO users (id, email, username) VALUES ('legacy-user', 'legacy@example.test', 'Existing user')"))
    migrate(url, "upgrade", "head")
    with engine.connect() as conn:
        from alembic.config import Config
        from alembic.script import ScriptDirectory
        expected_head = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini"))).get_current_head()
        assert conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one() == expected_head
        if legacy:
            assert conn.execute(sa.text("SELECT username FROM users WHERE id = 'legacy-user'")).scalar_one() == "Existing user"
    inspector = sa.inspect(engine)
    # Finding 8 is explicitly excluded: do not silently change the v5 constraint.
    constraints = inspector.get_check_constraints("space_market_resources")
    assert any("schema_version = 5" in c["sqltext"] for c in constraints)
    for name, table in Base.metadata.tables.items():
        if name.startswith("space_"):
            continue
        actual = {column["name"] for column in inspector.get_columns(name)}
        assert actual == set(table.columns.keys()), name


def test_upgrade_wipes_legacy_paypal_orders_while_preserving_addresses(postgres):
    engine, url = postgres
    migrate(url, "upgrade", "e3a97d50c812")
    metadata = sa.MetaData()
    addresses = sa.Table("shipping_addresses", metadata, autoload_with=engine)
    order_table = sa.Table("orders", metadata, autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(addresses.insert().values(id="addr-old", user_id="old-user", country="US", phone="123", zip_code="12345", state="CA", city="City", detail_address="Historical address", is_default=True))
        conn.execute(order_table.insert().values(id="order-old", user_id="old-user", address_id="addr-old", order_type="print", status="paid", price=20, shipping_fee=0, total_price=20))
    migrate(url, "upgrade", "head")
    with Session(engine) as db:
        assert db.get(models.Order, "order-old") is None
        assert db.get(models.ShippingAddress, "addr-old").detail_address == "Historical address"


def seed_orders(engine, count):
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(models.User(id="race-user", email="race@example.test", credits=0))
        db.add(models.ModelSalesLimit(model_type="race-model", order_type="print", stock=1, price=20))
        for i in range(count):
            db.add(models.Order(id=f"race-{i}", user_id="race-user", order_type="print", price=20, total_price=20, stripe_checkout_session_id=f"cs_race_{i}"))
            db.add(models.OrderItem(order_id=f"race-{i}", model_type="race-model", price=20))
        db.commit()


@pytest.mark.parametrize("same_order", [False, True])
def test_concurrent_payments_never_oversell_or_double_confirm(postgres, monkeypatch, same_order):
    engine, _ = postgres
    seed_orders(engine, 1 if same_order else 2)
    fetches = []
    def payload(cs_id, **_kw):
        fetches.append(cs_id)
        order_idx = cs_id.split("_")[-1]
        return {
            "id": cs_id,
            "mode": "payment",
            "status": "complete",
            "payment_status": "paid",
            "currency": "usd",
            "amount_total": 2000,
            "client_reference_id": f"race-{order_idx}",
            "metadata": {"kind": "order", "order_id": f"race-{order_idx}"},
            "payment_intent": {"id": f"pi_{order_idx}", "status": "succeeded"},
        }
    monkeypatch.setattr(orders, "get_stripe_checkout_session_api", payload)
    barrier = threading.Barrier(2)
    def pay(i):
        with Session(engine) as db:
            barrier.wait(timeout=5)
            try:
                order = lock_order(db, f"race-{i}")
                orders.complete_order_payment(db, order, order.stripe_checkout_session_id)
                return 200
            except HTTPException as exc:
                db.rollback()
                return exc.status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(pay, [0, 0 if same_order else 1]))
    assert sorted(results) == [200, 200]
    with Session(engine) as db:
        assert db.query(models.ModelSalesLimit).one().stock == 0
        assert db.query(models.Order).filter_by(status="paid").count() == (1 if same_order else 2)


@pytest.mark.parametrize(("level", "amount"), [("pro-plus", 90), ("pro-max", 280)])
def test_concurrent_subscription_grants_share_database_idempotency(postgres, level, amount):
    engine, _ = postgres
    seed_orders(engine, 0)
    barrier = threading.Barrier(2)
    paid_at = datetime.now(timezone.utc) - timedelta(days=4)
    def grant(_):
        with Session(engine) as db:
            user = db.get(models.User, "race-user")
            barrier.wait(timeout=5)
            granted = backend_utils.award_subscription_credits(db, user, level, "SUB-RACE", False, paid_at=paid_at)
            db.commit()
            return granted
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(grant, range(2))) == [False, True]
    with Session(engine) as db:
        assert db.get(models.User, "race-user").credits == amount
        assert db.query(models.CreditLog).one().amount == amount
        assert db.query(models.ForumNotification).one().comment_id == str(amount)


@pytest.mark.parametrize("product", ["credits", "pro_pass", "extension"])
def test_concurrent_checkout_return_and_webhook_fulfill_once(postgres, monkeypatch, product):
    engine, _ = postgres
    seed_orders(engine, 0)
    monkeypatch.setattr(subscription_billing.generation_priority, "sync_after_payment", lambda db, user_id: None)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    expiry = now + timedelta(days=10)
    if product == "extension":
        with Session(engine) as db:
            user = db.get(models.User, "race-user")
            user.pro_level, user.pro_expires_at = "pro-plus", expiry
            db.commit()
    pack = product == "credits"
    cents = 500 if pack else 2100
    meta = {"user_id": "race-user", "amount_cents": str(cents)}
    if pack:
        meta.update(kind="credits", credits="50")
    else:
        meta.update(kind="pro_pass", tier="pro_plus", pro_level="pro-plus", cycles="3", duration_days="93")
    session = {
        "id": "cs_test_parallel", "mode": "payment", "status": "complete", "payment_status": "paid",
        "currency": "usd", "amount_total": cents, "metadata": meta, "created": int(now.timestamp()),
        "payment_intent": {"id": "pi_test_parallel", "created": int(now.timestamp()),
                           "latest_charge": {"id": "ch_test_parallel"}},
    }
    barrier = threading.Barrier(2)

    def fulfill(webhook):
        with Session(engine) as db:
            owner = None if webhook else "race-user"
            barrier.wait(timeout=5)
            if pack:
                return credit_payments.fulfill_stripe_credit_session(db, session, expected_user_id=owner)
            return subscription_billing.fulfill_stripe_pro_session(
                db, session, expected_user_id=owner, is_webhook=webhook,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(fulfill, [False, True]))
    assert sum(r.get("duplicate", False) for r in results) == 1
    expected = {"credits": 50, "pro_pass": 90, "extension": 0}[product]
    with Session(engine) as db:
        assert db.query(models.Order).one().stripe_checkout_session_id == session["id"]
        assert db.get(models.User, "race-user").credits == expected
        assert [log.amount for log in db.query(models.CreditLog)] == ([expected] if expected else [])
        if pack:
            assert all(r["new_balance"] == 50 for r in results)
        else:
            assert all(r["status"] == "success" for r in results)
            assert results[0]["pro_expires_at"] == results[1]["pro_expires_at"]
            assert results[0]["pro_credit_next_grant_at"] == results[1]["pro_credit_next_grant_at"]
            assert all(r["pro_credit_grants_remaining"] == (3 if product == "extension" else 2) for r in results)
            if product == "extension":
                assert datetime.fromisoformat(results[0]["pro_expires_at"]) == expiry + timedelta(days=93)
                assert datetime.fromisoformat(results[0]["pro_credit_next_grant_at"]) == expiry


@pytest.mark.parametrize("cycles", [2, 11])
def test_catchup_rollback_replay_and_login_keep_ledger_in_sync(postgres, cycles):
    engine, _ = postgres
    seed_orders(engine, 0)
    now = datetime.now(timezone.utc)
    with Session(engine, autoflush=False) as db:
        user = db.get(models.User, "race-user")
        user.pro_level = "pro-plus"
        user.pro_expires_at = now + timedelta(days=25)
        user.pro_credit_grants_remaining = cycles
        user.pro_credit_next_grant_at = user.pro_expires_at - timedelta(days=31 * cycles)
        db.commit()
        db.refresh(user, with_for_update=True)
        assert subscription_billing.award_due_pro_cycle_credits(db, user, now=now) == 90 * cycles
        assert user.credits == 90 * cycles
        db.rollback()
        assert user.credits == 0 and user.pro_credit_grants_remaining == cycles
        assert db.query(models.CreditLog).count() == db.query(models.ForumNotification).count() == 0
        backend_utils.award_daily_login_credits(db, user)
        backend_utils.award_daily_login_credits(db, user)
        db.expire_all()
        assert user.pro_credit_grants_remaining == 0 and user.pro_credit_next_grant_at is None
        assert user.credits == 90 * cycles + 10 == sum(log.amount for log in db.query(models.CreditLog))
        assert db.query(models.ForumNotification).filter_by(type="subscription_grant").count() == cycles


def test_distinct_paid_renewals_refresh_preloaded_user_after_lock(postgres, monkeypatch):
    engine, _ = postgres
    seed_orders(engine, 0)
    monkeypatch.setattr(subscription_billing.generation_priority, "sync_after_payment", lambda *args: None)
    expiry = datetime.now(timezone.utc) + timedelta(days=10)
    with Session(engine) as db:
        user = db.get(models.User, "race-user")
        user.pro_level, user.pro_expires_at = "pro-plus", expiry
        db.commit()

    barrier = threading.Barrier(2)

    def pay(index):
        with Session(engine, autoflush=False) as db:
            user = db.get(models.User, "race-user")
            assert user.pro_expires_at == expiry
            session = {
                "id": f"cs_renewal_{index}", "mode": "payment", "payment_status": "paid",
                "currency": "usd", "amount_total": 800, "metadata": {
                    "kind": "pro_pass", "user_id": user.id, "tier": "pro_plus", "pro_level": "pro-plus",
                    "duration_days": "31", "cycles": "1", "amount_cents": "800",
                },
            }
            barrier.wait(timeout=5)
            return subscription_billing.fulfill_stripe_pro_session(db, session, expected_user_id=user.id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(pay, [1, 2]))
    assert all(r["credits_awarded"] == 0 for r in results)
    with Session(engine) as db:
        user = db.get(models.User, "race-user")
        assert user.pro_expires_at == expiry + timedelta(days=62)
        assert user.pro_credit_next_grant_at == expiry and user.pro_credit_grants_remaining == 2
        assert db.query(models.Order).filter_by(status="paid").count() == 2
        assert db.query(models.CreditLog).count() == user.credits == 0


def test_concurrent_compensation_recalculates_remaining_amount_inside_lock(postgres):
    import asyncio
    import inspect
    from routers import monitor

    engine, _ = postgres
    seed_orders(engine, 0)
    with Session(engine) as db:
        db.get(models.User, "race-user").credits = 110
        db.add(models.Order(id="partial", user_id="race-user", order_type="subscription", status="paid",
                            price=20, total_price=20, stripe_checkout_session_id="cs_partial"))
        db.add(models.OrderItem(order_id="partial", model_type="pro-max-1m", price=20))
        for amount, key in [(90, "subscription:cs_partial:old"), (20, "compensation:partial:1234")]:
            db.add(models.CreditLog(user_id="race-user", amount=amount, action="subscription_grant",
                                    idempotency_key=key))
        db.commit()
    barrier = threading.Barrier(2)

    def compensate(_):
        with Session(engine, autoflush=False) as db:
            barrier.wait(timeout=5)
            try:
                result = asyncio.run(inspect.unwrap(monitor.compensate_subscription_credits)(None, "partial", db=db))
                return result["compensated_credits"]
            except HTTPException as exc:
                assert exc.status_code == 400
                return 0

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(compensate, range(2))) == [0, 170]
    with Session(engine) as db:
        audit = asyncio.run(inspect.unwrap(monitor.get_subscription_credit_audits)(None, db=db))
        row, = audit["items"]
        assert row["grant_status"] == "success" and not row["can_compensate"]
        assert row["granted_credits"] == db.get(models.User, "race-user").credits == 280
        assert db.query(models.CreditLog).filter_by(idempotency_key="compensation:partial:initial").one().amount == 170


def test_credit_reconciliation_and_webhook_race_fulfill_once(postgres, monkeypatch):
    import digital_checkout

    engine, _ = postgres
    seed_orders(engine, 0)
    now = datetime.now(timezone.utc)
    session_id = "cs_" + "a" * 117
    product = {"kind": "credits", "user_id": "race-user", "amount_cents": "500",
               "credits": "50", "purchase_id": "digital-race"}
    session = {"id": session_id, "mode": "payment", "payment_status": "paid",
               "currency": "usd", "amount_total": 500, "metadata": product,
               "payment_intent": {"id": "pi_race", "status": "succeeded", "latest_charge": {
                   "id": "ch_race", "payment_intent": "pi_race", "status": "succeeded",
                   "currency": "usd", "amount_captured": 500, "disputed": False, "amount_refunded": 0,
               }}}
    with Session(engine) as db:
        db.add(models.DigitalCheckout(id=product["purchase_id"], user_id="race-user", state="pending",
                                      stripe_checkout_session_id=session_id, product=product,
                                      created_at=now, next_check_at=now))
        db.commit()

    barrier = threading.Barrier(2)

    def fetch(*args, **kwargs):
        barrier.wait(timeout=5)
        return session

    monkeypatch.setattr("database.SessionLocal", sa.orm.sessionmaker(bind=engine, autoflush=False))
    monkeypatch.setattr(digital_checkout.payment_utils, "get_stripe_checkout_session_api", fetch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        sweep = pool.submit(digital_checkout.reconcile_digital_checkouts)
        with Session(engine, autoflush=False) as db:
            barrier.wait(timeout=5)
            credit_payments.fulfill_stripe_credit_session(db, session)
        sweep.result(timeout=10)
    with Session(engine) as db:
        assert db.query(models.DigitalCheckout).one().state == "fulfilled"
        assert db.query(models.Order).one().stripe_checkout_session_id == session_id
        assert db.get(models.User, "race-user").credits == db.query(models.CreditLog).one().amount == 50


def test_concurrent_digital_reviews_grant_only_once(postgres, monkeypatch):
    import payment_utils
    from digital_review import ReviewDecision, resolve_checkout

    engine, _ = postgres
    seed_orders(engine, 0)
    now = datetime.now(timezone.utc)
    product = {"kind": "credits", "user_id": "race-user", "amount_cents": "500",
               "credits": "50", "purchase_id": "review-race"}
    with Session(engine) as db:
        db.add(models.DigitalCheckout(id="review-race", user_id="race-user", state="manual_review",
                                      stripe_checkout_session_id="cs_review", product=product,
                                      created_at=now, next_check_at=now, last_error="fulfillment_conflict"))
        db.commit()
    barrier = threading.Barrier(2)

    def lookup(sid, *, expand):
        barrier.wait(timeout=10)
        return {
            "id": sid, "mode": "payment", "payment_status": "paid", "metadata": product,
            "currency": "usd", "amount_total": 500,
            "payment_intent": {"id": "pi_review", "status": "succeeded", "latest_charge": {
                "id": "ch_review", "payment_intent": "pi_review", "status": "succeeded",
                "amount_captured": 500, "currency": "usd", "disputed": False, "amount_refunded": 0,
            }},
        }

    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", lookup)
    monkeypatch.setattr(payment_utils, "get_stripe_charge_items_api", lambda *_: {"has_more": False, "data": []})

    def retry(operator):
        with Session(engine, autoflush=False) as db:
            try:
                result = resolve_checkout(db, "review-race", ReviewDecision(action="retry", note="case 12"), operator)
                assert result["state"] == "fulfilled"
                return 200
            except HTTPException as exc:
                return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(retry, ("alice", "bob"))) == [200, 409]
    with Session(engine) as db:
        checkout = db.get(models.DigitalCheckout, "review-race")
        assert len(checkout.review_history) == 1
        assert db.query(models.Order).one().stripe_charge_id == "ch_review"
        assert db.get(models.User, "race-user").credits == db.query(models.CreditLog).one().amount == 50


def test_review_history_migration_preserves_existing_intents(postgres):
    engine, url = postgres
    migrate(url, "upgrade", "8ac4fd62310e")
    with Session(engine) as db:
        db.add(models.User(id="review-user", email="review@example.test"))
        db.commit()
    with engine.begin() as conn:
        conn.execute(sa.text("""
            INSERT INTO digital_checkouts(id,user_id,product,state,created_at,next_check_at,attempts)
            VALUES ('review-intent','review-user','{}','manual_review',now(),now(),0)
        """))
    migrate(url, "upgrade", "head")
    with Session(engine) as db:
        row = db.get(models.DigitalCheckout, "review-intent")
        assert row.state == "manual_review" and row.review_history is None
    migrate(url, "downgrade", "8ac4fd62310e")
    with engine.connect() as conn:
        assert conn.scalar(sa.text("SELECT state FROM digital_checkouts WHERE id='review-intent'")) == "manual_review"
