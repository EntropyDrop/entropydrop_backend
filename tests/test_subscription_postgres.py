"""Subscription row-lock races on disposable PostgreSQL databases."""
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy.orm import Session

import models
import payment_utils
import subscription_lifecycle as lifecycle
from database import Base
from test_postgres_review import postgres

pytestmark = pytest.mark.skipif(not os.environ.get("REVIEW_POSTGRES_URL"), reason="Requires disposable PostgreSQL")


def seed(engine):
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(models.User(id="race-user", email="race@example.test", credits=0))
        db.commit()


def test_concurrent_checkouts_create_only_one_stripe_session(postgres, monkeypatch):
    engine, _ = postgres
    seed(engine)
    calls = []
    session_obj = {
        "id": "cs_test_race_one",
        "mode": "subscription",
        "status": "open",
        "url": "https://checkout.stripe.com/c/pay/cs_test_race_one",
        "client_reference_id": "race-user",
        "subscription": None,
    }

    def create_session(**kwargs):
        calls.append(kwargs["idempotency_key"])
        return deepcopy(session_obj)

    monkeypatch.setattr(payment_utils, "create_stripe_checkout_session_api", create_session)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", lambda *a, **kw: deepcopy(session_obj))
    barrier = threading.Barrier(2)

    def checkout(_):
        with Session(engine) as db:
            barrier.wait(timeout=5)
            return lifecycle.create_checkout(db, "race-user", "price_plus", "https://entropydrop.com/credits")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(checkout, range(2)))
    assert results[0] == results[1]
    assert len(calls) == 1
    with Session(engine) as db:
        assert db.query(models.StripeSubscription).count() == 1


def test_cancellation_serializes_with_late_activation(postgres, monkeypatch):
    engine, _ = postgres
    seed(engine)
    with Session(engine) as db:
        user = db.get(models.User, "race-user")
        user.stripe_subscription_id, user.stripe_subscription_status = "sub_race", "active"
        db.commit()
    remote = {
        "id": "sub_race",
        "metadata": {"user_id": "race-user"},
        "status": "active",
        "created": int((lifecycle.now() - timedelta(days=1)).timestamp()),
    }
    entered, activate_started, release = threading.Event(), threading.Event(), threading.Event()
    monkeypatch.setattr(payment_utils, "get_stripe_subscription_api", lambda *a, **kw: deepcopy(remote))

    def cancel(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        remote["status"] = "canceled"
        return deepcopy(remote)

    monkeypatch.setattr(payment_utils, "cancel_stripe_subscription_api", cancel)

    def cancel_request():
        with Session(engine) as db:
            return lifecycle.cancel_all(db, "race-user")

    def activate():
        with Session(engine) as db:
            db.get(models.User, "race-user")
            activate_started.set()
            user = lifecycle.lock_user(db, "race-user")
            row = lifecycle.remember(db, user, "sub_race", payment_utils.get_stripe_subscription_api("sub_race"))
            result = lifecycle.select_contract(db, user, row, explicit=True)
            db.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancelled = pool.submit(cancel_request)
        assert entered.wait(timeout=5)
        activated = pool.submit(activate)
        assert activate_started.wait(timeout=5)
        release.set()
        assert cancelled.result(timeout=10)["status"] == "success"
        assert activated.result(timeout=10) is False
    with Session(engine) as db:
        assert db.get(models.User, "race-user").stripe_subscription_status == "canceled"
        assert db.query(models.StripeSubscription).one().cancelled_at


def test_contract_loaded_before_lock_cannot_overwrite_committed_cancellation(postgres):
    engine, _ = postgres
    seed(engine)
    data = {"id": "sub_stale", "metadata": {"user_id": "race-user"}, "status": "active"}
    with Session(engine) as db:
        user = lifecycle.lock_user(db, "race-user")
        row = lifecycle.remember(db, user, "sub_stale", data)
        lifecycle.select_contract(db, user, row)
        db.commit()
    with Session(engine) as stale, Session(engine) as cancelling:
        old_snapshot = stale.query(models.StripeSubscription).one()
        assert old_snapshot.cancelled_at is None
        user = lifecycle.lock_user(cancelling, "race-user")
        lifecycle.remember(cancelling, user, "sub_stale", {**data, "status": "canceled"})
        cancelling.commit()
        user = lifecycle.lock_user(stale, "race-user")
        row = lifecycle.remember(stale, user, "sub_stale", data)
        lifecycle.select_contract(stale, user, row)
        stale.commit()
        assert row.cancelled_at and user.stripe_subscription_status == "canceled"
