"""Opt-in PostgreSQL migration and race tests, isolated in random databases.

Set REVIEW_POSTGRES_URL to a disposable database, then run this module.
"""
import importlib.util
import inspect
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
from stripe_fixtures import paid_intent, refunded_charge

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


def test_account_growth_migration_first_observation_race_and_deletion(postgres):
    from account_growth import AccountActivity, growth_stats, observe_activity

    engine, url = postgres
    migrate(url, "upgrade", "e84072da9c35")
    joined = datetime(2026, 6, 1, 23, 58, tzinfo=timezone.utc)
    with Session(engine) as db:
        db.add(models.User(id="first", email="first@example.test", created_at=joined))
        db.commit()
    migrate(url, "upgrade", "71c40895f3ae")
    barrier = threading.Barrier(2)

    def register(source):
        with Session(engine) as db:
            user = db.get(models.User, "first")
            barrier.wait(timeout=10)
            observe_activity(db, user, AccountActivity(source=source), joined + timedelta(seconds=1))

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(register, ["chatgpt", "tiktok"]))

    with Session(engine) as db:
        first = db.query(models.AccountGrowth).one()
        assert first.source in {"chatgpt", "tiktok"}
        user = db.get(models.User, "first")
        observe_activity(db, user, AccountActivity(source="direct"), joined + timedelta(minutes=3))
        db.add(models.GenerationLog(user_id=user.id, mode="aigc_text_to_skin", status="success", created_at=joined))
        db.add(models.Order(
            user_id=user.id, status="partially_refunded", order_type="credits", total_price=5.05,
            paid_at=joined + timedelta(hours=5), stripe_checkout_session_id="test_session",
            payment_review_state={"refunds": {"ref_1": {"amount": 205, "status": "succeeded"}}},
        ))
        db.commit()
        summary = growth_stats(db, 30, joined + timedelta(days=8))
        assert len(summary["channels"]) == 1
        row = summary["channels"][0]
        assert row["source"] == first.source
        assert row["d1_retained"] == row["generated"] == row["paid_signups"] == 1
        assert row["gross_cents"] == 505 and row["refund_cents"] == 205
        db.delete(user)
        db.commit()
        assert db.query(models.AccountGrowth).count() == 0
    migrate(url, "downgrade", "e84072da9c35")
    assert not sa.inspect(engine).has_table("account_growth")


def test_daily_signup_migration_and_concurrent_thresholds(postgres):
    from fastapi import Request
    from signup_stats import daily_signups, record_signup

    engine, url = postgres
    migrate(url, "upgrade", "9ac0b43d7e61")
    with engine.connect() as conn:
        kinds = dict(conn.execute(sa.text("""
            SELECT relname, relpersistence FROM pg_class
            WHERE relnamespace='public'::regnamespace
              AND relname IN ('signup_daily','signup_ip_buckets','signup_day_keys')
        """)).all())
        assert kinds == {"signup_daily": "p", "signup_day_keys": "u", "signup_ip_buckets": "u"}

    barrier = threading.Barrier(6)
    joined = datetime(2026, 12, 31, 16, 0, tzinfo=timezone.utc)

    def register(i):
        with Session(engine) as db:
            user = models.User(id=str(i), email=f"{i}@example.test", created_at=joined)
            db.add(user)
            db.flush()
            barrier.wait(timeout=10)
            req = Request({"type": "http", "client": ("8.8.8.8", 443), "headers": []})
            record_signup(db, user, req)
            db.commit()

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(register, range(6)))
    with Session(engine) as db:
        assert db.query(models.SignupDayKey).count() == 1
        assert db.query(models.SignupIPBucket).one().hits == 6
        assert daily_signups(db, 1, joined)["rows"] == [{
            "date": "2027-01-01", "signups": 6, "covered": 6, "unknown": 0,
            "unique_ips": 1, "duplicates": 5, "ips_3plus": 1, "ips_5plus": 1,
            "max_per_ip": 6, "partial": True,
        }]
    migrate(url, "downgrade", "71c40895f3ae")
    assert not set(kinds).intersection(sa.inspect(engine).get_table_names())
    with Session(engine) as db:
        assert db.query(models.User).count() == 6


def test_upgrade_wipes_legacy_paypal_orders_while_preserving_addresses(postgres):
    engine, url = postgres
    migrate(url, "upgrade", "e3a97d50c812")
    metadata = sa.MetaData()
    addresses = sa.Table("shipping_addresses", metadata, autoload_with=engine)
    order_table = sa.Table("orders", metadata, autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(addresses.insert().values(id="addr-old", user_id="old-user", country="US", phone="123", zip_code="12345", state="CA", city="City", detail_address="Historical address", is_default=True))
        conn.execute(order_table.insert().values(id="order-old", user_id="old-user", address_id="addr-old", order_type="print", status="paid", price=20, shipping_fee=0, total_price=20))
    # Verify the Stripe transition at its own revision, before the address book was retired.
    migrate(url, "upgrade", "d4b81f92a3c7")
    with engine.connect() as conn:
        assert conn.execute(sa.select(order_table.c.id).where(order_table.c.id == "order-old")).first() is None
        assert conn.scalar(sa.select(addresses.c.detail_address).where(addresses.c.id == "addr-old")) == "Historical address"


def seed_orders(engine, count):
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(models.User(id="race-user", email="race@example.test", credits=0))
        db.add(models.ModelSalesLimit(model_type="race-model", order_type="print", stock=1, price=20))
        for i in range(count):
            db.add(models.Order(id=f"race-{i}", user_id="race-user", order_type="print", price=20, total_price=20, stripe_checkout_session_id=f"cs_race_{i}"))
            db.add(models.OrderItem(order_id=f"race-{i}", model_type="race-model", price=20))
        db.commit()


def test_concurrent_session_creation_cannot_steal_the_in_flight_hold(postgres, monkeypatch):
    engine, _ = postgres
    seed_orders(engine, 1)
    with Session(engine) as db:
        order = db.get(models.Order, "race-0")
        order.stripe_checkout_session_id = None
        db.commit()
    started, release = threading.Event(), threading.Event()
    requests = []

    def create(**payload):
        requests.append(payload["idempotency_key"])
        started.set()
        assert release.wait(timeout=10)
        return {"id": "cs_winner", "url": "https://checkout.stripe.com/c/pay/cs_winner"}

    monkeypatch.setattr(backend_utils, "is_payment_enabled", lambda: True)
    monkeypatch.setattr(backend_utils, "is_figure_ordering_enabled", lambda: True)
    monkeypatch.setattr(orders, "create_stripe_checkout_session_api", create)

    def checkout():
        with Session(engine) as db:
            return inspect.unwrap(orders.create_order_checkout_session)(
                request=None, id="race-0", db=db, current_user=db.get(models.User, "race-user"),
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        winner = pool.submit(checkout)
        try:
            assert started.wait(timeout=5)
            with pytest.raises(HTTPException) as blocked:
                pool.submit(checkout).result(timeout=5)
            assert blocked.value.status_code == 409 and blocked.value.detail["code"] == "payment_pending"
            with Session(engine) as db:
                order = db.get(models.Order, "race-0")
                assert requests == [f"order-checkout:{order.id}:{order.checkout_attempt_id}"]
                assert order.inventory_reserved and db.query(models.ModelSalesLimit).one().stock == 0
        finally:
            release.set()
        assert winner.result(timeout=5) == {"id": "cs_winner"}
    with Session(engine) as db:
        order = db.get(models.Order, "race-0")
        assert order.checkout_attempt_id is None and order.stripe_checkout_session_id == "cs_winner"
        assert order.inventory_reserved and db.query(models.ModelSalesLimit).one().stock == 0


def test_concurrent_old_pass_reversal_and_renewal_keep_only_new_grants(postgres, monkeypatch):
    from routers import webhooks
    from test_pro_pass_and_risk_webhooks import _paid_pro_pass_session

    engine, _ = postgres
    seed_orders(engine, 0)
    monkeypatch.setattr(subscription_billing.generation_priority, "sync_after_payment", lambda db, user_id: None)
    with Session(engine) as db:
        first = _paid_pro_pass_session("cs_first", user_id="race-user", duration_days=93)
        subscription_billing.fulfill_stripe_pro_session(db, first)
        expiry = db.get(models.User, "race-user").pro_expires_at
    renewal = _paid_pro_pass_session("cs_new", user_id="race-user", duration_days=93,
                                     pi_id="pi_new", charge_id="ch_new")
    barrier = threading.Barrier(3)

    def process(reverse):
        with Session(engine) as db:
            barrier.wait(timeout=5)
            if reverse:
                webhooks._handle_charge_refunded(db, refunded_charge("ch_pass_1", first["amount_total"]))
            else:
                subscription_billing.fulfill_stripe_pro_session(db, renewal)

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(process, [True, False, True]))
    with Session(engine) as db:
        user = db.get(models.User, "race-user")
        new_order = db.query(models.Order).filter_by(stripe_checkout_session_id="cs_new").one()
        assert user.pro_credit_grants_remaining == 3 and user.credits == 100
        assert user.pro_expires_at == expiry + timedelta(days=93)
        assert [g["order_id"] for g in user.pro_credit_schedule] == [new_order.id] * 3
        assert db.query(models.Order).filter_by(status="refunded").count() == 1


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
            "shipping_address_collection": {"allowed_countries": ["US"]},
            "collected_information": {"shipping_details": {
                "name": "Test Recipient", "address": {
                    "country": "US", "state": "CA", "city": "San Jose",
                    "line1": "100 Main St", "postal_code": "95131",
                },
            }},
            "customer_details": {"phone": "+14085550100"},
            "metadata": {"kind": "order", "order_id": f"race-{order_idx}"},
            "payment_intent": paid_intent(f"pi_{order_idx}", f"ch_{order_idx}", 2000),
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


@pytest.mark.parametrize(("level", "amount"), [("pro-plus", 100), ("pro-max", 300)])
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
        "payment_intent": paid_intent("pi_test_parallel", "ch_test_parallel", cents, created=int(now.timestamp())),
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
    expected = {"credits": 50, "pro_pass": 100, "extension": 0}[product]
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


def test_upgrade_return_webhook_and_cycle_worker_share_one_top_up(postgres, monkeypatch):
    from test_digital_checkout import paid_session
    from test_pro_pass_and_risk_webhooks import _paid_pro_pass_session

    engine, _ = postgres
    seed_orders(engine, 0)
    start = datetime.now(timezone.utc).replace(microsecond=0)

    class Clock(datetime):
        at = start

        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz) if tz else cls.at.replace(tzinfo=None)

    monkeypatch.setattr(subscription_billing, "datetime", Clock)
    monkeypatch.setattr(subscription_billing.generation_priority, "sync_after_payment", lambda *args: None)
    monkeypatch.setattr(subscription_billing.payment_utils, "create_stripe_checkout_session_api",
                        lambda **kw: {"id": "cs_recovery", "url": "https://checkout.example.test"})
    with Session(engine, autoflush=False) as db:
        subscription_billing.fulfill_stripe_pro_session(db, _paid_pro_pass_session(
            "cs_initial", user_id="race-user", duration_days=93, paid_at=start,
        ))
        Clock.at = start + timedelta(days=31, seconds=-1)
        quote = subscription_billing.create_pro_pass_checkout(db, "race-user", "pro_max", action="upgrade")
        assert (quote["amount_cents"], quote["credits"]) == (2200, 1)
        session = paid_session(db.query(models.DigitalCheckout).one().product)

    Clock.at += timedelta(seconds=2)
    barrier = threading.Barrier(3)

    def settle(source):
        with Session(engine, autoflush=False) as db:
            barrier.wait(timeout=5)
            if source == "worker":
                user = db.query(models.User).filter_by(id="race-user").with_for_update().one()
                subscription_billing.award_due_pro_cycle_credits(db, user)
                db.commit()
                return
            return subscription_billing.fulfill_stripe_pro_session(db, session, is_webhook=source == "webhook")

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(settle, ("return", "webhook", "worker")))
    assert sum(bool(result.get("duplicate")) for result in results[:2]) == 1
    with Session(engine) as db:
        user = db.get(models.User, "race-user")
        assert user.pro_level == "pro-max" and user.credits == 401
        assert sorted(log.amount for log in db.query(models.CreditLog)) == [100, 100, 201]
        assert user.pro_credit_next_grant_at == start + timedelta(days=62)
        assert db.query(models.DigitalCheckout).one().state == "fulfilled"
        assert db.query(models.Order).count() == 2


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
        assert subscription_billing.award_due_pro_cycle_credits(db, user, now=now) == 100 * cycles
        assert user.credits == 100 * cycles
        db.rollback()
        assert user.credits == 0 and user.pro_credit_grants_remaining == cycles
        assert db.query(models.CreditLog).count() == db.query(models.ForumNotification).count() == 0
        backend_utils.award_daily_login_credits(db, user)
        backend_utils.award_daily_login_credits(db, user)
        db.expire_all()
        assert user.pro_credit_grants_remaining == 0 and user.pro_credit_next_grant_at is None
        assert user.credits == 100 * cycles == sum(log.amount for log in db.query(models.CreditLog))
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
                "payment_intent": paid_intent(f"pi_renewal_{index}", f"debit_renewal_{index}", 800),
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
        orders = db.query(models.Order).filter_by(status="paid").all()
        assert len(orders) == 2
        assert {order.stripe_charge_id for order in orders} == {"debit_renewal_1", "debit_renewal_2"}
        assert db.query(models.CreditLog).count() == user.credits == 0


def test_concurrent_compensation_recalculates_remaining_amount_inside_lock(postgres):
    import asyncio
    import inspect
    from routers import monitor

    engine, _ = postgres
    seed_orders(engine, 0)
    with Session(engine) as db:
        db.get(models.User, "race-user").credits = 120
        db.add(models.Order(id="partial", user_id="race-user", order_type="subscription", status="paid",
                            price=20, total_price=20, stripe_checkout_session_id="cs_partial"))
        db.add(models.OrderItem(order_id="partial", model_type="pro-max-1m", price=20))
        for amount, key in [(100, "subscription:cs_partial:old"), (20, "compensation:partial:1234")]:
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
        assert sorted(pool.map(compensate, range(2))) == [0, 180]
    with Session(engine) as db:
        audit = asyncio.run(inspect.unwrap(monitor.get_subscription_credit_audits)(None, db=db))
        row, = audit["items"]
        assert row["grant_status"] == "success" and not row["can_compensate"]
        assert row["granted_credits"] == db.get(models.User, "race-user").credits == 300
        assert db.query(models.CreditLog).filter_by(idempotency_key="compensation:partial:initial").one().amount == 180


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
               "payment_intent": paid_intent("pi_race", "ch_race", 500)}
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
            "payment_intent": paid_intent("pi_review", "ch_review", 500),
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
    with engine.begin() as conn:
        # Seed only columns present at this historical revision.
        conn.execute(sa.text("INSERT INTO users (id, email) VALUES ('review-user', 'review@example.test')"))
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


def test_checkout_review_migration_round_trip_keeps_legacy_grants_and_orders(postgres):
    engine, url = postgres
    migrate(url, "upgrade", "9b3f6c2e1d4a")
    with engine.begin() as conn:
        conn.execute(sa.text("""
            INSERT INTO users(id, email, pro_credit_grants_remaining, pro_credit_next_grant_at)
            VALUES ('prior-user', 'prior@example.test', 2, now())
        """))
        conn.execute(sa.text("""
            INSERT INTO orders(id, user_id, order_type, status, price, shipping_fee, total_price)
            VALUES ('prior-order', 'prior-user', 'subscription', 'paid', 10, 0, 10)
        """))
    for _ in range(2):
        migrate(url, "upgrade", "c0b9a4df617e")
        # This revision predates the tax and invoice columns of the current Order model.
        historical = sa.Table("orders", sa.MetaData(), autoload_with=engine)
        select_order = sa.select(historical).where(historical.c.id == "prior-order")
        with Session(engine) as db:
            user = db.get(models.User, "prior-user")
            order = db.execute(select_order).one()
            assert user.pro_credit_grants_remaining == 2 and user.pro_credit_next_grant_at
            assert user.pro_credit_schedule is None
            assert order.checkout_attempt_id is None and order.payment_review_state is None
            assert order.status == "paid" and order.total_price == 10
            user.pro_credit_schedule = [{"order_id": order.id, "at": user.pro_credit_next_grant_at.isoformat()}]
            db.execute(historical.update().where(historical.c.id == order.id).values(
                payment_review_state={"partial_refund": True}, checkout_attempt_id="a" * 32,
            ))
            db.commit()
            order = db.execute(select_order).one()
            assert order.checkout_attempt_id == "a" * 32
            assert order.payment_review_state["partial_refund"] is True
            assert user.pro_credit_schedule[0]["order_id"] == order.id
        migrate(url, "downgrade", "9b3f6c2e1d4a")
        assert "pro_credit_schedule" not in {c["name"] for c in sa.inspect(engine).get_columns("users")}
        assert not {"checkout_attempt_id", "payment_review_state"} & {
            c["name"] for c in sa.inspect(engine).get_columns("orders")
        }


def test_user_likes_unique_and_legacy_subscription_cleanup_migration(postgres):
    engine, url = postgres
    migrate(url, "upgrade", "0ea1bc4689df")
    with engine.begin() as conn:
        conn.execute(sa.text("INSERT INTO users (id, email) VALUES ('u-dedupe', 'dedupe@example.test')"))
        conn.execute(sa.text(
            "INSERT INTO generation_logs (id, user_id, mode, is_public, status, likes_count, license_granted_at) "
            "VALUES ('log-dedupe', 'u-dedupe', 'edit', true, 'success', 2, now())"
        ))
        conn.execute(sa.text(
            "INSERT INTO user_likes (id, user_id, log_id, created_at) VALUES "
            "('lk-1', 'u-dedupe', 'log-dedupe', now() - interval '2 minutes'), "
            "('lk-2', 'u-dedupe', 'log-dedupe', now() - interval '1 minute')"
        ))
        conn.execute(sa.text(
            "INSERT INTO model_sales_limits (id, model_type, order_type, stock, price) VALUES "
            "('lim-sub', 'pro-plus-legacy', 'subscription', 999, 8.0)"
        ))

    migrate(url, "upgrade", "head")
    with engine.connect() as conn:
        assert conn.scalar(sa.text("SELECT COUNT(*) FROM user_likes WHERE user_id='u-dedupe' AND log_id='log-dedupe'")) == 1
        assert conn.scalar(sa.text("SELECT likes_count FROM generation_logs WHERE id='log-dedupe'")) == 1
        assert conn.scalar(sa.text("SELECT COUNT(*) FROM model_sales_limits WHERE order_type='subscription'")) == 0
        assert conn.scalar(sa.text("SELECT COUNT(*) FROM model_sales_limits WHERE model_type='Cute DIY Kit'")) == 1

    with pytest.raises(sa.exc.IntegrityError):
        with engine.begin() as conn:
            conn.execute(sa.text(
                "INSERT INTO user_likes (id, user_id, log_id, created_at) "
                "VALUES ('lk-3', 'u-dedupe', 'log-dedupe', now())"
            ))

    migrate(url, "downgrade", "0ea1bc4689df")
    migrate(url, "upgrade", "head")


def test_pet_quota_and_revision_races(postgres, monkeypatch):
    from config import settings
    from routers import pets
    engine, _ = postgres
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(models.User(id="owner", email="pet@example.test"))
        db.commit()
    monkeypatch.setattr(settings, "PET_LIMIT", 2)
    config = dict(preset="siamese", ears="pointed", body="sleek", tail="high", muzzle="regular",
                  coat="#dfbf74", accent="#fffafa", pattern="point", eyes="#372507", accessory="bell",
                  accessoryColor="#de2c17", legScale=100, bodyScale=105)

    def race(count, attempt):
        barrier = threading.Barrier(count)
        def run(i):
            with Session(engine) as db:
                user = db.get(models.User, "owner")
                barrier.wait(timeout=10)
                try:
                    return attempt(i, db, user)
                except HTTPException as error:
                    return error.detail
        with ThreadPoolExecutor(count) as pool:
            return list(pool.map(run, range(count)))

    created = race(5, lambda i, db, owner: pets.create_pet(
        pets.NewPet(name=f"cat {i}", species="cat", schema_version=1, config=config), db, owner))
    assert created.count("pet_limit") == 3
    ids = [record["id"] for record in created if isinstance(record, dict)]
    selected = race(2, lambda i, db, owner: pets.set_primary(
        ids[i], pets.PrimaryChoice(primary=True, revision=1), db, owner))
    assert all(record["is_primary"] for record in selected)
    with Session(engine) as db:
        assert db.query(models.Pet).filter_by(user_id="owner", is_primary=True).one().id in ids
    assert all(record["is_public"] and record["published_at"] for record in created if isinstance(record, dict))
    winner = ids[0]
    edits = race(2, lambda i, db, owner: pets.update_pet(
        winner, pets.PetChanges(revision=1, name=f"edit {i}"), db, owner))
    assert edits.count("pet_changed") == 1
    with Session(engine) as db:
        assert db.query(models.Pet).filter_by(is_public=True).count() == 2
        assert db.get(models.Pet, winner).revision == 2


@pytest.mark.parametrize("finished", [False, True], ids=["refund", "save"])
def test_pet_photo_duplicate_charge_and_refund_races(postgres, monkeypatch, finished):
    from io import BytesIO
    from unittest.mock import Mock
    from fastapi import UploadFile
    from PIL import Image
    from test_pets import CAT
    import pet_photo as photo

    engine, _ = postgres
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(models.User(id="tester", email="photo@example.test", credits=5))
        db.commit()
    buffer = BytesIO()
    Image.new("RGB", photo.GENERATION_IMAGE_SIZE, "gray").save(buffer, format="PNG")
    request_id = uuid4()
    enqueue = Mock()
    monkeypatch.setattr(photo, "_enqueue", enqueue)
    monkeypatch.setattr(photo, "connection", Mock())
    monkeypatch.setattr(photo, "_queue", Mock())
    monkeypatch.setattr(photo.Worker, "all", Mock(return_value=[object()]))
    monkeypatch.setattr(photo.connection, "eval", Mock(return_value=0))

    def parallel(operation):
        barrier = threading.Barrier(5)

        def run(_):
            with Session(engine) as db:
                user = db.get(models.User, "tester")
                barrier.wait(timeout=10)
                return operation(db, user)

        with ThreadPoolExecutor(5) as pool:
            return list(pool.map(run, range(5)))

    receipts = parallel(lambda db, user: photo.create_photo_job(
        request_id, UploadFile(BytesIO(buffer.getvalue())), db, user, is_public=True, auto_save=True,
        retain_reference=True, public_license_consent=True))
    assert len({item["id"] for item in receipts}) == 1
    assert all(item["license"]["code"] == "cc-by-nc-4.0" for item in receipts)
    enqueue.assert_called_once()
    reference = enqueue.call_args.args[2]
    assert reference.startswith(b"\xff\xd8")
    photo.connection.get.return_value = reference
    with Session(engine) as db:
        assert db.get(models.User, "tester").credits == 0
        assert db.query(models.PetPhotoJob).count() == 1

    task = Mock()
    task.get_status.return_value = "finished" if finished else "failed"
    task.return_value.return_value = {"species": "cat", "config": CAT}
    monkeypatch.setattr(photo.Job, "fetch", Mock(return_value=task))
    results = parallel(lambda db, user: photo.photo_job_status(request_id, db, user))
    with Session(engine) as db:
        if finished:
            pet = db.query(models.Pet).one()
            assert pet.photo_job_id == receipts[0]["id"] and pet.is_public
            assert all(item["status"] == "completed" and item["saved_pet_id"] == pet.id for item in results)
            assert db.get(models.User, "tester").credits == 0
            assert db.query(models.CreditLog).one().amount == -5
            assert db.query(models.PetReferenceImage).one().jpeg == reference
            db.delete(db.get(models.User, "tester"))
            db.commit()
            assert db.query(models.PetReferenceImage).count() == 0
        else:
            assert all(item["credits_refunded"] and item["status"] == "failed" for item in results)
            assert db.get(models.User, "tester").credits == 5
            assert sorted(row.amount for row in db.query(models.CreditLog)) == [-5, 5]
            assert db.query(models.Pet).count() == 0
            assert db.query(models.PetReferenceImage).count() == 0


def test_legacy_pet_receipt_survives_migration_and_concurrent_monitor_clears(postgres, monkeypatch):
    from routers import monitor

    engine, url = postgres
    migrate(url, "upgrade", "6d2e1a4b97c8")
    with Session(engine) as db:
        db.add(models.User(id="owner", email="owner@example.test", credits=5))
        db.flush()
        receipts = sa.Table("pet_photo_jobs", sa.MetaData(), autoload_with=engine)
        db.execute(receipts.insert().values(
            id="legacy", user_id="owner", request_id=str(uuid4()), license="cc-by-nc-4.0",
            pro_priority=False, status="failed", credits_charged=5, credits_refunded=True,
            error="generation_failed", created_at=datetime.now(timezone.utc),
        ))
        db.commit()
    migrate(url, "upgrade", "head")
    monkeypatch.setattr(monitor.pet_photo, "enabled", lambda: True)
    with Session(engine) as db:
        snapshot = inspect.unwrap(monitor.get_unfinished_logs)(None, db=db)
        assert snapshot["clearable_pet_failures"] == 1
        assert snapshot["items"][0]["error_msg"] == "generation_failed"

    barrier = threading.Barrier(4)

    def clear(index):
        target = (monitor.ClearPetFailure(job_id="legacy") if index % 2 else
                  monitor.ClearPetFailureBatch(through=snapshot["snapshot_time"]))
        with Session(engine) as db:
            barrier.wait(timeout=10)
            return inspect.unwrap(monitor.clear_pet_failures)(None, target, db=db)["cleared_count"]

    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(clear, range(4))) == [0, 0, 0, 1]
    with Session(engine) as db:
        receipt = db.get(models.PetPhotoJob, "legacy")
        assert receipt.status == "failed" and receipt.credits_refunded and receipt.monitor_cleared_at
        assert db.get(models.User, "owner").credits == 5
        assert inspect.unwrap(monitor.get_unfinished_logs)(None, db=db)["counts"]["pet"] == 0


def test_address_retirement_requires_frozen_orders_and_never_recreates_user_data(postgres):
    engine, url = postgres
    migrate(url, "upgrade", "7e20c67bd05e")
    metadata = sa.MetaData()
    addresses = sa.Table("shipping_addresses", metadata, autoload_with=engine)
    orders = sa.Table("orders", metadata, autoload_with=engine)
    snapshot = dict(country="US", phone="5550100", state="CA", city="City", zip_code="95014",
                    detail_address="Original street", recipient_name="Original recipient")
    with engine.begin() as conn:
        conn.execute(addresses.insert().values(id="saved", user_id="buyer", **{**snapshot, "detail_address": "Moved"}))
        conn.execute(orders.insert().values(id="purchase", user_id="buyer", address_id="saved",
                                            order_type="print", status="paid", price=30, shipping_fee=0, total_price=30))
    with pytest.raises(AssertionError, match="Missing shipping snapshot"):
        migrate(url, "upgrade", "c6f30da84279")
    with engine.begin() as conn:
        assert conn.scalar(sa.select(sa.func.count()).select_from(addresses)) == 1
        conn.execute(orders.update().where(orders.c.id == "purchase").values(address_snapshot=snapshot))
    migrate(url, "upgrade", "c6f30da84279")
    inspector = sa.inspect(engine)
    assert not inspector.has_table("shipping_addresses")
    assert {"address_id", "shipping_source"}.isdisjoint(col["name"] for col in inspector.get_columns("orders"))
    with engine.connect() as conn:
        assert conn.scalar(sa.select(orders.c.address_snapshot).where(orders.c.id == "purchase")) == snapshot
    migrate(url, "downgrade", "7e20c67bd05e")
    with engine.connect() as conn:
        assert conn.scalar(sa.select(sa.func.count()).select_from(addresses)) == 0
        assert conn.scalar(sa.select(orders.c.address_snapshot).where(orders.c.id == "purchase")) == snapshot
    migrate(url, "upgrade", "head")


@pytest.mark.parametrize("product", ["credits", "pro"])
def test_concurrent_browser_posts_share_a_durable_checkout_attempt(postgres, monkeypatch, product):
    from types import SimpleNamespace
    from routers import credit

    engine, _ = postgres
    seed_orders(engine, 0)
    started, release = threading.Event(), threading.Event()
    provider = []

    def create(**params):
        provider.append(params)
        started.set()
        assert release.wait(8)
        return {"id": "cs_single", "url": "https://checkout.stripe.com/c/pay/cs_single"}

    monkeypatch.setattr(backend_utils, "is_payment_enabled", lambda: True)
    monkeypatch.setattr(credit, "create_stripe_checkout_session_api", create)
    monkeypatch.setattr(subscription_billing.payment_utils, "create_stripe_checkout_session_api", create)

    def begin():
        with Session(engine, autoflush=False) as db:
            if product == "credits":
                return inspect.unwrap(credit.purchase_credits)(
                    request=SimpleNamespace(headers={"idempotency-key": "same-browser-attempt"}),
                    req=credit.CreditPurchaseRequest(amount=5), db=db, current_user=db.get(models.User, "race-user"),
                )
            return subscription_billing.create_pro_pass_checkout(
                db, "race-user", "pro_plus", request_key="same-browser-attempt",
            )

    with ThreadPoolExecutor(max_workers=3) as pool:
        winner = pool.submit(begin)
        try:
            assert started.wait(5)
            delayed = [pool.submit(begin) for _ in range(2)]
            for pending in delayed:
                with pytest.raises(HTTPException) as blocked:
                    pending.result(timeout=5)
                assert blocked.value.status_code == 409 and blocked.value.detail["code"] == "checkout_pending"
            with Session(engine) as db:
                row = db.query(models.DigitalCheckout).one()
                assert row.state == "creating" and row.creation_params == provider[0] and len(provider) == 1
        finally:
            release.set()
        assert winner.result(timeout=5)["session_id"] == "cs_single"
    with Session(engine) as db:
        row = db.query(models.DigitalCheckout).one()
        assert row.state == "pending" and row.stripe_checkout_session_id == "cs_single"


def test_duplicate_event_cannot_ack_an_in_flight_delivery(postgres):
    from stripe_events import handle_delivery

    engine, _ = postgres
    seed_orders(engine, 0)
    started, release = threading.Event(), threading.Event()
    calls = []

    def apply(db, kind, resource):
        calls.append(resource["id"])
        started.set()
        assert release.wait(8)
        return {"status": "success"}

    def deliver():
        with Session(engine) as db:
            return handle_delivery(db, {"id": "evt_single", "livemode": False, "type": "invoice.paid"},
                                   {"id": "in_single"}, apply)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(deliver)
        try:
            assert started.wait(5)
            with pytest.raises(HTTPException) as retry:
                pool.submit(deliver).result(timeout=5)
            assert retry.value.status_code == 503
        finally:
            release.set()
        assert first.result(timeout=5) == deliver() == {"status": "success"}
    assert calls == ["in_single"]


def test_stripe_sales_migration_round_trip_keeps_orders_and_legacy_checkouts(postgres):
    engine, url = postgres
    migrate(url, "upgrade", "c6f30da84279")
    with engine.begin() as conn:
        conn.execute(sa.text("INSERT INTO users (id, email) VALUES ('legacy', 'legacy@example.test')"))
        conn.execute(sa.text("""
            INSERT INTO digital_checkouts (id, user_id, product, state, created_at, next_check_at, attempts)
            VALUES ('old', 'legacy', '{}', 'fulfilled', now(), now(), 0),
                   ('old2', 'legacy', '{}', 'pending', now(), now(), 0)
        """))
        old = sa.Table("orders", sa.MetaData(), autoload_with=conn)
        conn.execute(old.insert().values(id="old-order", user_id="legacy", order_type="credits", status="paid",
                                         price=5, shipping_fee=0, total_price=5))
    migrate(url, "upgrade", "head")
    with Session(engine) as db:
        assert db.get(models.Order, "old-order").stripe_tax_cents is None
        assert db.query(models.DigitalCheckout).filter_by(request_key=None).count() == 2
        db.get(models.DigitalCheckout, "old").request_key = "a" * 64
        db.commit()
        db.get(models.DigitalCheckout, "old2").request_key = "a" * 64
        with pytest.raises(sa.exc.IntegrityError):
            db.commit()
    migrate(url, "downgrade", "c6f30da84279")
    with engine.connect() as conn:
        assert conn.scalar(sa.text("SELECT count(*) FROM digital_checkouts WHERE user_id = 'legacy'")) == 2
        assert conn.scalar(sa.text("SELECT total_price FROM orders WHERE id = 'old-order'")) == 5
        assert not sa.inspect(conn).has_table("stripe_webhook_events")


def test_stripe_long_references_survive_migration_and_protect_downgrade(postgres, monkeypatch):
    from sqlalchemy.orm import sessionmaker
    import database
    import payment_alerts
    from config import settings

    engine, url = postgres
    migrate(url, "upgrade", "head")
    inspector = sa.inspect(engine)
    for table, columns in {
        "users": ["stripe_customer_id"],
        "digital_checkouts": ["stripe_checkout_session_id"],
        "stripe_webhook_events": ["account", "event_id", "object_id"],
        "orders": ["stripe_checkout_session_id", "stripe_payment_intent_id", "stripe_charge_id",
                   "stripe_refund_id", "stripe_invoice_id"],
        "credit_logs": ["source", "idempotency_key"],
    }.items():
        sizes = {column["name"]: column["type"].length for column in inspector.get_columns(table)
                 if column["name"] in columns}
        assert sizes == dict.fromkeys(columns, 512 if table == "credit_logs" else 255)

    sid, intent_id, charge_id = ("session".ljust(255, "1"), "intent".ljust(255, "2"), "payment".ljust(255, "3"))
    now = datetime.now(timezone.utc)
    product = dict(user_id="buyer", kind="credits", credits="50", amount_cents="500", purchase_id="payment")
    with Session(engine) as db:
        db.add_all([models.User(id="buyer", email="buyer@example.test", credits=0),
                    models.User(id="admin", email="admin@example.test")])
        db.commit()
        db.add(models.DigitalCheckout(
            id="payment", user_id="buyer", product=product, state="pending", stripe_checkout_session_id=sid,
            created_at=now, next_check_at=now, paid_observed_at=now - timedelta(minutes=8),
        ))
        db.commit()
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "admin@example.test")
    barrier = threading.Barrier(2)

    def alert(_):
        barrier.wait(timeout=5)
        return payment_alerts.alert_paid_checkouts(now=now)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(alert, range(2))) == [0, 1]
    with Session(engine) as db:
        assert db.query(models.ForumNotification).one().user_id == "admin"
        session = {
            "id": sid, "mode": "payment", "status": "complete", "payment_status": "paid",
            "metadata": product, "currency": "usd", "amount_total": 500,
            "payment_intent": paid_intent(intent_id, charge_id, 500),
        }
        credit_payments.fulfill_stripe_credit_session(db, session)
        assert credit_payments.fulfill_stripe_credit_session(db, session)["duplicate"]
        assert not payment_alerts.overdue_checkouts(db, now).count()
        assert db.query(models.CreditLog).one().source == "Stripe: " + sid
        assert db.query(models.Order).one().stripe_charge_id == charge_id
    with pytest.raises(AssertionError, match="Downgrade would truncate"):
        migrate(url, "downgrade", "f4b813c659ad")
    with Session(engine) as db:
        assert db.query(models.Order).one().stripe_payment_intent_id == intent_id
        assert db.query(models.CreditLog).one().idempotency_key == "stripe_credit:" + sid


@pytest.mark.parametrize("succeeds,retain", [(True, False), (True, True), (False, True)])
def test_text_pet_migration_and_same_request_concurrency(postgres, monkeypatch, succeeds, retain):
    """Real row locks protect the charge, refund and library insert across modes."""
    from unittest.mock import Mock
    import pet_photo
    from test_pets import DOG

    engine, url = postgres
    migrate(url, "upgrade", "9ac0b43d7e61")
    migrate(url, "upgrade", "head")
    migrate(url, "downgrade", "9ac0b43d7e61")
    migrate(url, "upgrade", "head")
    with Session(engine) as db:
        db.add(models.User(id="caller", email="caller@example.invalid", credits=5))
        db.commit()
    monkeypatch.setattr(pet_photo.settings, "PET_TEXT_ENABLED", True)
    monkeypatch.setattr(pet_photo, "connection", Mock())
    monkeypatch.setattr(pet_photo, "_text_queue", Mock())
    monkeypatch.setattr(pet_photo.Worker, "all", Mock(return_value=[object()]))
    monkeypatch.setattr(pet_photo.connection, "eval", Mock(return_value=0))
    monkeypatch.setattr(pet_photo, "_enqueue_text", Mock())
    request_id = uuid4()

    def race(callback):
        barrier = threading.Barrier(5)

        def run(_):
            with Session(engine) as db:
                owner = db.get(models.User, "caller")
                barrier.wait(timeout=10)
                return callback(db, owner)

        with ThreadPoolExecutor(max_workers=5) as pool:
            return list(pool.map(run, range(5)))

    prompt = "Corgi with white socks"
    receipts = race(lambda db, owner: pet_photo.create_text_job(
        request_id, "dog", prompt, True, True, db, owner, retain_generation_details=retain))
    pet_photo._enqueue_text.assert_called_once()
    assert len({receipt["id"] for receipt in receipts}) == 1
    if retain:
        with pytest.raises(AssertionError, match="jobs are in flight"):
            migrate(url, "downgrade", "ebd4c1a79302")
    pet_photo.connection.get.return_value = prompt.encode()
    task = Mock()
    task.get_status.return_value = "finished"
    task.return_value.return_value = {"species": "dog", "config": DOG} if succeeds else {"error": "pet_species_mismatch"}
    monkeypatch.setattr(pet_photo.Job, "fetch", Mock(return_value=task))
    monkeypatch.setattr(pet_photo.settings, "PET_TEXT_ENABLED", False)
    results = race(lambda db, owner: pet_photo.photo_job_status(request_id, db, owner))
    assert len({result["status"] for result in results}) == 1
    with Session(engine) as db:
        job = db.query(models.PetPhotoJob).one()
        assert job.text_species == "dog" and job.retain_generation_details is retain
        assert db.query(models.PetReferenceImage).count() == 0
        if succeeds and retain:
            details = db.query(models.PetTextPrompt).one()
            assert details.prompt == prompt and details.pet_id == job.saved_pet_id
            pet_photo.connection.get.assert_called_once_with(pet_photo.TEXT_PROMPT_PREFIX + job.id)
        else:
            assert db.query(models.PetTextPrompt).count() == 0
            pet_photo.connection.get.assert_not_called()
        if succeeds:
            assert db.query(models.Pet).one().source_type == "text-to-pet"
            assert all(item["status"] == "completed" for item in results)
            assert db.query(models.CreditLog).one().amount == -5
            assert db.get(models.User, "caller").credits == 0
        else:
            assert db.query(models.Pet).count() == 0
            assert all(item["credits_refunded"] for item in results)
            assert sorted(log.amount for log in db.query(models.CreditLog)) == [-5, 5]
            assert db.get(models.User, "caller").credits == 5
    with pytest.raises(AssertionError, match="Text pet history exists"):
        migrate(url, "downgrade", "9ac0b43d7e61")
