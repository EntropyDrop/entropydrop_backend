from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock

import pytest
import requests

import auth
import models
import payment_utils
import subscription_lifecycle as lifecycle
from main import app
from routers import order


@pytest.fixture
def account(db, monkeypatch):
    user = models.User(id="subscription-test", email="subscriber@example.test", credits=0)
    db.add(user)
    db.commit()
    app.dependency_overrides[auth.get_current_user] = lambda: user
    monkeypatch.setattr(order.settings, "STRIPE_PRO_PLUS_PRICE_ID", "price_plus")
    monkeypatch.setattr(order.settings, "STRIPE_PRO_MAX_PRICE_ID", "price_max")
    monkeypatch.setattr("subscription_billing.settings.STRIPE_PRO_PLUS_PRICE_ID", "price_plus")
    monkeypatch.setattr("subscription_billing.settings.STRIPE_PRO_MAX_PRICE_ID", "price_max")
    sig_material = "_".join(["whsec", "lifecycle"])
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", sig_material)
    monkeypatch.setattr(order.backend_utils, "is_payment_enabled", lambda: True)
    monkeypatch.setattr(payment_utils, "verify_stripe_webhook_signature", lambda *args: True)
    yield user
    app.dependency_overrides.pop(auth.get_current_user, None)


@pytest.fixture
def stripe_mock(account, monkeypatch):
    sessions, subs, requests_by_key, cancels, creates, expires = {}, {}, {}, [], [], []

    def sub_data(sid, status="active", days=2, price_id="price_plus"):
        paid = lifecycle.now() - timedelta(days=days)
        paid_ts = int(paid.timestamp())
        return {
            "id": sid,
            "customer": "cus_sub_test",
            "status": status,
            "metadata": {"user_id": account.id, "price_id": price_id},
            "created": paid_ts,
            "current_period_start": paid_ts,
            "current_period_end": paid_ts + 30 * 86400,
            "items": {"data": [{"id": f"si_{sid}", "price": {"id": price_id}}]},
            "latest_invoice": {
                "id": f"in_{sid}",
                "status": "paid",
                "currency": "usd",
                "amount_paid": 800 if price_id == "price_plus" else 2000,
                "payment_intent": f"pi_{sid}",
                "status_transitions": {"paid_at": paid_ts},
            },
        }

    def create_session(**kwargs):
        creates.append(kwargs)
        key = kwargs["idempotency_key"]
        if key not in requests_by_key:
            cs_id = f"cs_test_sub_{len(requests_by_key) + 1}"
            requests_by_key[key] = cs_id
            sessions[cs_id] = {
                "id": cs_id,
                "mode": "subscription",
                "status": "open",
                "url": f"https://checkout.stripe.com/c/pay/{cs_id}",
                "client_reference_id": account.id,
                "metadata": deepcopy(kwargs.get("metadata") or {}),
                "subscription": None,
            }
        return deepcopy(sessions[requests_by_key[key]])

    def get_session(cs_id, **_kw):
        return deepcopy(sessions[cs_id])

    def expire_session(cs_id):
        expires.append(cs_id)
        sessions[cs_id]["status"] = "expired"
        return deepcopy(sessions[cs_id])

    def get_sub(sid, **_kw):
        return deepcopy(subs[sid])

    def cancel_sub(sid, **_kw):
        cancels.append(sid)
        subs[sid]["status"] = "canceled"
        subs[sid]["canceled_at"] = int(lifecycle.now().timestamp())
        return deepcopy(subs[sid])

    def modify_sub(sid, *, price_id, **_kw):
        subs[sid] = sub_data(sid, status="active", days=0, price_id=price_id)
        return deepcopy(subs[sid])

    monkeypatch.setattr(payment_utils, "create_stripe_checkout_session_api", create_session)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", get_session)
    monkeypatch.setattr(order, "get_stripe_checkout_session_api", get_session)
    monkeypatch.setattr(payment_utils, "expire_stripe_checkout_session_api", expire_session)
    monkeypatch.setattr(payment_utils, "get_stripe_subscription_api", get_sub)
    monkeypatch.setattr(order, "get_stripe_subscription_api", get_sub)
    monkeypatch.setattr(payment_utils, "cancel_stripe_subscription_api", cancel_sub)
    monkeypatch.setattr(payment_utils, "modify_stripe_subscription_api", modify_sub)
    return {
        "sessions": sessions,
        "subs": subs,
        "sub_data": sub_data,
        "create_session": create_session,
        "get_sub": get_sub,
        "cancel_sub": cancel_sub,
        "cancels": cancels,
        "creates": creates,
        "expires": expires,
    }


def start_checkout(client, tier="pro_plus", url="https://entropydrop.com/credits"):
    return client.post("/api/orders/subscription/create", json={"tier": tier, "return_url": url})


def send_sub_event(client, sid, event_type="customer.subscription.deleted"):
    obj = {"id": sid}
    if event_type == "customer.subscription.deleted":
        obj["canceled_at"] = int(lifecycle.now().timestamp())
    return client.post("/api/webhooks/stripe", json={"id": f"evt_{sid}_{event_type}", "type": event_type, "data": {"object": obj}})


def bind(db, user, stripe_mock, sid="sub_current", status="active"):
    stripe_mock["subs"][sid] = stripe_mock["sub_data"](sid, status)
    user.stripe_subscription_id = sid
    user.stripe_subscription_status = status
    db.commit()


def test_repeated_checkout_reuses_one_session_then_activate_and_cancel(client, db, account, stripe_mock):
    first, second = start_checkout(client), start_checkout(client)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(stripe_mock["creates"]) == 1
    cs_id = first.json()["session_id"]
    stripe_mock["subs"]["sub_1"] = stripe_mock["sub_data"]("sub_1", "active")
    stripe_mock["sessions"][cs_id]["status"] = "complete"
    stripe_mock["sessions"][cs_id]["subscription"] = "sub_1"
    assert client.post("/api/orders/subscription/activate", json={"session_id": cs_id}).status_code == 200
    assert client.post("/api/users/me/cancel_subscription").status_code == 200
    assert stripe_mock["subs"]["sub_1"]["status"] == "canceled"
    assert db.query(models.StripeSubscription).count() == 1


def test_active_pro_plus_upgrades_in_place_to_pro_max(client, db, account, stripe_mock):
    bind(db, account, stripe_mock, sid="sub_upgrade", status="active")
    row = lifecycle.remember(db, account, "sub_upgrade", stripe_mock["subs"]["sub_upgrade"])
    row.price_id = "price_plus"
    db.commit()
    res = start_checkout(client, tier="pro_max")
    assert res.status_code == 200
    assert res.json()["upgraded"] is True
    assert res.json()["subscription_id"] == "sub_upgrade"
    assert client.post("/api/orders/subscription/activate", json={"subscription_id": "sub_upgrade"}).status_code == 200
    db.refresh(account)
    assert account.pro_level == "pro-max"


def test_old_cancellation_cannot_hide_or_prevent_cancelling_current_subscription(client, db, account, stripe_mock):
    bind(db, account, stripe_mock)
    stripe_mock["subs"]["sub_old"] = stripe_mock["sub_data"]("sub_old", "canceled", days=50)
    assert send_sub_event(client, "sub_old").status_code == 200
    db.refresh(account)
    assert (account.stripe_subscription_id, account.stripe_subscription_status) == ("sub_current", "active")
    assert client.post("/api/users/me/cancel_subscription").status_code == 200
    assert stripe_mock["subs"]["sub_current"]["status"] == "canceled"


def test_provider_confirmed_terminal_state_survives_stale_active_snapshot(client, db, account, stripe_mock):
    bind(db, account, stripe_mock)
    assert send_sub_event(client, "sub_current", "customer.subscription.deleted").status_code == 200
    assert send_sub_event(client, "sub_current", "customer.subscription.updated").status_code == 200
    db.refresh(account)
    assert account.stripe_subscription_status == "canceled"


def test_cancel_timeout_is_persisted_blocks_new_checkout_and_worker_retries(client, db, account, stripe_mock, monkeypatch):
    bind(db, account, stripe_mock)
    monkeypatch.setattr(payment_utils, "cancel_stripe_subscription_api", Mock(side_effect=requests.Timeout()))
    assert client.post("/api/users/me/cancel_subscription").status_code == 503
    db.expire_all()
    row = db.query(models.StripeSubscription).one()
    assert row.cancel_requested_at and not row.cancelled_at
    assert account.stripe_subscription_status == "cancellation_pending"
    assert start_checkout(client).status_code == 409
    monkeypatch.setattr(payment_utils, "cancel_stripe_subscription_api", stripe_mock["cancel_sub"])
    from conftest import TestingSessionLocal

    monkeypatch.setattr("database.SessionLocal", TestingSessionLocal)
    row.next_check_at = lifecycle.now() - timedelta(seconds=1)
    db.commit()
    lifecycle.reconcile_cancellations()
    db.expire_all()
    assert db.query(models.StripeSubscription).one().cancelled_at
    assert account.stripe_subscription_status == "canceled"


def test_creation_timeout_replays_same_idempotency_key(client, db, account, stripe_mock, monkeypatch):
    def lost_response(**kwargs):
        stripe_mock["create_session"](**kwargs)
        raise requests.Timeout()

    monkeypatch.setattr(payment_utils, "create_stripe_checkout_session_api", lost_response)
    assert start_checkout(client).status_code == 503
    assert db.query(models.StripeSubscription).one().request_id
    monkeypatch.setattr(payment_utils, "create_stripe_checkout_session_api", stripe_mock["create_session"])
    assert start_checkout(client, url="https://entropydrop.com/pro").status_code == 200
    assert len(stripe_mock["sessions"]) == 1
    assert stripe_mock["creates"][0]["idempotency_key"] == stripe_mock["creates"][1]["idempotency_key"]


def test_expired_creation_idempotency_window_never_creates_again(client, db, account, stripe_mock):
    db.add(
        models.StripeSubscription(
            user_id=account.id,
            request_id="stale-request",
            price_id="price_plus",
            return_url="https://entropydrop.com/credits",
            create_requested_at=lifecycle.now() - timedelta(hours=25),
        )
    )
    db.commit()
    assert start_checkout(client).status_code == 409
    assert not stripe_mock["creates"]


def test_switching_tier_during_open_checkout_expires_previous_session(client, db, account, stripe_mock):
    first = start_checkout(client, tier="pro_plus")
    assert first.status_code == 200
    second = start_checkout(client, tier="pro_max")
    assert second.status_code == 200
    assert second.json()["session_id"] != first.json()["session_id"]
    assert stripe_mock["expires"] == [first.json()["session_id"]]
