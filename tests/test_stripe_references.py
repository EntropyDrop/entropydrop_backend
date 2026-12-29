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


@pytest.fixture
def refundable_pass(db, buyer, client, monkeypatch):
    # A quarterly pass makes an accidental reversal of unissued credits visible.
    checkout = mock_create(monkeypatch)
    assert client.post(PRO, json={"tier": "pro_plus", "duration_days": 93}).status_code == 200
    session = paid_session(checkout.call_args.kwargs["metadata"])
    charge = session["payment_intent"]["latest_charge"]
    charge.update(id="py_test", payment_method_details={"type": "wechat_pay"})
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", lambda *a, **kw: session)
    assert sweep(db).state == "fulfilled"
    order = db.query(models.Order).one()
    user = db.get(models.User, order.user_id)
    assert user.pro_credit_grants_remaining == 2
    refund = dict(id="pyr_test", object="refund", payment_intent=charge["payment_intent"],
                  charge=charge["id"], status="pending", amount=charge["amount"], currency="usd")
    listing = Mock(return_value={"has_more": False, "data": [refund]})
    monkeypatch.setattr(payment_utils, "get_stripe_charge_items_api", listing)
    return user, order, charge, refund, listing


@pytest.mark.parametrize("charge_first", [True, False])
@pytest.mark.parametrize("amount", [100, 2100])
@pytest.mark.parametrize("final", ["succeeded", "failed"])
def test_aggregate_refund_includes_pending_money_without_reversing_a_pass(
    db, client, monkeypatch, refundable_pass, charge_first, amount, final,
):
    user, order, charge, refund, listing = refundable_pass
    assert charge["amount"] == 2100
    refund["amount"] = amount
    charge.update(amount_refunded=amount, refunded=amount == 2100)
    events = [("charge.refunded", charge), ("refund.created", refund)]
    for name, resource in (events if charge_first else reversed(events)):
        assert send_event(client, monkeypatch, name, resource, identifier=name.replace(".", "_")).status_code == 200
        db.expire_all()
        assert order.status == "refund_pending" and user.pro_credit_grants_remaining == 2
        assert not order.payment_review_state.get("pro_reversed")
    listing.assert_called_with(charge["id"], "refunds")
    refund["status"] = final
    result = send_event(client, monkeypatch, "refund.updated", refund, identifier="evt_final")
    assert result.status_code == 200
    # A separate old snapshot and a repeated event must not undo the final refund status.
    for prefix in ("/api", "/skin/api"):
        assert send_event(client, monkeypatch, "charge.refunded", charge, identifier="evt_late",
                          prefix=prefix).status_code == 200
    db.expire_all()
    settled = final == "succeeded"
    full = settled and amount == 2100
    assert order.status == ("refunded" if full else "partially_refunded" if settled else "paid")
    assert user.pro_credit_grants_remaining == (0 if full else 2)
    assert db.query(models.CreditLog).count() == 1


@pytest.mark.parametrize("issue", ["missing", "truncated", "wrong_charge", "wrong_intent", "duplicate",
                                   "bad_amount", "overpaid", "wrong_currency", "unavailable"])
def test_unverified_refund_snapshot_retries_without_reversing_grants(
    db, client, monkeypatch, refundable_pass, issue,
):
    from requests import Timeout

    user, order, charge, refund, listing = refundable_pass
    charge.update(amount_refunded=charge["amount"], refunded=True)
    refund["status"] = "succeeded"
    valid = {"data": [refund], "has_more": False}
    if issue == "unavailable":
        listing.side_effect = Timeout()
    else:
        listing.return_value = {
            "missing": dict(valid, data=[]), "truncated": dict(valid, has_more=True),
            "wrong_charge": dict(valid, data=[dict(refund, charge="other")]),
            "wrong_intent": dict(valid, data=[dict(refund, payment_intent="other")]),
            "duplicate": dict(valid, data=[refund, refund]),
            "bad_amount": dict(valid, data=[dict(refund, amount=True)]),
            "overpaid": dict(valid, data=[dict(refund, amount=charge["amount"] + 1)]),
            "wrong_currency": dict(valid, data=[dict(refund, currency="cad")]),
        }[issue]
    assert send_event(client, monkeypatch, "charge.refunded", charge).status_code == 503
    db.expire_all()
    assert order.status == "paid" and user.pro_credit_grants_remaining == 2
    assert db.query(models.StripeWebhookEvent).one().state == "retry"
    listing.side_effect = None
    listing.return_value = valid
    assert send_event(client, monkeypatch, "charge.refunded", charge).status_code == 200
    db.expire_all()
    assert order.status == "refunded" and user.pro_credit_grants_remaining == 0
    assert db.query(models.StripeWebhookEvent).one().attempts == 2


@pytest.mark.parametrize("amount", [True, 0, -1, "2100", 2100.5, 2101])
def test_individual_refund_never_coerces_or_exceeds_payment(client, db, monkeypatch, refundable_pass, amount):
    user, order, _, refund, _ = refundable_pass
    invalid = dict(refund, status="succeeded", amount=amount)
    assert send_event(client, monkeypatch, "refund.updated", invalid).status_code == 503
    db.expire_all()
    assert order.status == "paid" and user.pro_credit_grants_remaining == 2
    assert db.query(models.StripeWebhookEvent).one().state == "retry"


def test_refund_retry_cannot_replace_a_pending_amount_or_exceed_the_remaining_balance(
    client, db, monkeypatch, refundable_pass,
):
    user, order, _, refund, _ = refundable_pass
    partial = dict(refund, amount=100)
    assert send_event(client, monkeypatch, "refund.created", partial, identifier="first").status_code == 200
    for identifier in (refund["id"], "second"):
        invalid = dict(refund, id=identifier, status="succeeded")
        assert send_event(client, monkeypatch, "refund.updated", invalid, identifier=identifier).status_code == 503
    db.expire_all()
    assert order.status == "refund_pending" and user.pro_credit_grants_remaining == 2
    assert order.payment_review_state["refunds"] == {refund["id"]: {"amount": 100, "status": "pending"}}
