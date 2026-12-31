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
from stripe_fixtures import paid_intent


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
        "payment_intent": paid_intent("pi_recovery", "ch_recovery", int(metadata["amount_cents"])),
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


@pytest.mark.parametrize("kind,grant", [("credits", 50), ("initial", 100), ("extension", 0), ("upgrade", 200)])
def test_missing_webhook_and_no_return_recover_once_while_sales_paused(
    client, db, buyer, monkeypatch, kind, grant,
):
    monkeypatch.setattr(payment_utils.settings, "STRIPE_DIGITAL_TAX_BEHAVIOR", "disabled")
    if kind in ("extension", "upgrade"):
        buyer.pro_level = "pro-plus"
        buyer.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=31)
        db.commit()
    checkout = create(client, monkeypatch, kind)
    purchase = db.query(models.DigitalCheckout).one()
    assert purchase.state == "pending" and purchase.creation_params is None
    assert purchase.product["purchase_id"] == purchase.id
    assert checkout.call_args.kwargs["idempotency_key"] == f"digital:{purchase.id}"
    assert checkout.call_args.kwargs["billing_address_collection"] == "auto"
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


@pytest.mark.parametrize("legacy", [False, True])
def test_lost_create_response_replays_identical_request_and_key_before_recovery(client, db, buyer, monkeypatch, legacy):
    monkeypatch.setattr(payment_utils.settings, "STRIPE_DIGITAL_TAX_BEHAVIOR", "disabled")
    checkout = create(client, monkeypatch, "credits", lose_response=True)
    params = checkout.call_args.kwargs
    purchase = db.query(models.DigitalCheckout).one()
    assert purchase.state == "creating" and purchase.creation_params == params
    if legacy:
        # Older attempts omitted the option and used the transport's required default.
        params = {k: v for k, v in params.items() if k != "billing_address_collection"}
        purchase.creation_params = params
        db.commit()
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


@pytest.mark.parametrize("level,grant", [("pro-plus", 100), ("pro-max", 300)])
def test_background_worker_grants_pro_credits_without_login(db, buyer, level, grant):
    due = datetime.now(timezone.utc) - timedelta(days=1)
    buyer.pro_level = level
    buyer.pro_expires_at = due + timedelta(days=31)
    buyer.pro_credit_next_grant_at = due
    buyer.pro_credit_grants_remaining = 1
    db.commit()

    assert subscription_billing.process_due_pro_credit_grants() == 1
    assert subscription_billing.process_due_pro_credit_grants() == 0
    db.expire_all()
    assert buyer.last_login_date is None
    assert buyer.credits == grant
    log = db.query(models.CreditLog).one()
    assert (log.action, log.amount) == ("subscription_grant", grant)
    assert buyer.pro_credit_grants_remaining == 0 and buyer.pro_credit_next_grant_at is None


def test_due_cycle_already_recorded_advances_schedule_on_worker_retry(db, buyer, monkeypatch):
    first = datetime.now(timezone.utc) - timedelta(days=1)
    buyer.pro_level = "pro-plus"
    buyer.pro_expires_at = first + timedelta(days=62)
    buyer.pro_credit_next_grant_at = first
    buyer.pro_credit_grants_remaining = 2
    buyer.credits = 100
    db.add(models.CreditLog(user_id=buyer.id, amount=100, action="subscription_grant",
                            idempotency_key=f"pro_cycle:{buyer.id}:{first.isoformat()}"))
    db.commit()
    assert subscription_billing.process_due_pro_credit_grants() == 1
    assert subscription_billing.process_due_pro_credit_grants() == 0
    db.expire_all()
    assert buyer.credits == 100 and db.query(models.CreditLog).count() == 1
    assert buyer.pro_credit_grants_remaining == 1
    assert subscription_billing.utc(buyer.pro_credit_next_grant_at) == first + timedelta(days=31)


def send_checkout(client, monkeypatch, payload, event="checkout.session.completed"):
    import json
    from test_webhooks import sign_stripe_body
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", "fixture-only")
    raw = json.dumps({"type": event, "data": {"object": payload}}).encode()
    return client.post("/api/webhooks/stripe", content=raw, headers={
        "content-type": "application/json", "stripe-signature": sign_stripe_body(raw, "fixture-only"),
    })


@pytest.mark.parametrize("kind", ["credits", "initial"])
@pytest.mark.parametrize("outcome", ["paid", "refunded", "disputed", "missing", "mismatch", "amount", "incomplete", "unavailable"])
def test_webhook_uses_authoritative_charge(client, db, buyer, monkeypatch, kind, outcome):
    checkout = create(client, monkeypatch, kind)
    session = paid_session(checkout.call_args.kwargs["metadata"])
    event = {**session, "payment_intent": "pi_recovery"}
    charge = session["payment_intent"]["latest_charge"]
    if outcome in ("refunded", "disputed"):
        charge[outcome] = True
    elif outcome == "missing":
        session["payment_intent"]["latest_charge"] = "ch_recovery"
    elif outcome == "mismatch":
        session["id"] = "cs_other"
    elif outcome == "amount":
        charge["amount_captured"] = 1
    elif outcome == "incomplete":
        del charge["disputed"]
    retrieve = Mock(return_value=session)
    if outcome == "unavailable":
        retrieve.side_effect = TimeoutError()
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", retrieve)
    monkeypatch.setattr("routers.credit.get_stripe_checkout_session_api", retrieve)
    monkeypatch.setattr("routers.order.get_stripe_checkout_session_api", retrieve)
    responses = [send_checkout(client, monkeypatch, event, name)
                 for name in ("checkout.session.completed", "checkout.session.async_payment_succeeded")]
    retrieve.assert_called_with("cs_recovery", expand=["payment_intent.latest_charge"])
    db.expire_all()
    purchase = db.query(models.DigitalCheckout).one()
    if outcome == "paid":
        assert all(res.status_code == 200 for res in responses)
        assert db.query(models.Order).one().stripe_charge_id == "ch_recovery"
        assert db.query(models.CreditLog).count() == 1
        assert purchase.state == "fulfilled"
        return
    assert not db.query(models.Order).count() and not db.query(models.CreditLog).count()
    if outcome in ("refunded", "disputed"):
        assert all(res.status_code == 200 and res.json()["status"] == "manual_review" for res in responses)
        assert purchase.state == "manual_review" and purchase.last_error == "refund_or_dispute"
        assert send_capture(client, kind).status_code == 409
    else:
        assert all(res.status_code >= 400 for res in responses)
        assert purchase.state == "pending"


def send_capture(client, kind):
    route = "/api/credits/capture" if kind == "credits" else "/api/orders/subscription/activate"
    return client.post(route, json={"session_id": "cs_recovery"})


def test_webhook_acknowledges_only_committed_reviews(client, db, buyer, monkeypatch):
    buyer.pro_level = "pro-plus"
    buyer.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=27)
    db.commit()
    checkout = create(client, monkeypatch, "upgrade")
    buyer.pro_expires_at += timedelta(days=31)
    db.commit()
    session = paid_session(checkout.call_args.kwargs["metadata"])
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", Mock(return_value=session))
    for _ in range(2):
        assert send_checkout(client, monkeypatch, session).json() == {"status": "manual_review"}
    assert db.query(models.DigitalCheckout).one().last_error == "upgrade_quote_changed"
    session["metadata"]["purchase_id"] = "other"
    assert send_checkout(client, monkeypatch, session).status_code == 409
    assert not db.query(models.Order).count()


@pytest.fixture
def review_case(client, db, buyer, monkeypatch):
    checkout = create(client, monkeypatch, "credits")
    row = db.query(models.DigitalCheckout).one()
    row.state, row.last_error = "manual_review", "fulfillment_conflict"
    db.commit()
    session = paid_session(checkout.call_args.kwargs["metadata"])
    lookup = Mock(return_value=session)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", lookup)
    monkeypatch.setattr(payment_utils, "get_stripe_charge_items_api", Mock(return_value={"data": [], "has_more": False}))
    return row, session, f"/api/monitor/digital-checkouts/{row.id}/resolve"


@pytest.mark.parametrize("outcome", ["retry", "refunded", "unpaid", "lost", "won"])
def test_admin_review_is_verified_atomic_and_audited(client, db, buyer, review_case, outcome, monkeypatch):
    row, session, url = review_case
    charge = session["payment_intent"]["latest_charge"]
    retry = outcome in ("retry", "won")
    if outcome == "unpaid":
        session.update(status="expired", payment_status="unpaid", payment_intent=None)
    elif outcome == "refunded":
        charge.update(refunded=True, amount_refunded=500)
        payment_utils.get_stripe_charge_items_api.return_value["data"] = [{
            "charge": charge["id"], "id": "re_1", "amount": 500, "currency": "usd", "status": "succeeded",
        }]
    elif outcome in ("lost", "won"):
        charge.update(disputed=True)
        payment_utils.get_stripe_charge_items_api.side_effect = lambda cid, resource: {
            "has_more": False, "data": [] if resource == "refunds" else [
                {"id": "dp_1", "charge": cid, "status": outcome}
            ],
        }
    body = {"action": "retry" if retry else "close", "note": "Checked case 42"}
    response = client.post(url, json=body)
    assert response.status_code == 200, response.text
    db.refresh(row)
    expected = {"unpaid": "expired", "lost": "dispute_lost", "refunded": "refunded"}.get(outcome, "fulfilled")
    assert response.json()["state"] == row.state == expected
    assert row.creation_params is None
    entry, = row.review_history
    assert entry["note"] == body["note"] and entry["admin_id"] == buyer.id
    assert entry["action"] == body["action"] and entry["reason"] == "fulfillment_conflict"
    assert not any(r["code"] == "unsettled_orders" for r in get_user_deletion_blockers(db, buyer))
    assert client.post(url, json=body).status_code == 409
    if outcome in ("lost", "refunded"):
        assert send_checkout(client, monkeypatch, session).json() == {"status": expected}
    assert db.query(models.CreditLog).count() == db.query(models.Order).count() == int(retry)


@pytest.mark.parametrize("issue", ["unpaid_open", "attempt_close_paid", "wrong_user", "partial", "changing", "unavailable"])
def test_review_never_silently_discards_or_grants(client, db, review_case, issue):
    row, session, url = review_case
    action = "retry"
    if issue == "unpaid_open":
        session.update(status="open", payment_status="unpaid")
        action = "close"
    elif issue == "wrong_user":
        session["metadata"]["user_id"] = "someone-else"
    elif issue == "partial":
        session["payment_intent"]["latest_charge"]["amount_refunded"] = 100
        payment_utils.get_stripe_charge_items_api.return_value["data"] = [{
            "charge": "ch_recovery", "id": "re_1", "amount": 100, "currency": "usd", "status": "succeeded",
        }]
        action = "close"
    elif issue == "attempt_close_paid":
        action = "close"
    elif issue == "changing":
        def concurrent_review(*args, **kwargs):
            row.last_error = "changed_during_provider_lookup"
            db.commit()
            return session
        payment_utils.get_stripe_checkout_session_api.side_effect = concurrent_review
    else:
        payment_utils.get_stripe_checkout_session_api.side_effect = TimeoutError()
    response = client.post(url, json={"action": action, "note": "Reviewed claim"})
    assert response.status_code == (503 if issue == "unavailable" else 409), response.text
    db.refresh(row)
    assert row.state == "manual_review" and not row.review_history
    assert not db.query(models.Order).count() and not db.query(models.CreditLog).count()


def test_review_requires_admin_and_documentation(client, db, review_case, monkeypatch):
    row, _, url = review_case
    for body in ({"action": "retry", "note": "   "}, {"action": "force", "note": "checked"},
                 {"action": "retry", "note": "checked", "amount": 1}):
        assert client.post(url, json=body).status_code == 422
    assert client.post(url, json={"action": "no_session", "note": "checked"}).status_code == 409
    monkeypatch.delitem(app.dependency_overrides, auth.get_current_admin)
    assert client.post(url, json={"action": "retry", "note": "checked"}).status_code in (401, 403)
    payment_utils.get_stripe_checkout_session_api.assert_not_called()
    assert row.state == "manual_review"


def test_review_without_session_keeps_late_payment_visible(client, db, buyer, monkeypatch):
    checkout = create(client, monkeypatch, "credits", lose_response=True)
    row = sweep(db, minutes=420)
    monkeypatch.setitem(app.dependency_overrides, auth.get_current_admin, lambda: db.get(models.User, "digital-buyer"))
    url = f"/api/monitor/digital-checkouts/{row.id}/resolve"
    assert client.post(url, json={"action": "retry", "note": "Reviewed case"}).status_code == 409
    result = client.post(url, json={"action": "no_session", "note": "Case 23 no matching session at provider"})
    assert result.json()["state"] == "failed"
    session = paid_session(checkout.call_args.kwargs["metadata"])
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", Mock(return_value=session))
    assert send_checkout(client, monkeypatch, session).json() == {"status": "manual_review"}
    db.refresh(row)
    assert row.last_error == "late_payment" and row.stripe_checkout_session_id == session["id"]
    assert not db.query(models.Order).count()


def test_incomplete_charge_is_retryable_on_both_return_and_sweep(client, db, buyer, monkeypatch):
    checkout = create(client, monkeypatch, "credits")
    session = paid_session(checkout.call_args.kwargs["metadata"])
    charge = session["payment_intent"]["latest_charge"]
    del charge["amount_refunded"]
    fetch = Mock(return_value=session)
    monkeypatch.setattr("routers.credit.get_stripe_checkout_session_api", fetch)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", fetch)
    assert send_capture(client, "credits").status_code == 503
    assert sweep(db).state == "pending"
    assert not db.query(models.CreditLog).count()
    charge["amount_refunded"] = 0
    assert sweep(db, minutes=10).state == "fulfilled"
    assert db.query(models.CreditLog).one().amount == 50
