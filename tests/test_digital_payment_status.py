"""The order page can verify a past digital sale without enabling new charges."""

import pytest

from auth import get_current_user
from main import app
import backend_utils
import models
import payment_utils


@pytest.fixture
def payment(db, monkeypatch):
    backend_utils.redis_conn.delete("config:payment_enabled", "config:figure_orders_enabled")
    user = models.User(id="buyer", email="buyer@example.test", credits=75, pro_level="pro-plus")
    order = models.Order(
        id="order", user_id=user.id, order_type="subscription", status="paid", price=8,
        shipping_fee=0, total_price=8, stripe_checkout_session_id="cs_demo",
        stripe_payment_intent_id="pi_demo", stripe_charge_id="ch_demo",
    )
    db.add_all([user, order])
    db.commit()
    session = {
        "id": "cs_demo", "mode": "payment", "payment_status": "paid", "amount_total": 800,
        "currency": "usd", "metadata": {"user_id": user.id, "amount_cents": "800", "kind": "pro_pass"},
        "payment_intent": {"id": "pi_demo", "status": "succeeded", "latest_charge": {
            "id": "ch_demo", "payment_intent": "pi_demo", "status": "succeeded", "currency": "usd",
            "amount_captured": 800, "amount_refunded": 0, "disputed": False,
        }},
    }
    history = {"refunds": {"data": [], "has_more": False}, "disputes": {"data": [], "has_more": False}}
    calls = []

    def get_session(session_id, *, expand):
        assert session_id == "cs_demo" and expand == ["payment_intent.latest_charge"]
        calls.append("session")
        return session

    def get_history(charge, resource):
        assert charge == "ch_demo"
        calls.append(resource)
        return history[resource]

    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", get_session)
    monkeypatch.setattr(payment_utils, "get_stripe_charge_items_api", get_history)
    monkeypatch.setattr(payment_utils.requests, "post", lambda *args, **kwargs: pytest.fail("unexpected POST"))
    app.dependency_overrides[get_current_user] = lambda: user
    yield session, history, user, order, calls
    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize("state,amount,expected", [
    ("succeeded", 800, "refunded"), ("succeeded", 125, "partially_refunded"),
    ("pending", 200, "refund_pending"), ("requires_action", 100, "refund_pending"),
    ("failed", 800, "paid"), ("canceled", 100, "paid"),
])
def test_confirmed_refund_totals_without_any_entitlement_change(client, db, payment, state, amount, expected):
    session, history, user, order, calls = payment
    if state == "succeeded":
        session["payment_intent"]["latest_charge"]["amount_refunded"] = amount
    history["refunds"]["data"] = [
        {"id": "re_1", "charge": "ch_demo", "currency": "usd", "amount": amount, "status": state},
    ]
    response = client.get("/api/orders/order/payment-status")
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    data = response.json()
    assert data["status"] == expected and data["total_cents"] == 800
    assert data["refunded_cents"] == (amount if state == "succeeded" else 0)
    assert data["pending_cents"] == (amount if expected == "refund_pending" else 0)
    assert calls == ["session", "refunds"]
    db.refresh(user)
    db.refresh(order)
    assert user.credits == 75 and user.pro_level == "pro-plus" and order.status == "paid"
    assert db.query(models.CreditLog).count() == 0


@pytest.mark.parametrize("state,expected", [
    ("needs_response", "open"), ("appeal_under_review", "open"), ("won", None),
    ("warning_closed", None), ("lost", "lost"),
])
def test_disputes_are_separate_from_refunds(client, payment, state, expected):
    session, history, _, _, calls = payment
    session["payment_intent"]["latest_charge"]["disputed"] = True
    history["disputes"]["data"] = [{"id": "dp_demo", "charge": "ch_demo", "status": state}]
    result = client.get("/api/orders/order/payment-status").json()
    assert result["dispute"] == expected and result["refunded_cents"] == 0
    assert calls == ["session", "refunds", "disputes"]


@pytest.mark.parametrize("historical", [False, True])
def test_credit_log_purchase_combines_only_successful_refunds(client, db, payment, historical):
    session, history, user, order, _ = payment
    session["metadata"].update(kind="credits", credits="50", amount_cents="500")
    session["amount_total"] = 500
    session["payment_intent"]["latest_charge"].update(amount_captured=500, amount_refunded=250)
    db.add(models.CreditLog(id="order", user_id=user.id, amount=50, action="purchase", source="Stripe: cs_demo"))
    if historical:
        db.delete(order)
    else:
        order.order_type = "credits"
        order.price = order.total_price = 5
    db.commit()
    history["refunds"]["data"] = [
        {"id": f"re_{n}", "charge": "ch_demo", "currency": "usd", "amount": amount, "status": state}
        for n, (amount, state) in enumerate([(150, "succeeded"), (100, "succeeded"), (250, "pending")])
    ]
    response = client.get("/api/orders/credit%3Aorder/payment-status")
    data = response.json()
    assert data["order_id"] == "credit:order" and data["status"] == "refund_pending"
    assert data["total_cents"] == 500 and data["refunded_cents"] == data["pending_cents"] == 250
    db.refresh(user)
    assert user.credits == 75


@pytest.mark.parametrize("field", ["owner", "charge", "currency", "capture", "truncated", "other_refund", "total"])
def test_no_inferred_payment_status_from_mismatched_data(client, payment, field):
    session, history, _, _, _ = payment
    charge = session["payment_intent"]["latest_charge"]
    if field == "owner":
        session["metadata"]["user_id"] = "another-buyer"
    elif field == "charge":
        charge["id"] = "ch_other"
    elif field == "currency":
        session["currency"] = "eur"
    elif field == "capture":
        charge["amount_captured"] = 1000
    elif field == "truncated":
        history["refunds"]["has_more"] = True
    elif field == "other_refund":
        history["refunds"]["data"] = [{"id": "re_x", "charge": "ch_elsewhere"}]
    else:
        charge["amount_refunded"] = 50
    assert client.get("/api/orders/order/payment-status").status_code == 409


def test_no_provider_lookup_for_unowned_physical_or_unpaid_orders(client, db, payment):
    _, _, _, order, calls = payment
    for owner, kind, status, result in [
        ("other", "subscription", "paid", 404),
        ("buyer", "print", "paid", 404),
        ("buyer", "subscription", "pending_payment", 409),
    ]:
        order.user_id, order.order_type, order.status = owner, kind, status
        db.commit()
        assert client.get("/api/orders/order/payment-status").status_code == result
    assert calls == []


def test_provider_failure_returns_no_unverified_details(client, payment, monkeypatch):
    def offline(*args, **kwargs):
        raise ConnectionError("offline")

    monkeypatch.setattr(payment_utils, "get_stripe_charge_items_api", offline)
    response = client.get("/api/orders/order/payment-status")
    assert response.status_code == 503 and "offline" not in response.text
