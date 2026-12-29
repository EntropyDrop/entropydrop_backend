"""Stripe webhook signature and manual Pro pass checkout webhook tests."""
import hashlib
import hmac
import json
import time

import pytest

import auth
import backend_utils
import models
import payment_utils
from main import app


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
            "status": "succeeded",
            "latest_charge": {
                "id": f"ch_{session_id}", "payment_intent": f"pi_{session_id}",
                "status": "succeeded", "currency": "usd", "amount_captured": amount_cents,
                "amount_refunded": 0, "disputed": False,
            },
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
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", lambda *a, **kw: session_obj)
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
    assert user.credits == 100
    assert db.query(models.Order).filter_by(stripe_checkout_session_id="cs_wh_pro_1").count() == 1
    assert db.query(models.CreditLog).filter_by(action="subscription_grant").count() == 1


def test_stripe_webhook_rejects_unknown_pro_pass_owner(monkeypatch, client, db):
    sig_material = "_".join(["whsec", "missing"])
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", sig_material)
    monkeypatch.setattr("payment_utils.verify_stripe_webhook_signature", lambda *args: True)

    session_obj = pro_pass_checkout_payload("cs_wh_no_owner", user_id="MISSINGUSER00001")
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", lambda *a, **kw: session_obj)
    response = client.post(
        "/api/webhooks/stripe",
        json={"id": "evt_no_owner", "type": "checkout.session.completed", "data": {"object": session_obj}},
    )
    assert response.status_code == 404
    assert db.query(models.Order).filter_by(stripe_checkout_session_id="cs_wh_no_owner").count() == 0


@pytest.mark.parametrize(("product", "days", "dollars", "grant"), [
    ("credits", None, 5, 50), ("credits", None, 10, 100),
    ("credits", None, 20, 200), ("credits", None, 50, 500),
    ("pro_plus", 31, 8, 100), ("pro_plus", 93, 21, 100), ("pro_plus", 372, 76, 100),
    ("pro_max", 31, 20, 300), ("pro_max", 93, 54, 300), ("pro_max", 372, 192, 300),
])
def test_digital_catalog_checkout_to_receipt_while_paused(
    client, db, monkeypatch, product, days, dollars, grant,
):
    """Use the real checkout metadata, then pause sales before a late payment arrives."""
    user = models.User(id="catalog-buyer", email="buyer@example.test", credits=0, terms_agreed=True)
    db.add(user)
    db.commit()
    app.dependency_overrides[auth.get_current_user] = lambda: user
    backend_utils.redis_conn.delete("config:figure_orders_enabled")
    session_id = "cs_catalog_test"
    captured = {}
    pack = product == "credits"
    return_url = "https://entropydrop.com/" + ("credits" if pack else "pro")
    create_path = "/api/credits/purchase" if pack else "/api/orders/subscription/create"
    confirm_path = "/api/credits/capture" if pack else "/api/orders/subscription/activate"

    def create(**kwargs):
        captured.update(kwargs)
        return {"id": session_id, "url": f"https://checkout.stripe.com/c/pay/{session_id}"}

    monkeypatch.setattr("routers.credit.create_stripe_checkout_session_api", create)
    monkeypatch.setattr(payment_utils, "create_stripe_checkout_session_api", create)
    fields = {"amount": dollars} if pack else {"tier": product, "duration_days": days, "action": "purchase"}
    response = client.post(create_path, json={**fields, "return_url": return_url})
    assert response.status_code == 200, response.text
    assert response.json()["session_id"] == session_id
    assert captured["mode"] == "payment"
    assert captured["success_url"] == return_url + "?session_id={CHECKOUT_SESSION_ID}"
    assert captured["cancel_url"] == return_url + "?checkout_cancelled=1"
    line, = captured["line_items"]
    assert line["quantity"] == 1
    assert line["price_data"]["currency"] == "usd"
    assert line["price_data"]["unit_amount"] == dollars * 100
    if not pack:
        description = line["price_data"]["product_data"]["description"]
        assert f"{grant} Credits" in description
        if days > 31:
            assert f"{grant * (days // 31):,} total" in description
    assert db.query(models.CreditLog).count() == 0

    backend_utils.redis_conn.set("config:payment_enabled", 0)
    assert client.post(create_path, json=fields).status_code == 503
    session = {
        "id": session_id, "mode": captured["mode"], "status": "complete", "payment_status": "paid",
        "metadata": captured["metadata"], "currency": "usd", "amount_total": dollars * 100,
        "created": int(time.time()), "client_reference_id": captured["client_reference_id"],
        "payment_intent": {"id": "pi_catalog", "status": "succeeded", "latest_charge": {
            "id": "ch_catalog", "payment_intent": "pi_catalog", "currency": "usd", "status": "succeeded",
            "amount_captured": dollars * 100, "amount_refunded": 0, "disputed": False,
        }},
    }

    def retrieve(identifier, *, expand):
        assert identifier == session_id and expand == ["payment_intent.latest_charge"]
        return session

    monkeypatch.setattr("routers.credit.get_stripe_checkout_session_api", retrieve)
    monkeypatch.setattr("routers.order.get_stripe_checkout_session_api", retrieve)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", retrieve)
    monkeypatch.setattr(payment_utils, "get_stripe_charge_items_api", lambda *_: {"data": [], "has_more": False})
    sig_material = "catalog-test-only"
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", sig_material)
    # Webhook payloads usually contain a reference, unlike an expanded session retrieved on return.
    event = {**session, "payment_intent": "pi_catalog"}
    for event_type in ("checkout.session.async_payment_succeeded", "checkout.session.completed"):
        raw = json.dumps({"type": event_type, "data": {"object": event}}).encode()
        hook = client.post("/api/webhooks/stripe", content=raw, headers={
            "content-type": "application/json", "stripe-signature": sign_stripe_body(raw, sig_material),
        })
        assert hook.status_code == 200, hook.text
    confirmation = client.post(confirm_path, json={"session_id": session_id})
    assert confirmation.status_code == 200, confirmation.text
    assert confirmation.json()["duplicate"] is True
    if not pack:
        assert confirmation.json()["pro_credit_grants_remaining"] == days // 31 - 1
        assert bool(confirmation.json()["pro_credit_next_grant_at"]) == (days > 31)

    history = client.get("/api/orders?include_credit_purchases=true")
    assert history.status_code == 200
    order, = history.json()["items"]
    assert order["status"] == "paid" and order["total_price"] == dollars
    snapshot = client.get(f"/api/orders/{order['id']}/payment-status")
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["total_cents"] == dollars * 100
    assert snapshot.json()["status"] == "paid"
    db.refresh(user)
    assert user.credits == db.query(models.CreditLog).one().amount == grant
    assert db.query(models.Order).one().stripe_checkout_session_id == session_id
