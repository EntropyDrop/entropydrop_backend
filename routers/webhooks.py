"""Stripe webhook endpoint for Checkout fulfillment, refunds, and disputes."""
from decimal import Decimal
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from requests import RequestException
from sqlalchemy import or_
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

import models
import payment_utils
from config import settings
from credit_payments import fulfill_stripe_credit_session
from digital_checkout import ReviewRecorded, close_unpaid_checkout
from digital_amounts import digital_amounts, requested_invoice_id, verified_paid_invoice
from digital_payment_status import fulfillment_charge
from database import get_db
from figure_discounts import money
from figure_orders import notify_order, settle_figure_refund
from order_inventory import lock_order, release_stock_hold, restore_unshipped_inventory
from rate_limit import limiter
from stripe_events import AwaitingOrder, handle_delivery
from payment_review import (
    apply_payment_holds, charge_refund_details, observe_charge_refunds, record_dispute, record_refund, refund_totals,
)
from subscription_billing import fulfill_stripe_pro_session, reverse_pro_cycles
from payment_alerts import observe_paid_checkout
from stripe_ids import valid_stripe_id

router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])

_DISPUTE_WON_STATUSES = {"won", "warning_closed", "prevented"}


@router.post("/stripe")
@limiter.exempt
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    body = await request.body()
    return await run_in_threadpool(_process_stripe_webhook, body, dict(request.headers), db)


def _extract_id(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("id")
    if not valid_stripe_id(value):
        raise HTTPException(400, "Invalid Stripe resource reference")
    return value


def _order_cents(order: models.Order) -> int:
    try:
        return int((money(order.total_price) * Decimal(100)).to_integral_value())
    except Exception:
        return 0


def _find_matching_order_ids(
    db: Session,
    *,
    pi_id: str | None,
    charge_id: str | None,
    refund_id: str | None = None,
    metadata_order_id: str | None = None,
) -> list[str]:
    clauses = []
    if pi_id:
        clauses.append(models.Order.stripe_payment_intent_id == pi_id)
    if charge_id:
        clauses.append(models.Order.stripe_charge_id == charge_id)
    if refund_id:
        clauses.append(models.Order.stripe_refund_id == refund_id)

    ids: list[str] = []
    if clauses:
        ids = [row.id for row in db.query(models.Order.id).filter(or_(*clauses)).all()]

    if not ids and metadata_order_id:
        candidate = db.query(models.Order).filter_by(id=str(metadata_order_id)).first()
        if candidate is not None:
            pi_conflict = bool(pi_id and candidate.stripe_payment_intent_id and candidate.stripe_payment_intent_id != pi_id)
            charge_conflict = bool(charge_id and candidate.stripe_charge_id and candidate.stripe_charge_id != charge_id)
            if not pi_conflict and not charge_conflict:
                ids.append(candidate.id)
    if len(ids) > 1:
        raise HTTPException(409, "Stripe references point to multiple orders")
    return ids


def _set_order_refund_id_if_safe(db: Session, order: models.Order, refund_id: str | None) -> None:
    if not valid_stripe_id(refund_id):
        return
    if order.stripe_refund_id == refund_id:
        return
    conflict = (
        db.query(models.Order.id)
        .filter(models.Order.stripe_refund_id == refund_id, models.Order.id != order.id)
        .first()
    )
    if not conflict:
        order.stripe_refund_id = refund_id


def _apply_full_refund(
    db: Session,
    order: models.Order,
    user: models.User | None,
    *,
    refund_id: str | None = None,
) -> None:
    _set_order_refund_id_if_safe(db, order, refund_id)
    if order.status == "refunded":
        return
    if order.order_type == "print":
        settle_figure_refund(db, order)
        return
    elif order.order_type == "subscription" and user is not None:
        reverse_pro_cycles(db, user, order)
    order.status = "refunded"
    order.refund_status = "completed"
    order.refund_error = None


def _apply_partial_refund(db: Session, order: models.Order) -> None:
    if order.status == "refunded":
        return
    release_stock_hold(db, order)
    order.payment_review_state = {**(order.payment_review_state or {}), "partial_refund": True}
    apply_payment_holds(order)


def _lock_order_and_optional_user(
    db: Session, order_id: str, pi_id: str | None, charge_id: str | None,
) -> tuple[models.Order | None, models.User | None]:
    meta = db.query(models.Order.user_id, models.Order.order_type).filter_by(id=order_id).first()
    if not meta:
        return None, None
    user = None
    if meta.order_type == "subscription":
        user = db.query(models.User).filter_by(id=meta.user_id).with_for_update().populate_existing().first()
    order = db.query(models.Order).filter_by(id=order_id).with_for_update().populate_existing().first()
    # A match on one reference cannot override a conflict on the other.
    if order and ((pi_id and order.stripe_payment_intent_id not in (None, pi_id))
                  or (charge_id and order.stripe_charge_id not in (None, charge_id))):
        raise HTTPException(409, "Stripe payment references do not match this order")
    return order, user


def _handle_charge_refunded(db: Session, resource: dict) -> None:
    currency = resource.get("currency")
    if currency and str(currency).lower() != "usd":
        return
    charge_id = _extract_id(resource.get("id"))
    pi_id = _extract_id(resource.get("payment_intent"))
    meta = resource.get("metadata") or {}
    order_ids = _find_matching_order_ids(
        db, pi_id=pi_id, charge_id=charge_id, metadata_order_id=meta.get("order_id"),
    )
    if not order_ids:
        raise AwaitingOrder()

    # Fetch missing details before locking the user and order for settlement.
    details = charge_refund_details(resource)
    for order_id in order_ids:
        order, user = _lock_order_and_optional_user(db, order_id, pi_id, charge_id)
        if not order:
            db.rollback()
            continue
        if pi_id and not order.stripe_payment_intent_id:
            order.stripe_payment_intent_id = pi_id
        if charge_id and not order.stripe_charge_id:
            order.stripe_charge_id = charge_id
        order_cents = _order_cents(order)
        amount_refunded, pending = observe_charge_refunds(order, details, order_cents)
        if order_cents > 0 and amount_refunded >= order_cents:
            history = (order.payment_review_state or {}).get("refunds", {})
            succeeded_ids = [key for key, item in history.items() if item["status"] == "succeeded"]
            refund_id = succeeded_ids[0] if len(succeeded_ids) == 1 else None
            _apply_full_refund(db, order, user, refund_id=refund_id)
        elif amount_refunded > 0:
            _apply_partial_refund(db, order)
        elif pending or (order.payment_review_state or {}).get("refunds"):
            apply_payment_holds(order)
        db.commit()


def _handle_refund_updated(db: Session, resource: dict) -> None:
    currency = resource.get("currency")
    if currency and str(currency).lower() != "usd":
        return
    refund_id = _extract_id(resource.get("id"))
    charge_id = _extract_id(resource.get("charge"))
    pi_id = _extract_id(resource.get("payment_intent"))
    meta = resource.get("metadata") or {}
    status = str(resource.get("status") or "").lower()
    refund_amount = resource.get("amount")
    if not refund_id or type(refund_amount) is not int or refund_amount <= 0:
        raise HTTPException(503, "Incomplete Stripe refund event")

    order_ids = _find_matching_order_ids(
        db,
        pi_id=pi_id,
        charge_id=charge_id,
        refund_id=refund_id,
        metadata_order_id=meta.get("order_id"),
    )
    if not order_ids:
        raise AwaitingOrder()

    for order_id in order_ids:
        order, user = _lock_order_and_optional_user(db, order_id, pi_id, charge_id)
        if not order:
            db.rollback()
            continue
        if pi_id and not order.stripe_payment_intent_id:
            order.stripe_payment_intent_id = pi_id
        if charge_id and not order.stripe_charge_id:
            order.stripe_charge_id = charge_id
        if order.status == "refunded" or not record_refund(order, refund_id, status, refund_amount):
            db.rollback()
            continue
        total = _order_cents(order)
        succeeded, _ = refund_totals(order, total)
        _set_order_refund_id_if_safe(db, order, refund_id)
        if status == "succeeded":
            if total == succeeded:
                _apply_full_refund(db, order, user, refund_id=refund_id)
            elif succeeded > 0:
                _apply_partial_refund(db, order)
        else:
            apply_payment_holds(order)
            if (status in ("failed", "canceled") and order.status == "refund_pending"
                    and order.figure_review_status == "rejected"):
                order.refund_status = "failed"
                order.refund_error = f"Stripe refund {status}; resolve in Stripe Dashboard, then sync again."
                notify_order(db, order, "refund_delayed", order.figure_review_reason)
        db.commit()


def _handle_dispute_event(db: Session, event_type: str, resource: dict) -> None:
    charge_id = _extract_id(resource.get("charge"))
    pi_id = _extract_id(resource.get("payment_intent"))
    meta = resource.get("metadata") or {}
    status = str(resource.get("status") or "").lower()

    order_ids = _find_matching_order_ids(
        db, pi_id=pi_id, charge_id=charge_id, metadata_order_id=meta.get("order_id"),
    )
    if not order_ids:
        raise AwaitingOrder()

    for order_id in order_ids:
        order, user = _lock_order_and_optional_user(db, order_id, pi_id, charge_id)
        if not order:
            db.rollback()
            continue
        if pi_id and not order.stripe_payment_intent_id:
            order.stripe_payment_intent_id = pi_id
        if charge_id and not order.stripe_charge_id:
            order.stripe_charge_id = charge_id
        dispute_id = _extract_id(resource.get("id"))
        outcome = "won" if status in _DISPUTE_WON_STATUSES else "lost" if status == "lost" else "open"
        if (not dispute_id or order.status == "refunded"
                or not record_dispute(order, dispute_id, outcome)):
            db.rollback()
            continue
        if outcome == "lost":
            if order.order_type == "print":
                restore_unshipped_inventory(db, order)
            elif order.order_type == "subscription" and user:
                reverse_pro_cycles(db, user, order)
        elif outcome == "open":
            release_stock_hold(db, order)
        apply_payment_holds(order)
        db.commit()


def _current_digital_session(resource, *, closing=False):
    session_id = resource.get("id")
    metadata = resource["metadata"]
    if not valid_stripe_id(session_id):
        raise HTTPException(400, "Invalid digital checkout ID")
    # Stripe events are snapshots. Read current charge data before taking any locks.
    try:
        session = payment_utils.get_stripe_checkout_session_api(
            session_id, expand=["payment_intent.latest_charge"],
        )
    except (payment_utils.StripeNotConfiguredError, TimeoutError, RequestException) as exc:
        raise HTTPException(503, "Payment lookup unavailable") from exc
    if not isinstance(session, dict) or session.get("id") != session_id or session.get("mode") != "payment":
        raise HTTPException(409, "Checkout session mismatch")
    fresh_meta = session.get("metadata") or {}
    if any(fresh_meta.get(k) != metadata.get(k) for k in ("user_id", "kind", "purchase_id")):
        raise HTTPException(409, "Checkout metadata mismatch")
    if session.get("payment_status") != "paid":
        if closing:
            return session
        raise HTTPException(503, "Payment is not settled")
    intent_id, _ = fulfillment_charge(session)
    reference = resource.get("payment_intent")
    if isinstance(reference, dict):
        reference = reference.get("id")
    if reference != intent_id and not (closing and reference is None):
        raise HTTPException(409, "Payment intent mismatch")
    return session


def _record_paid_invoice(db, resource):
    """Link a post-payment invoice only. An invoice can never grant an entitlement."""
    metadata = resource.get("metadata") or {}
    purchase_id, kind = metadata.get("purchase_id"), metadata.get("kind")
    if not purchase_id or kind not in ("credits", "pro_pass", "pro_upgrade"):
        return
    purchase = db.get(models.DigitalCheckout, purchase_id)
    if not purchase or purchase.product.get("invoice_requested") != "true" or purchase.product.get("kind") != kind:
        raise HTTPException(409, "Invoice purchase mismatch")
    session_id, product, owner = purchase.stripe_checkout_session_id, purchase.product, purchase.user_id
    if not session_id or purchase.state != "fulfilled":
        raise AwaitingOrder()
    db.commit()
    try:
        session = payment_utils.get_stripe_checkout_session_api(
            session_id, expand=["payment_intent.latest_charge", "invoice"],
        )
    except (payment_utils.StripeNotConfiguredError, TimeoutError, RequestException) as exc:
        raise HTTPException(503, "Invoice lookup unavailable") from exc
    invoice = session.get("invoice")
    if not isinstance(invoice, dict):
        raise HTTPException(503, "Invoice details unavailable")
    invoice_id = requested_invoice_id(session)
    if (session.get("id") != session_id or session.get("mode") != "payment"
            or session.get("payment_status") != "paid" or not invoice_id or invoice_id != resource.get("id")
            or any((session.get("metadata") or {}).get(k) != v for k, v in product.items())):
        raise HTTPException(409, "Invoice does not belong to this checkout")
    amounts = digital_amounts(session)
    intent_id, charge = fulfillment_charge(session)
    if not verified_paid_invoice(session, amounts):
        raise HTTPException(409, "Invoice amount or state mismatch")
    order = db.query(models.Order).filter_by(stripe_checkout_session_id=session_id).with_for_update().one_or_none()
    if not order:
        raise AwaitingOrder()
    if (order.user_id != owner or order.order_type != ("credits" if kind == "credits" else "subscription")
            or order.stripe_invoice_id not in (None, invoice_id) or _order_cents(order) != amounts.total
            or order.stripe_payment_intent_id != intent_id or order.stripe_charge_id != charge["id"]
            or order.stripe_tax_cents != amounts.tax or order.stripe_tax_behavior != amounts.behavior):
        raise HTTPException(409, "Invoice order mismatch")
    order.stripe_invoice_id = invoice_id
    order.stripe_invoice_paid_cents = amounts.total
    # Committed with the event's final outcome.


def _process_stripe_webhook(body: bytes, headers: dict, db: Session):
    from payment_utils import verify_stripe_webhook_signature

    if not settings.STRIPE_WEBHOOK_SECRET.strip():
        raise HTTPException(status_code=400, detail="Stripe webhook secret is not configured")

    if not verify_stripe_webhook_signature(headers, body, settings.STRIPE_WEBHOOK_SECRET.strip()):
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid webhook JSON payload")

    if (not isinstance(payload, dict) or not isinstance(payload.get("type"), str)
            or len(payload["type"]) > 100 or not isinstance(payload.get("data", {}), dict)):
        raise HTTPException(400, "Invalid webhook event")
    resource = payload.get("data", {}).get("object", {})
    if not isinstance(resource, dict) or not isinstance(resource.get("metadata") or {}, dict):
        raise HTTPException(400, "Invalid webhook resource")
    return handle_delivery(db, payload, resource, _dispatch_event)


def _dispatch_event(db, event_type, resource):
    closing = event_type in {"checkout.session.async_payment_failed", "checkout.session.expired"}
    if closing or event_type in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}:
        mode = resource.get("mode")
        metadata = resource.get("metadata") or {}
        session_id = resource.get("id")

        kind = metadata.get("kind")
        if mode == "payment" and kind in ("credits", "pro_pass", "pro_upgrade"):
            if not closing and resource.get("payment_status") != "paid":
                return {"status": "success"}
            if not closing:
                observe_paid_checkout(db, resource)
            session = _current_digital_session(resource, closing=closing)
            if closing:
                observe_paid_checkout(db, session)
            if session.get("payment_status") != "paid":
                close_unpaid_checkout(db, session)
                return {"status": "success"}
            try:
                if kind == "credits":
                    fulfill_stripe_credit_session(db, session)
                else:
                    fulfill_stripe_pro_session(db, session, is_webhook=True)
            except ReviewRecorded as outcome:
                return {"status": outcome.state}
            return {"status": "success"}

        if not closing and mode == "payment" and (metadata.get("kind") == "order" or metadata.get("order_id")):
            if resource.get("payment_status") != "paid":
                return {"status": "success"}
            order_id = metadata.get("order_id") or resource.get("client_reference_id")
            if not order_id or not session_id:
                raise HTTPException(status_code=400, detail="Order identifiers missing in checkout session")
            from routers.order import complete_order_payment

            order = lock_order(db, str(order_id))
            complete_order_payment(db, order, str(session_id))
            return {"status": "success"}

    elif event_type == "invoice.paid":
        _record_paid_invoice(db, resource)
    elif event_type == "charge.refunded":
        _handle_charge_refunded(db, resource)
    elif event_type in {"refund.created", "refund.updated", "refund.failed", "charge.refund.updated"}:
        _handle_refund_updated(db, resource)
    elif event_type in {"charge.dispute.created", "charge.dispute.updated", "charge.dispute.closed"}:
        _handle_dispute_event(db, event_type, resource)

    return {"status": "success"}
