"""Contract tests complement, but do not replace, real hosted sandbox checkouts."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from fastapi import HTTPException
import pytest

from config import settings
import models
import payment_alerts
import payment_utils
from digital_amounts import requested_invoice_id
from digital_payment_status import fulfillment_charge
from digital_review import ReviewDecision
from payment_review import record_dispute, record_refund
from stripe_ids import valid_stripe_id
from test_digital_checkout import buyer, create, paid_session, send_capture, sweep
from test_stripe_digital_sales import CREDITS, PRO, mock_create, send_event

METHODS = (
    "amazon_pay", "apple_pay", "bancontact", "blik", "card", "cashapp", "eps",
    "google_pay", "klarna", "kr_card", "link", "mb_way", "pay_by_bank", "pix",
    "satispay", "wechat_pay",
)


def reference(label):
    return (label + "-A_").ljust(255, "z")


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("pack", [False, True])
def test_opaque_ids_across_checkout_event_delivery_and_receipt(db, client, buyer, monkeypatch, method, pack):
    """A new object prefix or method must not change the fulfillment decision."""
    sid, pi, cid = map(reference, ("checkout", "intent", "debit"))
    checkout = mock_create(monkeypatch)
    checkout.return_value["id"] = sid
    response = client.post(CREDITS if pack else PRO, json={"amount": 5} if pack else {"tier": "pro_plus"})
    assert response.status_code == 200 and response.json()["session_id"] == sid
    session = paid_session(checkout.call_args.kwargs["metadata"])
    session.update(id=sid, object="checkout.session", customer=reference("buyer"))
    intent = session["payment_intent"]
    intent["id"] = pi
    details = ({"type": "card", "card": {"wallet": {"type": method}}}
               if method in {"apple_pay", "google_pay"} else {"type": method})
    intent["latest_charge"].update(id=cid, payment_intent=pi, payment_method_details=details)
    lookup = Mock(return_value=session)
    for module in ("payment_utils", "routers.credit", "routers.order"):
        monkeypatch.setattr(module + ".get_stripe_checkout_session_api", lookup)
    history = Mock(return_value={"has_more": False, "data": []})
    monkeypatch.setattr(payment_utils, "get_stripe_charge_items_api", history)
    event = dict(session, payment_intent=pi)
    # Delayed notifications can precede the customer's return. Exercise both aliases.
    for prefix in ("/api", "/skin/api"):
        result = send_event(client, monkeypatch, "checkout.session.async_payment_succeeded", event,
                            identifier=reference("event"), account=reference("account"), prefix=prefix)
        assert result.status_code == 200 and result.json()["status"] == "success"
    route = "/api/credits/capture" if pack else "/api/orders/subscription/activate"
    assert client.post(route, json={"session_id": sid}).json()["duplicate"] is True
    db.expire_all()
    row = db.query(models.DigitalCheckout).one()
    assert row.state == "fulfilled" and row.paid_observed_at and not row.alert_sent_at
    assert db.query(models.StripeWebhookEvent).one().object_id == sid
    log, order = db.query(models.CreditLog).one(), db.query(models.Order).one()
    assert log.amount == buyer.credits == (50 if pack else 100)
    assert sid in log.idempotency_key and sid in log.source
    assert buyer.stripe_customer_id == reference("buyer")
    assert (order.stripe_checkout_session_id, order.stripe_payment_intent_id, order.stripe_charge_id) == (sid, pi, cid)
    order_id = ("credit:" if pack else "") + order.id
    assert client.get(f"/api/orders/{order_id}/payment-status").json()["status"] == "paid"
    history.assert_called_once_with(cid, "refunds")
    assert payment_alerts.alert_paid_checkouts(now=datetime.now(timezone.utc) + timedelta(days=1)) == 0


@pytest.mark.parametrize("invalid", [None, False, 25, [], {}, "", "a/b", "..", "abc?x=1", "bad%0a", " abc",
                                    "abc ", "abc\n", "abc\r\n", "bad#fragment", "a" * 256])
def test_unsafe_references_are_rejected_before_transport(monkeypatch, invalid):
    assert not valid_stripe_id(invalid)
    transport = Mock(side_effect=AssertionError("invalid reference left the server"))
    monkeypatch.setattr(payment_utils.requests, "get", transport)
    monkeypatch.setattr(payment_utils.requests, "post", transport)
    for request in (payment_utils.get_stripe_checkout_session_api, payment_utils.expire_stripe_checkout_session_api,
                    payment_utils.get_stripe_payment_intent_api, payment_utils.get_stripe_refund_api,
                    lambda value: payment_utils.get_stripe_charge_items_api(value, "refunds")):
        with pytest.raises(HTTPException) as error:
            request(invalid)
        assert error.value.status_code == 400
    transport.assert_not_called()


def test_long_invoice_refund_dispute_and_manual_review_references():
    sid = reference("session")
    assert ReviewDecision(action="retry", session_id=sid, note="Verify receipt").session_id == sid
    with pytest.raises(ValueError):
        ReviewDecision(action="retry", session_id=" " + sid, note="Verify receipt")
    session = {"metadata": {"purchase_id": "purchase", "invoice_requested": "true"},
               "invoice": {"object": "invoice", "id": reference("invoice")}}
    assert requested_invoice_id(session) == reference("invoice")
    session["invoice"]["object"] = "charge"
    assert requested_invoice_id(session) is None
    order = models.Order()
    assert record_refund(order, reference("refund"), "pending", 500)
    assert record_dispute(order, reference("dispute"), "open")
    assert not record_refund(order, reference("refund") + "x", "pending", 500)
    assert not record_dispute(order, "bad/id", "open")


@pytest.mark.parametrize("change", [{"id": "other"}, {"object": "payment_intent"}, {"livemode": True},
                                    {"livemode": 0}, {"id": None}])
def test_provider_response_must_match_requested_object_and_mode(monkeypatch, change):
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_fixture")
    data = dict({"id": "session", "object": "checkout.session", "livemode": False}, **change)
    response = Mock()
    response.json.return_value = data
    monkeypatch.setattr(payment_utils.requests, "get", Mock(return_value=response))
    with pytest.raises(HTTPException):
        payment_utils.get_stripe_checkout_session_api("session")


@pytest.mark.parametrize("kind", ["credits", "initial"])
def test_return_cannot_activate_another_session_even_for_same_user(db, buyer, client, monkeypatch, kind):
    checkout = create(client, monkeypatch, kind)
    data = dict(paid_session(checkout.call_args.kwargs["metadata"]), id="other")
    for module in ("routers.credit", "routers.order"):
        monkeypatch.setattr(module + ".get_stripe_checkout_session_api", Mock(return_value=data))
    assert send_capture(client, kind).status_code == 409
    assert db.query(models.DigitalCheckout).one().paid_observed_at is None
    assert db.query(models.Order).count() == db.query(models.CreditLog).count() == 0


@pytest.mark.parametrize("obj,key", [
    ("intent", "object"), ("intent", "status"), ("intent", "currency"), ("intent", "amount"),
    ("intent", "amount_received"), ("intent", "id"), ("charge", "object"), ("charge", "amount"),
    ("charge", "paid"), ("charge", "captured"), ("charge", "amount_captured"), ("charge", "status"),
    ("charge", "payment_intent"), ("charge", "disputed"), ("charge", "amount_refunded"),
])
def test_missing_stripe_fields_never_imply_payment(obj, key):
    session = paid_session({"amount_cents": "800"})
    intent = session["payment_intent"]
    (intent if obj == "intent" else intent["latest_charge"]).pop(key)
    with pytest.raises(HTTPException):
        fulfillment_charge(session)


@pytest.mark.parametrize("via", ["webhook", "worker", "return"])
def test_paid_failure_survives_rollback_alerts_admin_once_and_clears_on_recovery(
    client, db, buyer, monkeypatch, via,
):
    admin = models.User(id="pay-admin", email="admin@example.test", credits=0)
    db.add(admin)
    db.commit()
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "ADMIN@example.test, admin@example.test")
    checkout = create(client, monkeypatch, "credits")
    session = paid_session(checkout.call_args.kwargs["metadata"])
    event = dict(session, payment_intent="pi_recovery")
    charge = session["payment_intent"].pop("latest_charge")
    lookup = Mock(return_value=session)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", lookup)
    monkeypatch.setattr("routers.credit.get_stripe_checkout_session_api", lookup)
    if via == "webhook":
        # Stripe signed paid, then the GET failed entirely.
        lookup.side_effect = TimeoutError()
        assert send_event(client, monkeypatch, "checkout.session.completed", event).status_code == 503
        lookup.side_effect = None
    elif via == "worker":
        assert sweep(db).state == "pending"
    else:
        assert send_capture(client, "credits").status_code == 503
    db.rollback()
    row = db.query(models.DigitalCheckout).one()
    observed = row.paid_observed_at.replace(tzinfo=timezone.utc)
    assert db.query(models.CreditLog).count() == db.query(models.Order).count() == 0
    assert payment_alerts.alert_paid_checkouts(now=observed + timedelta(seconds=299)) == 0
    assert payment_alerts.alert_paid_checkouts(now=observed + timedelta(seconds=300)) == 1
    assert payment_alerts.alert_paid_checkouts(now=observed + timedelta(hours=1)) == 0
    notif = db.query(models.ForumNotification).one()
    assert notif.type == "digital_payment_overdue" and notif.user_id == "pay-admin"
    assert not notif.message and not notif.action_url
    db.expire_all()
    assert row.alert_sent_at and row.paid_observed_at.replace(tzinfo=timezone.utc) == observed
    # Age the test clock to check the admin endpoint as well.
    row.paid_observed_at = datetime.now(timezone.utc) - timedelta(minutes=6)
    db.commit()
    route = "/api/monitor/digital-checkouts?state=overdue"
    data = client.get(route).json()
    assert data["overdue_count"] == 1 and data["items"][0]["purchase_id"] == row.id
    session["payment_intent"]["latest_charge"] = charge
    assert send_event(client, monkeypatch, "checkout.session.completed", event).status_code == 200
    assert client.get(route).json()["overdue_count"] == 0
    assert db.query(models.CreditLog).one().amount == 50


def test_unpaid_unrelated_and_reversed_checkouts_do_not_alert(client, db, buyer, monkeypatch):
    checkout = create(client, monkeypatch, "initial")
    session = paid_session(checkout.call_args.kwargs["metadata"])
    row = db.query(models.DigitalCheckout).one()
    for changes in ({"payment_status": "unpaid"}, {"id": "different"},
                    {"metadata": {**session["metadata"], "user_id": "other"}}):
        payment_alerts.observe_paid_checkout(db, dict(session, **changes))
        assert row.paid_observed_at is None
    row.paid_observed_at = datetime.now(timezone.utc) - timedelta(days=1)
    for state in ("refunded", "fulfilled", "dispute_lost"):
        row.state = state
        db.commit()
        assert payment_alerts.alert_paid_checkouts() == 0
    assert not db.query(models.ForumNotification).count()


@pytest.mark.parametrize("charge,code", [("charge_b", 409), ("different", 409), ("bad/id", 400)])
def test_conflicting_reversal_references_never_touch_a_second_order(client, db, buyer, monkeypatch, charge, code):
    for suffix in ("a", "b"):
        db.add(models.Order(
            id="order_" + suffix, user_id=buyer.id, order_type="credits", status="paid",
            price=5, total_price=5, shipping_fee=0,
            stripe_payment_intent_id="intent_" + suffix, stripe_charge_id="charge_" + suffix,
        ))
    db.commit()
    event = {"id": reference("refund"), "payment_intent": "intent_a", "charge": charge,
             "currency": "usd", "amount": 500, "status": "succeeded"}
    assert send_event(client, monkeypatch, "refund.updated", event).status_code == code
    db.expire_all()
    assert db.query(models.Order).filter_by(status="paid", stripe_refund_id=None).count() == 2


def test_late_unpaid_snapshot_never_hides_a_paid_observation(db, buyer, client, monkeypatch):
    from digital_checkout import close_unpaid_checkout
    checkout = create(client, monkeypatch, "initial")
    session = paid_session(checkout.call_args.kwargs["metadata"])
    payment_alerts.observe_paid_checkout(db, session)
    close_unpaid_checkout(db, dict(session, status="expired", payment_status="unpaid", payment_intent=None))
    row = db.query(models.DigitalCheckout).one()
    assert row.state == "manual_review" and row.last_error == "paid_status_conflict"
    assert payment_alerts.alert_paid_checkouts(now=datetime.now(timezone.utc) + timedelta(minutes=6)) == 1
    assert not db.query(models.Order).count()
