"""Contract and recovery tests. All Stripe calls are mocked, including signed redelivery."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import stripe

import auth
import backend_utils
from config import settings
from main import app
import models
import payment_utils
from stripe_fixtures import refunded_charge
from test_digital_checkout import buyer, create, paid_session, send_capture, sweep

CREDITS = "/api/credits/purchase"
PRO = "/api/orders/subscription/create"
KEY = {"Idempotency-Key": "one-local-attempt"}
PRODUCTS = [
    (CREDITS, {"amount": 5}),
    (PRO, {"tier": "pro_plus", "expected_amount_cents": 800, "expected_credits": 100}),
    (PRO, {"tier": "pro_max", "action": "upgrade"}),
]


def start_product(buyer, db, payload):
    if payload.get("action") == "upgrade":
        buyer.pro_level = "pro-plus"
        buyer.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=31)
        db.commit()


def mock_create(monkeypatch):
    checkout = Mock(return_value={"id": "cs_recovery", "url": "https://checkout.stripe.com/c/pay/cs_recovery"})
    monkeypatch.setattr("routers.credit.create_stripe_checkout_session_api", checkout)
    monkeypatch.setattr(payment_utils, "create_stripe_checkout_session_api", checkout)
    return checkout


@pytest.mark.parametrize("route,payload", PRODUCTS)
def test_same_attempt_replays_open_and_fulfilled_even_after_entitlement_change(
    client, db, buyer, monkeypatch, route, payload,
):
    start_product(buyer, db, payload)
    checkout = mock_create(monkeypatch)
    original = client.post(route, json=payload, headers=KEY)
    assert original.status_code == 200, original.text
    row = db.query(models.DigitalCheckout).one()
    assert row.creation_params is None and "checkout.stripe.com" not in json.dumps(row.request_snapshot)
    assert checkout.call_args.kwargs["idempotency_key"] == "digital:" + row.id
    session = paid_session(row.product)
    lookup = Mock(return_value={**session, "payment_status": "unpaid", "status": "open",
                                "url": original.json()["checkout_url"]})
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", lookup)
    assert client.post("/skin" + route, json=payload, headers=KEY).json() == original.json()
    lookup.return_value = session
    captured = client.post(route, json=payload, headers=KEY).json()
    assert captured["checkout_status"] == "complete" and "checkout_url" not in captured
    assert sweep(db).state == "fulfilled"
    monkeypatch.setitem(app.dependency_overrides, auth.get_current_user, lambda: db.get(models.User, "digital-buyer"))
    lookup.reset_mock()
    confirmed = client.post(route, json=payload, headers=KEY)
    assert confirmed.status_code == 200 and confirmed.json()["checkout_status"] == "fulfilled"
    assert confirmed.json()["session_id"] == "cs_recovery" and "checkout_url" not in confirmed.json()
    lookup.assert_not_called()
    assert checkout.call_count == db.query(models.DigitalCheckout).count() == db.query(models.Order).count() == 1


@pytest.mark.parametrize("route,change", [
    (CREDITS, {"amount": 10}), (PRO, {"tier": "pro_plus"}),
    (CREDITS, {"amount": 5, "return_url": "https://entropydrop.com/different"}),
])
def test_changed_intent_rejected_without_new_session(client, db, buyer, monkeypatch, route, change):
    create_api = mock_create(monkeypatch)
    assert client.post(CREDITS, json={"amount": 5}, headers=KEY).status_code == 200
    result = client.post(route, json=change, headers=KEY)
    assert result.status_code == 409 and result.json()["detail"]["code"] == "checkout_conflict"
    assert create_api.call_count == db.query(models.DigitalCheckout).count() == 1


def test_same_pack_new_key_and_other_user_are_separate(client, db, buyer, monkeypatch):
    create_api = mock_create(monkeypatch)
    create_api.side_effect = [{"id": f"cs_sale_{n}", "url": "https://checkout.stripe.com/c/pay"} for n in range(3)]
    for key in (KEY, {"Idempotency-Key": "another-purchase"}):
        assert client.post(CREDITS, json={"amount": 5}, headers=key).status_code == 200
    other = models.User(id="another", email="another@example.test")
    db.add(other)
    db.commit()
    monkeypatch.setitem(app.dependency_overrides, auth.get_current_user, lambda: other)
    assert client.post(CREDITS, json={"amount": 5}, headers=KEY).status_code == 200
    assert db.query(models.DigitalCheckout).count() == 3
    assert len({c.kwargs["idempotency_key"] for c in create_api.call_args_list}) == 3


def test_ambiguous_create_waits_for_worker_and_preserves_settings(client, db, buyer, monkeypatch):
    configure(monkeypatch, "exclusive", invoices=True)
    create_api = mock_create(monkeypatch)
    create_api.side_effect = TimeoutError()
    assert client.post(CREDITS, json={"amount": 5}, headers=KEY).status_code == 500
    first = deepcopy(create_api.call_args.kwargs)
    assert client.post(CREDITS, json={"amount": 5}, headers=KEY).json()["detail"]["code"] == "checkout_pending"
    assert create_api.call_count == 1
    configure(monkeypatch, "disabled")
    create_api.side_effect = None
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", Mock(return_value=taxed(first["metadata"])))
    assert sweep(db).state == "fulfilled"
    assert create_api.call_count == 2 and create_api.call_args.kwargs == first
    assert db.query(models.Order).one().total_price == 5.50


def test_replay_expired_session_requires_a_new_click(client, buyer, db, monkeypatch):
    create_api = mock_create(monkeypatch)
    assert client.post(CREDITS, json={"amount": 5}, headers=KEY).status_code == 200
    expired = dict(paid_session(create_api.call_args.kwargs["metadata"]), status="expired", payment_status="unpaid")
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", Mock(return_value=expired))
    result = client.post(CREDITS, json={"amount": 5}, headers=KEY)
    assert result.status_code == 409 and result.json()["detail"]["code"] == "checkout_closed"
    assert db.query(models.DigitalCheckout).one().state == "expired" and create_api.call_count == 1


def configure(monkeypatch, behavior, *, invoices=False):
    monkeypatch.setattr(settings, "STRIPE_DIGITAL_TAX_BEHAVIOR", behavior)
    monkeypatch.setattr(settings, "STRIPE_CREDITS_TAX_CODE", "txcd_12345678")
    monkeypatch.setattr(settings, "STRIPE_PRO_TAX_CODE", "txcd_87654321")
    monkeypatch.setattr(settings, "STRIPE_INVOICE_CREATION_ENABLED", invoices)


def taxed(metadata):
    session = paid_session(metadata)
    quoted = session["amount_total"]
    behavior = metadata.get("tax_behavior", "disabled")
    tax = {"inclusive": round(quoted / 11), "exclusive": round(quoted / 10), "disabled": 0}[behavior]
    total = quoted + (tax if behavior == "exclusive" else 0)
    session.update(amount_subtotal=quoted, amount_total=total,
                   total_details={"amount_discount": 0, "amount_shipping": 0, "amount_tax": tax},
                   automatic_tax={"enabled": behavior != "disabled", "status": "complete" if behavior != "disabled" else None})
    intent = session["payment_intent"]
    intent.update(amount=total, amount_received=total, currency="usd")
    intent["latest_charge"]["amount"] = intent["latest_charge"]["amount_captured"] = total
    return session


@pytest.mark.parametrize("behavior,invoices", [
    ("disabled", False), ("exclusive", False), ("inclusive", True), ("disabled", True),
])
@pytest.mark.parametrize("route,payload", PRODUCTS)
def test_provider_post_only_opts_into_configured_features(
    client, db, buyer, monkeypatch, behavior, invoices, route, payload,
):
    start_product(buyer, db, payload)
    buyer.stripe_customer_id = "cus_prior_shipping_address"
    db.commit()
    configure(monkeypatch, behavior, invoices=invoices)
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "test-only")
    monkeypatch.setattr(settings, "STRIPE_API_BASE", "https://stripe-api.example.invalid")
    post = Mock(return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
        "object": "checkout.session", "livemode": False, "id": "cs_recovery", "url": "https://checkout.stripe.com/c/pay/cs_recovery",
    }))
    monkeypatch.setattr(payment_utils.requests, "post", post)
    result = client.post(route, json=payload, headers=KEY)
    assert result.status_code == 200, result.text
    assert post.call_count == 1 and post.call_args.args[0].endswith("/v1/checkout/sessions")
    data, headers = dict(post.call_args.kwargs["data"]), post.call_args.kwargs["headers"]
    row = db.query(models.DigitalCheckout).one()
    assert headers["Idempotency-Key"] == "digital:" + row.id
    assert headers["Stripe-Version"] == stripe.api_version == payment_utils.STRIPE_API_VERSION
    assert data["mode"] == "payment" and "ui_mode" not in data
    assert data["origin_context"] == "web" and data["integration_identifier"] == "hosted_web_0001"
    assert data["adaptive_pricing[enabled]"] == "false" and data["line_items[0][price_data][currency]"] == "usd"
    assert data["line_items[0][price_data][unit_amount]"] == row.product["amount_cents"]
    if behavior != "disabled":
        assert data["automatic_tax[enabled]"] == "true" and data["billing_address_collection"] == "required"
        assert "customer" not in data and data["customer_email"] == buyer.email
        assert data["line_items[0][price_data][tax_behavior]"] == behavior
        assert data["line_items[0][price_data][product_data][tax_code]"] == (
            "txcd_12345678" if route == CREDITS else "txcd_87654321"
        )
    else:
        assert data["customer"] == buyer.stripe_customer_id
        assert data["billing_address_collection"] == "auto"
        assert not any("tax" in name for name in data)
    if invoices:
        assert data["invoice_creation[enabled]"] == "true"
        assert data["invoice_creation[invoice_data][metadata][purchase_id]"] == row.id
        assert data["invoice_creation[invoice_data][metadata][kind]"] == row.product["kind"]
    else:
        assert not any("invoice" in name for name in data)


def test_missing_tax_classification_stops_before_creating_anything(client, db, buyer, monkeypatch):
    configure(monkeypatch, "exclusive")
    monkeypatch.setattr(settings, "STRIPE_CREDITS_TAX_CODE", "")
    create_api = mock_create(monkeypatch)
    assert client.post(CREDITS, json={"amount": 5}, headers=KEY).status_code == 503
    assert db.query(models.DigitalCheckout).count() == create_api.call_count == 0


@pytest.mark.parametrize("kind,grant", [("credits", 50), ("initial", 100), ("extension", 0), ("upgrade", 200)])
@pytest.mark.parametrize("behavior", ["exclusive", "inclusive", "disabled"])
def test_reconcile_grants_only_quoted_credits_and_verifies_the_gross_receipt(
    db, client, buyer, monkeypatch, kind, grant, behavior,
):
    if kind in ("upgrade", "extension"):
        start_product(buyer, db, {"action": "upgrade"})
    configure(monkeypatch, behavior)
    checkout = create(client, monkeypatch, kind)
    session = taxed(checkout.call_args.kwargs["metadata"])
    quoted, total, tax = session["amount_subtotal"], session["amount_total"], session["total_details"]["amount_tax"]
    configure(monkeypatch, "disabled")
    backend_utils.redis_conn.set("config:payment_enabled", 0)
    lookup = Mock(return_value=session)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", lookup)
    monkeypatch.setattr(payment_utils, "get_stripe_charge_items_api", Mock(return_value={"has_more": False, "data": []}))
    assert sweep(db).state == "fulfilled"
    order = db.query(models.Order).one()
    assert (order.price, order.total_price, order.stripe_tax_cents) == (quoted / 100, total / 100, tax)
    assert order.stripe_tax_behavior == behavior and db.get(models.User, "digital-buyer").credits == grant
    assert total == quoted + (tax if behavior == "exclusive" else 0)
    monkeypatch.setitem(app.dependency_overrides, auth.get_current_user, lambda: db.get(models.User, "digital-buyer"))
    order_id = ("credit:" if kind == "credits" else "") + order.id
    verify = f"/api/orders/{order_id}/payment-status"
    response = client.get(verify)
    assert response.status_code == 200, response.text
    snapshot = response.json()
    assert (snapshot["tax_cents"], snapshot["tax_behavior"], snapshot["total_cents"]) == (tax, behavior, total)
    assert snapshot["stripe_invoice_id"] is None
    if behavior == "inclusive":
        session["total_details"]["amount_tax"] += 1
        assert client.get(verify).status_code == 409
    if behavior == "exclusive":
        from routers import webhooks
        webhooks._handle_charge_refunded(db, refunded_charge("ch_recovery", quoted, total=total))
        db.refresh(order)
        assert order.status == "partially_refunded"


@pytest.mark.parametrize("field,value", [
    ("amount_subtotal", 499), ("amount_total", 551), ("amount_total", 550.0),
    ("currency", "eur"), ("total_details.amount_discount", 1), ("total_details.amount_shipping", 1),
    ("total_details.amount_tax", -1), ("total_details.amount_tax", True), ("total_details.amount_tax", 51),
    ("automatic_tax.status", "failed"), ("automatic_tax.enabled", False),
    ("metadata.tax_behavior", "inclusive"), ("metadata.amount_cents", "550"),
    ("payment_intent.amount_received", 500), ("payment_intent.amount", 500),
    ("payment_intent.latest_charge.amount_captured", 500), ("payment_intent.currency", "eur"),
])
def test_tax_never_weakens_validation(db, client, buyer, monkeypatch, field, value):
    configure(monkeypatch, "exclusive")
    checkout = create(client, monkeypatch, "credits")
    session = taxed(checkout.call_args.kwargs["metadata"])
    target = session
    *parents, leaf = field.split(".")
    for key in parents:
        target = target[key]
    target[leaf] = value
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", Mock(return_value=session))
    assert sweep(db).state == "manual_review"
    assert db.get(models.User, "digital-buyer").credits == 0 and db.query(models.Order).count() == 0


def test_unrequested_tax_cannot_change_an_existing_sale(db, client, buyer, monkeypatch):
    metadata = create(client, monkeypatch, "credits").call_args.kwargs["metadata"]
    session = taxed({**metadata, "tax_behavior": "exclusive", "tax_code": "txcd_12345678"})
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", Mock(return_value=session))
    assert sweep(db).state == "manual_review"
    assert db.query(models.Order).count() == 0


def send_event(client, monkeypatch, name, resource, *, identifier="evt_one", prefix="/api", **options):
    secret = "fixture-only"
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", secret)
    event = {"type": name, "livemode": False, "id": identifier, "data": {"object": resource}, **options}
    raw = json.dumps(event)
    signature = stripe.WebhookSignature.generate_signature_header(raw, secret)
    return client.post(prefix + "/webhooks/stripe", content=raw.encode(), headers={
        "Content-Type": "application/json", "Stripe-Signature": signature,
    })


def wechat_session(metadata):
    session = paid_session(metadata)
    total = session["amount_total"]
    intent = session["payment_intent"]
    intent.update(object="payment_intent", currency="usd", amount=total, amount_received=total)
    intent["latest_charge"].update(
        object="charge", id="py_wechat", amount=total, paid=True, captured=True, refunded=False,
        payment_method_details={"type": "wechat_pay"},
    )
    return session


@pytest.mark.parametrize("kind,grant", [("initial", 100), ("credits", 50)])
@pytest.mark.parametrize("first", ["webhook", "return", "worker", "review"])
def test_wechat_payment_is_fulfilled_once_and_verifiable(db, buyer, client, monkeypatch, kind, grant, first):
    checkout = create(client, monkeypatch, kind)
    session = wechat_session(checkout.call_args.kwargs["metadata"])
    event = dict(session, payment_intent="pi_recovery")
    lookup = Mock(return_value=session)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", lookup)
    monkeypatch.setattr("routers.credit.get_stripe_checkout_session_api", lookup)
    monkeypatch.setattr("routers.order.get_stripe_checkout_session_api", lookup)
    history = Mock(return_value={"has_more": False, "data": []})
    monkeypatch.setattr(payment_utils, "get_stripe_charge_items_api", history)
    if first == "return":
        assert send_capture(client, kind).status_code == 200
    elif first == "worker":
        assert sweep(db).state == "fulfilled"
        monkeypatch.setitem(app.dependency_overrides, auth.get_current_user, lambda: db.get(models.User, "digital-buyer"))
    elif first == "review":
        row = db.query(models.DigitalCheckout).one()
        row.state, row.last_error = "manual_review", "fulfillment_conflict"
        db.commit()
        url = f"/api/monitor/digital-checkouts/{row.id}/resolve"
        decision = {"action": "retry", "note": "Verified WeChat Pay charge"}
        assert client.post(url, json=decision).status_code == 200
        assert client.post(url, json=decision).status_code == 409
    for prefix in ("/api", "/skin/api"):
        result = send_event(client, monkeypatch, "checkout.session.completed", event, prefix=prefix)
        assert result.status_code == 200 and result.json()["status"] == "success"
    assert send_capture(client, kind).status_code == 200
    db.expire_all()
    assert db.query(models.DigitalCheckout).one().state == "fulfilled"
    assert db.query(models.StripeWebhookEvent).one().state == "success"
    assert db.query(models.CreditLog).one().amount == db.get(models.User, "digital-buyer").credits == grant
    order = db.query(models.Order).one()
    assert order.stripe_charge_id == "py_wechat" and order.status == "paid"
    order_id = ("credit:" if kind == "credits" else "") + order.id
    assert client.get(f"/api/orders/{order_id}/payment-status").json()["status"] == "paid"
    history.assert_called_with("py_wechat", "refunds")


@pytest.mark.parametrize("change", [
    {"id": "py_ "}, {"id": "py_bad/id"}, {"id": "pi_recovery"}, {"object": "refund"},
    {"payment_intent": "pi_other"}, {"currency": "eur"}, {"amount_captured": 799},
    {"paid": False}, {"captured": False},
])
def test_invalid_wechat_charge_never_grants(db, buyer, client, monkeypatch, change):
    checkout = create(client, monkeypatch, "initial")
    session = wechat_session(checkout.call_args.kwargs["metadata"])
    session["payment_intent"]["latest_charge"].update(change)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", Mock(return_value=session))
    event = dict(session, payment_intent="pi_recovery")
    assert send_event(client, monkeypatch, "checkout.session.completed", event).status_code == 409
    assert db.query(models.Order).count() == db.query(models.CreditLog).count() == 0
    assert not db.get(models.User, "digital-buyer").is_pro


@pytest.mark.parametrize("kind", ["credits", "initial"])
def test_signed_redelivery_uses_one_receipt_and_retries_early_invoice_without_granting_twice(
    db, client, buyer, monkeypatch, kind,
):
    configure(monkeypatch, "exclusive", invoices=True)
    create_api = create(client, monkeypatch, kind)
    params = create_api.call_args.kwargs
    session = taxed(params["metadata"])
    session["customer"] = "cus_owner"
    invoice = {
        "id": "in_sale", "object": "invoice", "metadata": params["invoice_creation"]["invoice_data"]["metadata"],
        "amount_paid": session["amount_total"], "amount_remaining": 0, "total": session["amount_total"],
        "status": "paid", "currency": "usd", "customer": "cus_owner",
        "hosted_invoice_url": "https://invoice.stripe.com/never-store-this",
    }
    lookup = Mock(return_value=session)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", lookup)
    monkeypatch.setattr(payment_utils, "get_stripe_charge_items_api", Mock(return_value={"has_more": False, "data": []}))
    early = send_event(client, monkeypatch, "invoice.paid", invoice, identifier="evt_inv")
    assert early.status_code == 503
    assert db.query(models.StripeWebhookEvent).one().state == "awaiting_order"
    assert db.query(models.CreditLog).count() == db.query(models.Order).count() == 0
    lookup.assert_not_called()
    checkout_event = {**session, "payment_intent": "pi_recovery"}
    for prefix in ("/api", "/skin/api"):
        response = send_event(client, monkeypatch, "checkout.session.completed", checkout_event, prefix=prefix)
        assert response.status_code == 200, response.text
    lookup.assert_called_once()
    order = db.query(models.Order).one()
    assert order.stripe_invoice_id is None
    session["invoice"] = invoice
    for prefix in ("/skin/api", "/api"):
        result = send_event(client, monkeypatch, "invoice.paid", invoice, identifier="evt_inv", prefix=prefix)
        assert result.status_code == 200, result.text
    assert lookup.call_count == 2
    db.refresh(order)
    assert order.stripe_invoice_id == "in_sale" and order.stripe_invoice_paid_cents == session["amount_total"]
    assert db.get(models.StripeWebhookEvent, (False, "platform", "evt_inv")).attempts == 2
    assert db.query(models.StripeWebhookEvent).count() == 2
    assert db.query(models.Order).count() == db.query(models.CreditLog).count() == 1
    order_id = ("credit:" if kind == "credits" else "") + order.id
    verified = client.get(f"/api/orders/{order_id}/payment-status")
    assert verified.status_code == 200 and verified.json()["stripe_invoice_id"] == "in_sale"
    assert "never-store-this" not in verified.text
    invoice["hosted_invoice_url"] = "https://invoice.stripe.com/i/test_sandbox"
    current = client.get(f"/api/orders/{order_id}/payment-status")
    assert "no-store" in current.headers["Cache-Control"]
    assert current.json()["stripe_invoice_url"] == invoice["hosted_invoice_url"]
    assert lookup.call_args.kwargs["expand"] == ["payment_intent.latest_charge", "invoice"]
    invoice["customer"] = "cus_wrong"
    assert client.get(f"/api/orders/{order_id}/payment-status").json()["stripe_invoice_url"] is None
    assert "invoice.stripe.com" not in client.get("/api/orders?include_credit_purchases=true").text
    lookup.reset_mock()
    monkeypatch.setitem(app.dependency_overrides, auth.get_current_user, lambda: SimpleNamespace(id="somebody"))
    assert client.get(f"/api/orders/{order_id}/payment-status").status_code == 404
    lookup.assert_not_called()


@pytest.mark.parametrize("change", [
    {"id": "in_other"}, {"status": "open"}, {"amount_paid": 499}, {"currency": "eur"},
    {"customer": "cus_other"}, {"metadata": {"purchase_id": "different", "kind": "credits"}},
])
def test_invoice_cannot_be_misbound(db, client, buyer, monkeypatch, change):
    configure(monkeypatch, "disabled", invoices=True)
    params = create(client, monkeypatch, "credits").call_args.kwargs
    session = dict(taxed(params["metadata"]), customer="cus_original", invoice="in_original")
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", Mock(return_value=session))
    assert send_event(client, monkeypatch, "checkout.session.completed", session).status_code == 200
    invoice = {"id": "in_original", "customer": "cus_original", "currency": "usd", "status": "paid",
               "amount_paid": 500, "amount_remaining": 0, "total": 500,
               "metadata": params["invoice_creation"]["invoice_data"]["metadata"]}
    session["invoice"] = {**invoice, **change}
    error = send_event(client, monkeypatch, "invoice.paid", invoice, identifier="evt_invoice")
    assert error.status_code == 409
    assert db.query(models.Order).one().stripe_invoice_paid_cents is None
    assert db.query(models.CreditLog).count() == 1 and db.get(models.User, "digital-buyer").credits == 50


@pytest.mark.parametrize("status,intent,state", [
    ("expired", None, "expired"), ("complete", "canceled", "failed"),
    ("complete", "requires_payment_method", "failed"), ("complete", "processing", "pending"),
    ("open", "requires_payment_method", "pending"),
])
def test_terminal_notifications_check_current_session_before_closing(
    db, buyer, client, monkeypatch, status, intent, state,
):
    checkout = create(client, monkeypatch, "credits")
    session = paid_session(checkout.call_args.kwargs["metadata"])
    session.update(status=status, payment_status="unpaid", payment_intent={"status": intent} if intent else None)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", Mock(return_value=session))
    event = "checkout.session.expired" if status == "expired" else "checkout.session.async_payment_failed"
    assert send_event(client, monkeypatch, event, session).status_code == 200
    assert db.query(models.DigitalCheckout).one().state == state
    assert db.query(models.CreditLog).count() == 0


def test_stale_failure_and_transient_lookup_do_not_lose_a_settled_sale(db, buyer, client, monkeypatch):
    checkout = create(client, monkeypatch, "credits")
    paid = paid_session(checkout.call_args.kwargs["metadata"])
    event = dict(paid, payment_status="unpaid", status="expired", payment_intent=None)
    lookup = Mock(side_effect=[TimeoutError(), paid])
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", lookup)
    for expected in (503, 200, 200):
        result = send_event(client, monkeypatch, "checkout.session.expired", event)
        assert result.status_code == expected
    assert lookup.call_count == db.query(models.StripeWebhookEvent).one().attempts == 2
    assert db.query(models.DigitalCheckout).one().state == "fulfilled"
    assert db.query(models.CreditLog).one().amount == 50


def test_unknown_refund_returns_retryable_failure_then_binds_to_order(db, buyer, client, monkeypatch):
    refund = {"id": "re_early", "payment_intent": "pi_later", "currency": "usd", "amount": 500, "status": "succeeded"}
    assert send_event(client, monkeypatch, "refund.updated", refund).status_code == 503
    assert db.query(models.StripeWebhookEvent).one().state == "awaiting_order"
    db.add(models.Order(user_id=buyer.id, order_type="credits", status="paid", stripe_payment_intent_id="pi_later",
                        price=5, total_price=5))
    db.commit()
    assert send_event(client, monkeypatch, "refund.updated", refund).status_code == 200
    assert db.query(models.Order).one().status == "refunded"
    assert db.query(models.StripeWebhookEvent).one().state == "success"


def test_bad_signatures_and_wrong_environment_never_get_a_receipt(db, client, monkeypatch):
    secret, raw = "test-only", '{"type":"invoice.paid","id":"evt_1"}'
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", secret)
    for delta in (-600, 600):
        header = stripe.WebhookSignature.generate_signature_header(raw, secret, int(datetime.now().timestamp()) + delta)
        assert client.post("/api/webhooks/stripe", content=raw, headers={"Stripe-Signature": header}).status_code == 400
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_fixture")
    assert send_event(client, monkeypatch, "invoice.paid", {"id": "in_1"}, livemode=True).status_code == 400
    assert db.query(models.StripeWebhookEvent).count() == 0


def test_confirmed_charge_after_expiry_remains_visible_to_review(db, buyer, client, monkeypatch):
    checkout = create(client, monkeypatch, "credits")
    session = paid_session(checkout.call_args.kwargs["metadata"])
    expired = dict(session, payment_status="unpaid", status="expired", payment_intent=None)
    monkeypatch.setattr(payment_utils, "get_stripe_checkout_session_api", Mock(side_effect=[expired, session]))
    assert send_event(client, monkeypatch, "checkout.session.expired", expired).status_code == 200
    assert db.query(models.DigitalCheckout).one().state == "expired"
    late = send_event(client, monkeypatch, "checkout.session.completed", session, identifier="evt_late")
    assert late.json()["status"] == "manual_review"
    row = db.query(models.DigitalCheckout).one()
    assert (row.state, row.last_error) == ("manual_review", "late_payment")
    assert db.query(models.Order).count() == db.query(models.CreditLog).count() == 0


@pytest.mark.parametrize("behavior", ["disabled", "inclusive", "exclusive"])
def test_digital_tax_notice_tracks_availability_without_exposing_settings(client, db, monkeypatch, behavior):
    configure(monkeypatch, behavior, invoices=True)
    for enabled in (True, False):
        backend_utils.redis_conn.set("config:payment_enabled", int(enabled))
        status = client.get("/api/orders/payment/status")
        assert "no-store" in status.headers["cache-control"]
        data = status.json()
        assert data["payment_enabled"] is enabled
        assert data.get("digital_tax_behavior", "disabled") == (behavior if enabled else "disabled")
        assert "txcd_" not in status.text and "invoice" not in status.text


@pytest.mark.parametrize("key", ["", " " * 5, "bad/key", "x" * 129])
def test_reject_invalid_browser_keys_before_any_create(client, db, buyer, monkeypatch, key):
    checkout = mock_create(monkeypatch)
    response = client.post(CREDITS, json={"amount": 5}, headers={"Idempotency-Key": key})
    assert response.status_code == 400
    assert db.query(models.DigitalCheckout).count() == checkout.call_count == 0


@pytest.mark.parametrize("route,payload", PRODUCTS)
def test_checkout_to_invoice_over_prepared_stripe_http_requests(
    client, db, buyer, monkeypatch, route, payload,
):
    """Intercept only the final HTTP transport, leaving our requests and Stripe signing code intact."""
    from urllib.parse import parse_qsl, urlsplit
    import requests

    start_product(buyer, db, payload)
    configure(monkeypatch, "exclusive", invoices=True)
    monkeypatch.setattr(settings, "STRIPE_API_BASE", "https://stripe-api.example.invalid")
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_fixture")
    posts = []
    current = {}
    invoice = {}

    def respond(adapter, request, **options):
        url = urlsplit(request.url)
        assert (url.scheme, url.netloc) == ("https", "stripe-api.example.invalid")
        assert request.headers["Stripe-Version"] == stripe.api_version
        assert request.headers["Authorization"] == "Bearer sk_test_fixture"
        assert options["timeout"] == payment_utils.STRIPE_TIMEOUT_SECONDS
        if request.method == "POST":
            assert url.path == "/v1/checkout/sessions"
            assert request.headers["Content-Type"] == "application/x-www-form-urlencoded"
            form = dict(parse_qsl(request.body))
            metadata = {k[9:-1]: v for k, v in form.items() if k.startswith("metadata[")}
            assert request.headers["Idempotency-Key"] == "digital:" + metadata["purchase_id"]
            assert form["invoice_creation[invoice_data][metadata][purchase_id]"] == metadata["purchase_id"]
            assert form["automatic_tax[enabled]"] == form["invoice_creation[enabled]"] == "true"
            assert form["mode"] == "payment" and "{CHECKOUT_SESSION_ID}" in form["success_url"]
            assert form["line_items[0][price_data][unit_amount]"] == metadata["amount_cents"]
            posts.append(form)
            current.update(id="cs_recovery", object="checkout.session", livemode=False, mode="payment", metadata=metadata, status="open",
                           payment_status="unpaid", url="https://checkout.stripe.com/c/pay/cs_recovery")
            body = current
        elif request.method == "GET" and url.path == "/v1/checkout/sessions/cs_recovery":
            body = dict(current)
            if ("expand[1]", "invoice") in parse_qsl(url.query):
                body["invoice"] = invoice
        elif request.method == "GET" and url.path == "/v1/refunds":
            assert dict(parse_qsl(url.query))["charge"] == "ch_recovery"
            body = {"data": [], "has_more": False}
        else:
            pytest.fail("Unexpected provider request")
        response = requests.Response()
        response.status_code, response.request, response.url = 200, request, request.url
        response._content = json.dumps(body).encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", respond)
    first = client.post(route, json=payload, headers=KEY)
    assert first.status_code == 200, first.text
    assert client.post(route, json=payload, headers=KEY).json() == first.json()
    current.update(taxed(current["metadata"]), customer="cus_customer", invoice="in_paid", url=None)
    invoice.update(id="in_paid", object="invoice", status="paid", amount_paid=current["amount_total"], total=current["amount_total"],
                   amount_remaining=0, currency="usd", customer="cus_customer",
                   hosted_invoice_url="https://invoice.stripe.com/i/fixture",
                   metadata={k: current["metadata"][k] for k in ("kind", "purchase_id")})
    backend_utils.redis_conn.set("config:payment_enabled", 0)
    assert client.post(route, json=payload, headers=KEY).status_code == 503
    callback = "/api/credits/capture" if route == CREDITS else "/api/orders/subscription/activate"
    assert client.post(callback, json={"session_id": "cs_recovery"}).status_code == 200
    assert send_event(client, monkeypatch, "checkout.session.completed",
                      dict(current, payment_intent="pi_recovery")).status_code == 200
    assert send_event(client, monkeypatch, "invoice.paid", invoice, identifier="evt_invoice").status_code == 200
    order = db.query(models.Order).one()
    order_id = ("credit:" if route == CREDITS else "") + order.id
    verified = client.get(f"/api/orders/{order_id}/payment-status")
    assert verified.status_code == 200 and verified.json()["stripe_invoice_url"] == invoice["hosted_invoice_url"]
    assert verified.json()["total_cents"] == current["amount_total"]
    assert len(posts) == db.query(models.CreditLog).count() == db.query(models.DigitalCheckout).count() == 1
