import hashlib
import hmac
import json
import time

import models
import payment_utils


def sign_stripe_body(body: bytes, sig_material: str, timestamp: int | None = None) -> str:
    ts = int(timestamp if timestamp is not None else time.time())
    signed_payload = f"{ts}.{body.decode('utf-8')}".encode("utf-8")
    digest = hmac.new(sig_material.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def stripe_sub_payload(sub_id: str, *, user_id: str, status: str = "active", price_id: str = "price_plus", paid: bool = True):
    now_ts = int(time.time()) - 60
    sub = {
        "id": sub_id,
        "status": status,
        "customer": f"cus_{user_id[:8]}",
        "metadata": {"user_id": user_id, "price_id": price_id},
        "current_period_start": now_ts,
        "current_period_end": now_ts + 30 * 86400,
        "items": {"data": [{"id": f"si_{sub_id}", "price": {"id": price_id}}]},
    }
    if paid:
        sub["latest_invoice"] = {
            "id": f"in_{sub_id}",
            "status": "paid",
            "currency": "usd",
            "amount_paid": 800,
            "payment_intent": f"pi_{sub_id}",
            "status_transitions": {"paid_at": now_ts},
        }
    return sub


def test_stripe_webhook_rejects_missing_config(monkeypatch, client):
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", "")
    response = client.post("/skin/api/webhooks/stripe", json={"type": "customer.subscription.created"})
    assert response.status_code == 400
    assert response.json()["detail"] == "Stripe webhook secret is not configured"


def test_verify_stripe_webhook_signature_validates_hmac_and_timestamp():
    sig_material = "_".join(["whsec", "unit"])
    body = json.dumps({"id": "evt_1", "type": "ping"}).encode("utf-8")
    header = sign_stripe_body(body, sig_material)
    assert payment_utils.verify_stripe_webhook_signature({"stripe-signature": header}, body, sig_material) is True
    assert payment_utils.verify_stripe_webhook_signature({"stripe-signature": "t=100,v1=deadbeef"}, body, sig_material) is False
    stale = sign_stripe_body(body, sig_material, timestamp=int(time.time()) - 900)
    assert payment_utils.verify_stripe_webhook_signature({"stripe-signature": stale}, body, sig_material) is False


def test_stripe_webhook_dual_route_subscription_lifecycle(monkeypatch, client, db):
    sig_material = "_".join(["whsec", "dual"])
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", sig_material)
    monkeypatch.setattr("subscription_billing.settings.STRIPE_PRO_PLUS_PRICE_ID", "price_plus")
    monkeypatch.setattr("subscription_billing.settings.STRIPE_PRO_MAX_PRICE_ID", "price_max")

    user_new = models.User(id="USERWHNEW0001", email="webhook_new@example.com", stripe_subscription_id="sub_new_123")
    user_legacy = models.User(id="USERWHLEGACY01", email="webhook_legacy@example.com", stripe_subscription_id="sub_legacy_123")
    db.add_all([user_new, user_legacy])
    db.commit()

    subs = {
        "sub_new_123": stripe_sub_payload("sub_new_123", user_id=user_new.id),
        "sub_legacy_123": stripe_sub_payload("sub_legacy_123", user_id=user_legacy.id),
    }
    monkeypatch.setattr(payment_utils, "get_stripe_subscription_api", lambda sid, **kw: subs[sid])

    def post_event(path: str, payload: dict):
        raw = json.dumps(payload).encode("utf-8")
        return client.post(
            path,
            content=raw,
            headers={"content-type": "application/json", "stripe-signature": sign_stripe_body(raw, sig_material)},
        )

    assert post_event("/api/webhooks/stripe", {"id": "evt_1", "type": "customer.subscription.created", "data": {"object": {"id": "sub_new_123"}}}).status_code == 200
    db.refresh(user_new)
    assert user_new.stripe_subscription_status == "active"

    assert post_event("/skin/api/webhooks/stripe", {"id": "evt_2", "type": "customer.subscription.created", "data": {"object": {"id": "sub_legacy_123"}}}).status_code == 200
    db.refresh(user_legacy)
    assert user_legacy.stripe_subscription_status == "active"

    assert post_event("/api/webhooks/stripe", {"id": "evt_3", "type": "customer.subscription.deleted", "data": {"object": {"id": "sub_new_123", "canceled_at": int(time.time())}}}).status_code == 200
    db.refresh(user_new)
    assert user_new.stripe_subscription_status == "canceled"

    assert post_event("/skin/api/webhooks/stripe", {"id": "evt_4", "type": "customer.subscription.deleted", "data": {"object": {"id": "sub_legacy_123", "canceled_at": int(time.time())}}}).status_code == 200
    db.refresh(user_legacy)
    assert user_legacy.stripe_subscription_status == "canceled"


def test_stripe_webhook_invoice_paid_grants_credits_once_and_links_metadata_owner(monkeypatch, client, db):
    sig_material = "_".join(["whsec", "inv"])
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", sig_material)
    monkeypatch.setattr("subscription_billing.settings.STRIPE_PRO_PLUS_PRICE_ID", "price_plus")
    monkeypatch.setattr("payment_utils.verify_stripe_webhook_signature", lambda *args: True)

    user = models.User(id="USERRACE00000001", email="race@example.com", credits=0)
    db.add(user)
    db.commit()

    sub = stripe_sub_payload("sub_race_1", user_id=user.id)
    monkeypatch.setattr(payment_utils, "get_stripe_subscription_api", lambda sid, **kw: sub)

    event = {
        "id": "evt_inv_race_1",
        "type": "invoice.paid",
        "data": {
            "object": {
                "id": "in_race_1",
                "subscription": "sub_race_1",
                "status": "paid",
                "currency": "usd",
                "amount_paid": 800,
                "payment_intent": "pi_race_1",
                "status_transitions": {"paid_at": sub["current_period_start"]},
            }
        },
    }

    for route in ("/api/webhooks/stripe", "/skin/api/webhooks/stripe"):
        response = client.post(route, json=event)
        assert response.status_code == 200
        assert response.json() == {"status": "success"}

    db.refresh(user)
    assert user.stripe_subscription_id == "sub_race_1"
    assert user.stripe_subscription_status == "active"
    assert user.pro_level == "pro-plus"
    assert user.credits == 80
    assert db.query(models.Order).filter_by(stripe_checkout_session_id="in_race_1").count() == 1
    assert db.query(models.CreditLog).filter_by(action="subscription_grant").count() == 1


def test_stripe_webhook_retries_when_verified_owner_is_unknown(monkeypatch, client, db):
    sig_material = "_".join(["whsec", "missing"])
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", sig_material)
    monkeypatch.setattr("subscription_billing.settings.STRIPE_PRO_PLUS_PRICE_ID", "price_plus")
    monkeypatch.setattr("payment_utils.verify_stripe_webhook_signature", lambda *args: True)
    sub = stripe_sub_payload("sub_no_owner", user_id="MISSINGUSER00001")
    monkeypatch.setattr(payment_utils, "get_stripe_subscription_api", lambda sid, **kw: sub)

    response = client.post(
        "/api/webhooks/stripe",
        json={
            "id": "evt_no_owner",
            "type": "invoice.paid",
            "data": {
                "object": {
                    "id": "in_no_owner",
                    "subscription": "sub_no_owner",
                    "status": "paid",
                    "currency": "usd",
                    "amount_paid": 800,
                    "status_transitions": {"paid_at": sub["current_period_start"]},
                }
            },
        },
    )
    assert response.status_code == 409
    assert db.query(models.Order).filter_by(stripe_checkout_session_id="in_no_owner").count() == 0
