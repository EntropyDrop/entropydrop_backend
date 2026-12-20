"""Digital checkout recovery uses new DB sessions, like a restarted worker."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from fastapi import HTTPException
import pytest
from sqlalchemy.orm import sessionmaker

import auth
import backend_utils
import credit_payments
import database
import digital_checkout
from account_deletion import get_user_deletion_blockers
from main import app
import models
import payment_utils
import subscription_billing


@pytest.fixture
def buyer(client, db, monkeypatch):
    user = models.User(id="digital-buyer", email="buyer@example.test", credits=0)
    db.add(user)
    db.commit()
    monkeypatch.setitem(app.dependency_overrides, auth.get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, auth.get_current_admin, lambda: user)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db.bind, autoflush=False))
    monkeypatch.setattr(subscription_billing.generation_priority, "sync_after_payment", lambda *args: None)
    return user


def paid_session(metadata):
    return {
        "id": "cs_recovery", "mode": "payment", "payment_status": "paid", "status": "complete",
        "currency": "usd", "amount_total": int(metadata["amount_cents"]), "metadata": dict(metadata),
        "payment_intent": {"id": "pi_recovery", "latest_charge": {"id": "ch_recovery"}},
    }


def create(client, monkeypatch, kind, *, lose_response=False):
    checkout = Mock(return_value={"id": "cs_recovery", "url": "https://checkout.example.test"})
    if lose_response:
        checkout.side_effect = TimeoutError()
    monkeypatch.setattr("routers.credit.create_stripe_checkout_session_api", checkout)
    monkeypatch.setattr(payment_utils, "create_stripe_checkout_session_api", checkout)
    if kind == "credits":
        response = client.post("/api/credits/purchase", json={"amount": 5})
    else:
        fields = {"tier": "pro_max", "action": "upgrade"} if kind == "upgrade" else {"tier": "pro_plus"}
        response = client.post("/api/orders/subscription/create", json=fields)
    assert response.status_code == (500 if lose_response else 200), response.text
    return checkout


def sweep(db, minutes=2):
    db.close()
    digital_checkout.reconcile_digital_checkouts(now=datetime.now(timezone.utc) + timedelta(minutes=minutes))
    return db.query(models.DigitalCheckout).one()


@pytest.mark.parametrize("kind,grant", [("credits", 50), ("initial", 90), ("extension", 0), ("upgrade", 190)])
def test_missing_webhook_and_no_return_recover_once_while_sales_paused(
    client, db, buyer, monkeypatch, kind, grant,
):
    if kind in ("extension", "upgrade"):
        buyer.pro_level = "pro-plus"
        buyer.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=31)
        db.commit()
    checkout = create(client, monkeypatch, kind)
    purchase = db.query(models.DigitalCheckout).one()
    assert purchase.state == "pending" and purchase.creation_params is None
    assert purchase.product["purchase_id"] == purchase.id
    assert checkout.call_args.kwargs["idempotency_key"] == f"digital:{purchase.id}"
    assert db.query(models.Order).count() == 0
    assert any(row["code"] == "unsettled_orders" for row in get_user_deletion_blockers(db, buyer))
    payload = paid_session(purchase.product)
    fetch = Mock(return_value=payload)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", fetch)
    monkeypatch.setattr(backend_utils, "is_payment_enabled", lambda: False)
    assert sweep(db).state == "fulfilled"
    assert sweep(db, minutes=10).state == "fulfilled"
    fetch.assert_called_once_with("cs_recovery", expand=["payment_intent.latest_charge"])
    user = db.get(models.User, "digital-buyer")
    monkeypatch.setitem(app.dependency_overrides, auth.get_current_admin, lambda: user)
    assert user.credits == grant
    assert not any(row["code"] == "unsettled_orders" for row in get_user_deletion_blockers(db, user))
    if kind == "credits":
        assert credit_payments.fulfill_stripe_credit_session(db, payload)["duplicate"]
    else:
        assert subscription_billing.fulfill_stripe_pro_session(db, payload, is_webhook=True)["duplicate"]
        if kind == "extension":
            assert user.pro_credit_grants_remaining == 1
        path = "/api/monitor/subscription-credit-audits"
        row, = client.get(path).json()["items"]
        assert row["grant_snapshot"]["kind"] == kind
        assert row["expected_credits"] == row["granted_credits"] == grant
        assert row["grant_status"] == "success" and not row["can_compensate"]
        assert client.post(f"{path}/{row['order_id']}/compensate").status_code == 400
    assert user.credits == grant
    assert db.query(models.Order).one().stripe_checkout_session_id == "cs_recovery"
    assert [log.amount for log in db.query(models.CreditLog)] == ([grant] if grant else [])


def test_lost_create_response_replays_identical_request_and_key_before_recovery(client, db, buyer, monkeypatch):
    checkout = create(client, monkeypatch, "credits", lose_response=True)
    params = checkout.call_args.kwargs
    purchase = db.query(models.DigitalCheckout).one()
    assert purchase.state == "creating" and purchase.creation_params == params
    checkout.side_effect = None
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", Mock(return_value=paid_session(params["metadata"])))
    purchase = sweep(db)
    assert checkout.call_count == 2 and checkout.call_args.kwargs == params
    assert purchase.state == "fulfilled" and purchase.creation_params is None
    assert db.get(models.User, "digital-buyer").credits == 50


def test_ambiguous_old_creation_never_posts_another_checkout(client, db, buyer, monkeypatch):
    checkout = create(client, monkeypatch, "credits", lose_response=True)
    purchase = sweep(db, minutes=24 * 60)
    checkout.assert_called_once()
    assert purchase.state == "manual_review" and purchase.creation_params is None
    assert db.query(models.CreditLog).count() == 0


def test_webhook_before_create_response_cannot_be_reset_to_pending(client, db, buyer, monkeypatch):
    def early_webhook(**kwargs):
        with database.SessionLocal() as worker:
            assert worker.query(models.DigitalCheckout).one().state == "creating"
            credit_payments.fulfill_stripe_credit_session(worker, paid_session(kwargs["metadata"]))
        return {"id": "cs_recovery", "url": "https://checkout.example.test"}

    monkeypatch.setattr("routers.credit.create_stripe_checkout_session_api", early_webhook)
    assert client.post("/api/credits/purchase", json={"amount": 5}).status_code == 200
    assert db.query(models.DigitalCheckout).one().state == "fulfilled"
    assert db.query(models.CreditLog).one().amount == buyer.credits == 50


def test_transient_error_and_delayed_method_remain_pending_until_closed_unpaid(client, db, buyer, monkeypatch):
    checkout = create(client, monkeypatch, "credits")
    session = paid_session(checkout.call_args.kwargs["metadata"])
    session.update(payment_status="unpaid", payment_intent={"status": "processing"})
    fetch = Mock(side_effect=[TimeoutError(), session, {**session, "status": "expired"}])
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", fetch)
    for minutes in [2, 4]:
        assert sweep(db, minutes).state == "pending"
    assert sweep(db, 8).state == "expired"
    assert db.query(models.Order).count() == db.query(models.CreditLog).count() == 0


@pytest.mark.parametrize("conflict", ["upgrade", "amount", "credits", "owner", "purchase_id", "refund", "dispute"])
def test_conflicting_paid_checkout_requires_review_without_grant(client, db, buyer, monkeypatch, conflict):
    if conflict == "upgrade":
        buyer.pro_level = "pro-plus"
        buyer.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=27)
        db.commit()
        checkout = create(client, monkeypatch, "upgrade")
        buyer.pro_expires_at += timedelta(days=31)
        db.commit()
    else:
        checkout = create(client, monkeypatch, "credits")
    session = paid_session(checkout.call_args.kwargs["metadata"])
    if conflict == "amount":
        session["amount_total"] += 100
    elif conflict == "credits":
        session["metadata"]["credits"] = "60"
    elif conflict == "owner":
        session["metadata"]["user_id"] = "different"
    elif conflict == "purchase_id":
        session["metadata"]["purchase_id"] = "other"
    elif conflict == "refund":
        session["payment_intent"]["latest_charge"]["amount_refunded"] = 100
    elif conflict == "dispute":
        session["payment_intent"]["latest_charge"]["disputed"] = True
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", Mock(return_value=session))
    purchase = sweep(db)
    assert purchase.state == "manual_review"
    if conflict == "upgrade":
        assert purchase.last_error == "upgrade_quote_changed"
        assert db.get(models.User, "digital-buyer").pro_level == "pro-plus"
        with pytest.raises(HTTPException):
            subscription_billing.fulfill_stripe_pro_session(db, session)
    assert db.get(models.User, "digital-buyer").credits == 0
    assert db.query(models.CreditLog).count() == db.query(models.Order).count() == 0


def test_checkout_review_list_omits_creation_request_and_allows_late_resolution(client, db, buyer, monkeypatch):
    checkout = create(client, monkeypatch, "credits", lose_response=True)
    path = "/api/monitor/digital-checkouts"
    assert client.get(path).json()["items"] == []
    response = client.get(path + "?state=creating")
    assert response.json()["total_count"] == 1
    assert "creation_params" not in response.text and buyer.email not in response.text
    purchase = sweep(db, minutes=420)
    row, = client.get(path).json()["items"]
    assert row["purchase_id"] == purchase.id and row["reason"] == "create_outcome_unknown"
    assert row["amount_cents"] == 500
    payload = paid_session(checkout.call_args.kwargs["metadata"])
    credit_payments.fulfill_stripe_credit_session(db, payload)
    assert client.get(path).json()["items"] == []
    assert purchase.state == "fulfilled" and purchase.last_error is None
    assert db.get(models.User, "digital-buyer").credits == 50


def test_checkout_review_list_requires_admin(client):
    assert client.get("/api/monitor/digital-checkouts").status_code in (401, 403)


def test_late_plus_purchase_does_not_extend_a_new_max_pass(client, db, buyer, monkeypatch):
    checkout = create(client, monkeypatch, "initial")
    buyer.pro_level = "pro-max"
    buyer.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=31)
    db.commit()
    expiry = buyer.pro_expires_at
    session = paid_session(checkout.call_args.kwargs["metadata"])
    with pytest.raises(HTTPException) as error:
        subscription_billing.fulfill_stripe_pro_session(db, session)
    assert error.value.status_code == 409
    assert db.query(models.DigitalCheckout).one().last_error == "pass_tier_changed"
    assert buyer.pro_level == "pro-max" and buyer.pro_expires_at == expiry
    assert buyer.credits == 0 and not db.query(models.Order).count()


def test_due_cycle_already_recorded_advances_schedule_on_worker_retry(db, buyer, monkeypatch):
    first = datetime.now(timezone.utc) - timedelta(days=1)
    buyer.pro_level = "pro-plus"
    buyer.pro_expires_at = first + timedelta(days=62)
    buyer.pro_credit_next_grant_at = first
    buyer.pro_credit_grants_remaining = 2
    buyer.credits = 90
    db.add(models.CreditLog(user_id=buyer.id, amount=90, action="subscription_grant",
                            idempotency_key=f"pro_cycle:{buyer.id}:{first.isoformat()}"))
    db.commit()
    assert subscription_billing.process_due_pro_credit_grants() == 1
    assert subscription_billing.process_due_pro_credit_grants() == 0
    db.expire_all()
    assert buyer.credits == 90 and db.query(models.CreditLog).count() == 1
    assert buyer.pro_credit_grants_remaining == 1
    assert subscription_billing.utc(buyer.pro_credit_next_grant_at) == first + timedelta(days=31)
