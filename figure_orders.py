"""Figure fulfillment and Stripe refund state. Every mutation holds the order row lock."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from credit_balance import lock_balance
from figure_discounts import money
import models
from order_inventory import lock_order, quantities
from payment_utils import (
    create_stripe_refund_api,
    get_stripe_checkout_session_api,
    get_stripe_payment_intent_api,
    get_stripe_refund_api,
)

_STRIPE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,120}$")


def _validate_stripe_id(value: str | None, label: str = "Stripe ID") -> str:
    if not value or not _STRIPE_ID_RE.match(value):
        raise ValueError(f"Invalid {label}")
    return value


def _order_cents(order: models.Order) -> int:
    return int((money(order.total_price) * Decimal(100)).to_integral_value())


def notify_order(db, order, event, message=None):
    key = f"figure:{order.id}:{event}"
    if not db.query(models.ForumNotification.id).filter_by(event_key=key).first():
        db.add(
            models.ForumNotification(
                user_id=order.user_id,
                type=f"figure_{event}",
                order_id=order.id,
                message=message,
                event_key=key,
                is_read=False,
            )
        )


def refund_order_credits(db, order: models.Order, *, reason: str = "Figure Order Credit Refund") -> int:
    """Idempotently refund escrowed Credits for a figure redemption order."""
    credits = int(getattr(order, "credits_charged", 0) or 0)
    if credits <= 0 or getattr(order, "credits_refunded", False):
        return 0
    idem_key = f"figure_credit_refund:{order.id}"
    if db.query(models.CreditLog.id).filter_by(idempotency_key=idem_key).first():
        order.credits_refunded = True
        return 0
    user = db.query(models.User).filter_by(id=order.user_id).with_for_update().first()
    if not user:
        return 0
    lock_balance(db, user, allow_frozen=True)
    user.credits = int(user.credits or 0) + credits
    db.add(
        models.CreditLog(
            user_id=user.id,
            amount=credits,
            action="figure_redemption_refund",
            source=reason[:100],
            idempotency_key=idem_key,
        )
    )
    order.credits_refunded = True
    return credits


def _manual(order, message):
    order.refund_status = "manual_review"
    order.refund_error = message


def _apply_refund(db, order: models.Order, refund: dict):
    refund_id = _validate_stripe_id(refund.get("id"), "Stripe refund ID")
    currency = str(refund.get("currency") or "").lower()
    expected_cents = _order_cents(order)
    try:
        refund_cents = int(refund.get("amount"))
    except (TypeError, ValueError):
        raise ValueError("Invalid Stripe refund amount")
    if currency != "usd" or refund_cents != expected_cents:
        raise ValueError("Refund amount or currency does not match the order")
    if order.stripe_refund_id and order.stripe_refund_id != refund_id:
        raise ValueError("Refund ID mismatch")

    refund_pi = refund.get("payment_intent")
    if isinstance(refund_pi, dict):
        refund_pi = refund_pi.get("id")
    if refund_pi and order.stripe_payment_intent_id and refund_pi != order.stripe_payment_intent_id:
        raise ValueError("Refund payment intent does not match the order")

    status = str(refund.get("status") or "").lower()
    if status not in ("succeeded", "pending", "requires_action", "failed", "canceled"):
        raise ValueError("Unknown Stripe refund status")

    order.stripe_refund_id = refund_id
    order.refund_error = None
    if status == "succeeded":
        order.status = "refunded"
        order.refund_status = "completed"
        if order.inventory_consumed:
            for model_type, count in sorted(quantities(db, order).items()):
                db.query(models.ModelSalesLimit).filter_by(model_type=model_type, order_type="print").update(
                    {models.ModelSalesLimit.stock: models.ModelSalesLimit.stock + count},
                    synchronize_session=False,
                )
            order.inventory_consumed = False
        if getattr(order, "payment_method", "usd") == "credits":
            refund_order_credits(db, order, reason=f"Figure Order Refunded: {order.id}")
        notify_order(db, order, "refunded", order.figure_review_reason)
    elif status in ("pending", "requires_action"):
        order.refund_status = "pending"
    else:
        order.refund_status = "failed"
        order.refund_error = f"Stripe refund {status}; resolve in Stripe Dashboard, then sync again."
        notify_order(db, order, "refund_delayed", order.figure_review_reason)


def _resolve_payment_intent_for_order(order: models.Order) -> dict:
    expected_cents = _order_cents(order)
    if order.stripe_payment_intent_id:
        pi_id = _validate_stripe_id(order.stripe_payment_intent_id, "Stripe payment intent ID")
        pi = get_stripe_payment_intent_api(pi_id, expand=["latest_charge.refunds"])
    elif order.stripe_checkout_session_id:
        sess_id = _validate_stripe_id(order.stripe_checkout_session_id, "Stripe checkout session ID")
        session = get_stripe_checkout_session_api(sess_id, expand=["payment_intent.latest_charge.refunds"])
        if session.get("id") != sess_id:
            raise ValueError("Stripe checkout session mismatch")
        meta = session.get("metadata") or {}
        if meta.get("order_id") and meta["order_id"] != order.id:
            raise ValueError("Stripe checkout session order binding mismatch")
        pi_ref = session.get("payment_intent")
        if isinstance(pi_ref, dict):
            pi = pi_ref
        elif isinstance(pi_ref, str) and pi_ref:
            pi = get_stripe_payment_intent_api(
                _validate_stripe_id(pi_ref, "Stripe payment intent ID"),
                expand=["latest_charge.refunds"],
            )
        else:
            raise ValueError("Stripe checkout session has no payment intent")
    else:
        raise ValueError("Order has no Stripe payment reference")

    pi_id = _validate_stripe_id(pi.get("id"), "Stripe payment intent ID")
    if order.stripe_payment_intent_id and order.stripe_payment_intent_id != pi_id:
        raise ValueError("Payment intent ID mismatch")

    meta = pi.get("metadata") or {}
    if meta.get("order_id") and meta["order_id"] != order.id:
        raise ValueError("Stripe payment intent order binding mismatch")
    if str(pi.get("currency") or "").lower() != "usd":
        raise ValueError("Stripe payment intent currency mismatch")

    received = pi.get("amount_received") if pi.get("amount_received") is not None else pi.get("amount")
    try:
        received_cents = int(received)
    except (TypeError, ValueError):
        raise ValueError("Invalid Stripe payment intent amount")
    if received_cents != expected_cents:
        raise ValueError("Stripe payment intent amount mismatch")

    order.stripe_payment_intent_id = pi_id
    latest_charge = pi.get("latest_charge")
    if isinstance(latest_charge, dict) and latest_charge.get("id"):
        order.stripe_charge_id = latest_charge["id"]
    elif isinstance(latest_charge, str) and latest_charge:
        order.stripe_charge_id = latest_charge
    return pi


def process_refund(db, order_id):
    order = lock_order(db, order_id)
    if order.order_type != "print" or order.figure_review_status != "rejected" or order.status != "refund_pending":
        return order
    now = datetime.now(timezone.utc)
    order.refund_checked_at = now
    if getattr(order, "payment_method", "usd") == "credits" and _order_cents(order) == 0:
        order.status = "refunded"
        order.refund_status = "completed"
        order.refund_error = None
        if order.inventory_consumed:
            for model_type, count in sorted(quantities(db, order).items()):
                db.query(models.ModelSalesLimit).filter_by(model_type=model_type, order_type="print").update(
                    {models.ModelSalesLimit.stock: models.ModelSalesLimit.stock + count},
                    synchronize_session=False,
                )
            order.inventory_consumed = False
        refund_order_credits(db, order, reason=f"Figure Order Refunded: {order.id}")
        notify_order(db, order, "refunded", order.figure_review_reason)
        db.commit()
        return order
    try:
        if order.stripe_refund_id:
            _apply_refund(db, order, get_stripe_refund_api(_validate_stripe_id(order.stripe_refund_id)))
        else:
            pi = _resolve_payment_intent_for_order(order)
            latest_charge = pi.get("latest_charge")
            existing_refunds = []
            if isinstance(latest_charge, dict):
                existing_refunds = ((latest_charge.get("refunds") or {}).get("data")) or []
            if existing_refunds:
                if len(existing_refunds) != 1:
                    raise ValueError("Multiple refunds require manual reconciliation")
                existing = existing_refunds[0]
                refund_obj = (
                    existing
                    if isinstance(existing, dict) and existing.get("status")
                    else get_stripe_refund_api(_validate_stripe_id(existing.get("id")))
                )
                _apply_refund(db, order, refund_obj)
            elif pi.get("status") != "succeeded":
                raise ValueError("Payment intent is not refundable; check Stripe Dashboard before proceeding")
            else:
                started = order.refund_requested_at
                if started and started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
                if not started or now - started > timedelta(hours=6):
                    _manual(
                        order,
                        "Refund result is unconfirmed. Check Stripe Dashboard; sync only until the existing refund is located.",
                    )
                else:
                    request_id = str(uuid5(NAMESPACE_URL, f"entropydrop:figure-refund:{order.id}"))
                    refund = create_stripe_refund_api(
                        payment_intent_id=order.stripe_payment_intent_id,
                        amount_cents=_order_cents(order),
                        idempotency_key=request_id,
                        metadata={"order_id": order.id},
                    )
                    _apply_refund(db, order, refund)
    except (ValueError, HTTPException) as exc:
        _manual(order, str(getattr(exc, "detail", exc))[:500])
    except Exception:
        order.refund_error = "Stripe confirmation unavailable. Sync to check the existing refund."
        if order.refund_status not in ("failed", "manual_review"):
            order.refund_status = "pending"
    db.commit()
    return order


def reconcile_figure_refunds():
    from database import SessionLocal

    with SessionLocal() as db:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
        ids = [
            row.id
            for row in db.query(models.Order.id)
            .filter(
                models.Order.order_type == "print",
                models.Order.status == "refund_pending",
                models.Order.refund_status.in_(["queued", "pending"]),
                (models.Order.refund_checked_at.is_(None)) | (models.Order.refund_checked_at < cutoff),
            )
            .order_by(models.Order.refund_requested_at)
            .limit(20)
        ]
        db.commit()
        for order_id in ids:
            try:
                process_refund(db, order_id)
            except Exception:
                db.rollback()
