"""Stripe webhook signature and manual Pro pass checkout webhook tests."""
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


def pro_pass_checkout_payload(
    session_id: str,
    *,
    user_id: str,
    tier: str = "pro_plus",
    duration_days: int = 31,
    cycles: int = 1,
    amount_cents: int = 800,
    payment_status: str = "paid",
):
    now_ts = int(time.time()) - 60
    pro_level = "pro-max" if tier == "pro_max" else "pro-plus"
    return {
        "id": session_id,
        "mode": "payment",
        "status": "complete",
        "payment_status": payment_status,
        "currency": "usd",
        "amount_total": amount_cents,
        "created": now_ts,
        "customer": f"cus_{user_id[:8]}",
        "metadata": {
            "kind": "pro_pass",
            "user_id": user_id,
            "tier": tier,
            "pro_level": pro_level,
            "duration_days": str(duration_days),
            "cycles": str(cycles),
            "amount_cents": str(amount_cents),
        },
        "payment_intent": {
            "id": f"pi_{session_id}",
            "created": now_ts,
            "latest_charge": {"id": f"ch_{session_id}"},
        },
    }


def test_stripe_webhook_rejects_missing_config(monkeypatch, client):
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", "")
    response = client.post("/skin/api/webhooks/stripe", json={"type": "checkout.session.completed"})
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


def test_stripe_webhook_dual_route_pro_pass_fulfillment_and_idempotency(monkeypatch, client, db):
    sig_material = "_".join(["whsec", "dual"])
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", sig_material)

    user = models.User(id="USERRACE00000001", email="race@example.com", credits=0)
    db.add(user)
    db.commit()

    session_obj = pro_pass_checkout_payload("cs_wh_pro_1", user_id=user.id)
    event = {
        "id": "evt_wh_pro_1",
        "type": "checkout.session.completed",
        "data": {"object": session_obj},
    }

    for route in ("/api/webhooks/stripe", "/skin/api/webhooks/stripe"):
        raw = json.dumps(event).encode("utf-8")
        response = client.post(
            route,
            content=raw,
            headers={"content-type": "application/json", "stripe-signature": sign_stripe_body(raw, sig_material)},
        )
        assert response.status_code == 200
        assert response.json() == {"status": "success"}

    db.refresh(user)
    assert user.pro_level == "pro-plus"
    assert user.is_pro is True
    assert user.credits == 90
    assert db.query(models.Order).filter_by(stripe_checkout_session_id="cs_wh_pro_1").count() == 1
    assert db.query(models.CreditLog).filter_by(action="subscription_grant").count() == 1


def test_stripe_webhook_rejects_unknown_pro_pass_owner(monkeypatch, client, db):
    sig_material = "_".join(["whsec", "missing"])
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", sig_material)
    monkeypatch.setattr("payment_utils.verify_stripe_webhook_signature", lambda *args: True)

    session_obj = pro_pass_checkout_payload("cs_wh_no_owner", user_id="MISSINGUSER00001")
    response = client.post(
        "/api/webhooks/stripe",
        json={"id": "evt_no_owner", "type": "checkout.session.completed", "data": {"object": session_obj}},
    )
    assert response.status_code == 404
    assert db.query(models.Order).filter_by(stripe_checkout_session_id="cs_wh_no_owner").count() == 0
