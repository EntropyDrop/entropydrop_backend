"""Read-only verification for digital order history and receipts."""

from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from requests import RequestException

import models
from digital_amounts import digital_amounts, requested_invoice_id, verified_paid_invoice
import payment_utils
import schemas
from stripe_ids import valid_stripe_id


def _require(condition):
    if not condition:
        raise HTTPException(409, "Unable to verify digital payment details")


def _positive_cents(value):
    _require(type(value) is int and value > 0)
    return value


def _charge_items(charge_id, resource, data=None):
    _require(valid_stripe_id(charge_id))
    if data is None:
        try:
            data = payment_utils.get_stripe_charge_items_api(charge_id, resource)
        except RequestException as exc:
            raise HTTPException(503, "Unable to retrieve payment details") from exc
    # Never treat a truncated or mismatched history as a final amount.
    _require(isinstance(data, dict) and data.get("has_more") is False and isinstance(data.get("data"), list))
    seen = set()
    for item in data["data"]:
        _require(isinstance(item, dict) and item.get("charge") == charge_id)
        item_id = item.get("id")
        _require(valid_stripe_id(item_id) and item_id not in seen)
        seen.add(item_id)
        yield item


def verified_refunds(charge: dict, listing=None) -> list[dict]:
    """Verify the complete list before applying any individual refund."""
    items = list(_charge_items(charge.get("id"), "refunds", listing))
    for refund in items:
        _require(refund.get("object", "refund") == "refund")
        _require(refund.get("currency") == "usd")
        _positive_cents(refund.get("amount"))
        _require(refund.get("status") in ("succeeded", "pending", "requires_action", "failed", "canceled"))
        intent = refund.get("payment_intent")
        if intent is not None:
            _require(valid_stripe_id(intent) and charge.get("payment_intent") in (None, intent))
    return items


def refund_summary(charge: dict, total: int):
    refunded = pending = 0
    for refund in verified_refunds(charge):
        cents = refund["amount"]
        status = refund.get("status")
        if status == "succeeded":
            refunded += cents
        elif status in ("pending", "requires_action"):
            pending += cents
    reported = charge.get("amount_refunded")
    _require(type(reported) is int and refunded <= reported <= refunded + pending <= total)
    return refunded, pending


def dispute_status(charge: dict):
    _require(type(charge.get("disputed")) is bool)
    if not charge["disputed"]:
        return None
    states = {item.get("status") for item in _charge_items(charge["id"], "disputes")}
    active = {
        "warning_needs_response", "warning_under_review", "needs_response",
        "under_review", "appeal_needs_response", "appeal_under_review",
    }
    _require(states and states <= active | {"won", "lost", "warning_closed", "prevented"})
    if states & active:
        return "open"
    return "lost" if "lost" in states else None


def verified_charge(session: dict, total: int):
    """Require a captured USD charge bound to the expanded payment intent."""
    _require(session.get("mode") == "payment" and session.get("payment_status") == "paid")
    _require(session.get("currency") == "usd" and _positive_cents(session.get("amount_total")) == total)
    intent = session.get("payment_intent")
    _require(isinstance(intent, dict) and intent.get("object") == "payment_intent")
    intent_id = intent.get("id")
    _require(valid_stripe_id(intent_id) and intent.get("status") == "succeeded")
    charge = intent.get("latest_charge")
    # A card Charge and a WeChat Pay Charge can have different ID formats.
    _require(isinstance(charge, dict) and charge.get("object") == "charge")
    _require(valid_stripe_id(charge.get("id")) and charge["id"] != intent_id)
    _require(charge.get("payment_intent") == intent_id)
    _require(charge.get("paid") is True and charge.get("captured") is True)
    _require(charge.get("status") == "succeeded" and charge.get("currency") == "usd")
    _require(intent.get("currency") == "usd")
    for obj, field in ((intent, "amount"), (intent, "amount_received"),
                       (charge, "amount"), (charge, "amount_captured")):
        _require(_positive_cents(obj.get(field)) == total)
    return intent_id, charge


def fulfillment_charge(session: dict):
    """Incomplete provider data remains retryable, never a signal to grant."""
    intent = session.get("payment_intent")
    charge = intent.get("latest_charge") if isinstance(intent, dict) else None
    if (not isinstance(charge, dict) or not charge.get("id") or not intent.get("id")
            or any(key not in intent for key in ("object", "currency", "status", "amount", "amount_received"))
            or any(key not in charge for key in ("object", "currency", "status", "amount", "amount_captured",
                                                 "payment_intent", "paid", "captured"))
            or type(charge.get("disputed")) is not bool or type(charge.get("amount_refunded")) is not int):
        raise HTTPException(503, "Payment charge details are not available")
    total = _positive_cents(session.get("amount_total"))
    _require(0 <= charge["amount_refunded"] <= total)
    return verified_charge(session, total)


def _hosted_invoice_url(invoice):
    """Return an ephemeral Stripe URL only in the owner's uncached payment-status response."""
    url = invoice.get("hosted_invoice_url") if invoice else None
    prefix = "https://invoice.stripe.com/i/"
    if isinstance(url, str) and url.startswith(prefix) and len(url) > len(prefix):
        return url
    return None


def verify_digital_payment(
    order_id: str, user_id: str, order: models.Order | None, purchase: models.CreditLog | None,
) -> schemas.DigitalPaymentStatus:
    """Fetch only by a session from the authenticated owner's existing purchase."""
    from credit_payments import STRIPE_CREDIT_SOURCE

    if order is not None:
        _require(order.user_id == user_id and order.order_type == ("credits" if purchase else "subscription"))
        _require(order.status in ("paid", "refund_pending", "partially_refunded", "refunded", "disputed"))
    if purchase is not None:
        _require(purchase.user_id == user_id and purchase.source.startswith(STRIPE_CREDIT_SOURCE))
        session_id = purchase.source.removeprefix(STRIPE_CREDIT_SOURCE)
        _require(not order or order.stripe_checkout_session_id == session_id)
    else:
        _require(order is not None)
        session_id = order.stripe_checkout_session_id
    _require(valid_stripe_id(session_id))
    expand = ["payment_intent.latest_charge"]
    if order and order.stripe_invoice_id and order.stripe_invoice_paid_cents is not None:
        expand.append("invoice")
    session = payment_utils.get_stripe_checkout_session_api(session_id, expand=expand)
    _require(isinstance(session, dict) and session.get("id") == session_id)
    _require(session.get("mode") == "payment" and session.get("payment_status") == "paid")
    total = _positive_cents(session.get("amount_total"))
    meta = session.get("metadata")
    _require(isinstance(meta, dict) and meta.get("user_id") == user_id)
    _require(session.get("currency") == "usd")
    tax_cents, tax_behavior = 0, "disabled"
    invoice = None
    if order and not purchase and meta.get("kind") == "order":
        # Historical fixed-price membership orders predate the Pro checkout flow.
        _require(meta.get("order_id") == order.id and session.get("client_reference_id") == order.id)
    else:
        try:
            amounts = digital_amounts(session)
        except HTTPException as exc:
            raise HTTPException(409, "Unable to verify digital payment details") from exc
        tax_cents, tax_behavior = amounts.tax, amounts.behavior
        if order and order.stripe_invoice_id and order.stripe_invoice_paid_cents == total:
            invoice = verified_paid_invoice(session, amounts)
        if order and order.stripe_tax_behavior is not None:
            _require(order.stripe_tax_behavior == tax_behavior and order.stripe_tax_cents == tax_cents)
            _require(Decimal(str(order.price)) * 100 == amounts.quoted)
        elif order:
            _require(tax_behavior == "disabled")
        if purchase:
            _require(meta.get("kind") == "credits" and meta.get("credits") == str(purchase.amount))
        else:
            _require(meta.get("kind") in ("pro_pass", "pro_upgrade"))
    intent_id, charge = verified_charge(session, total)
    if order:
        _require(Decimal(str(order.total_price)) * 100 == total)
        _require(not order.stripe_payment_intent_id or order.stripe_payment_intent_id == intent_id)
        _require(not order.stripe_charge_id or order.stripe_charge_id == charge["id"])
        _require(not order.stripe_invoice_id or order.stripe_invoice_id == requested_invoice_id(session))

    refunded, pending = refund_summary(charge, total)
    status = ("refund_pending" if pending else "refunded" if refunded == total
              else "partially_refunded" if refunded else "paid")
    return schemas.DigitalPaymentStatus(
        order_id=order_id, total_cents=total, status=status,
        tax_cents=tax_cents, tax_behavior=tax_behavior,
        stripe_invoice_id=invoice["id"] if invoice else None,
        stripe_invoice_url=_hosted_invoice_url(invoice),
        refunded_cents=refunded, pending_cents=pending, dispute=dispute_status(charge),
        stripe_payment_intent_id=intent_id, checked_at=datetime.now(timezone.utc),
    )
