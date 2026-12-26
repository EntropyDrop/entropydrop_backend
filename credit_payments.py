"""Cash payment data and Stripe Checkout verification for CreditLog purchase entries."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re

from fastapi import HTTPException

from account_deletion import ensure_user_writable
from credit_balance import lock_balance
from digital_checkout import lock_purchase, mark_fulfilled
import models
import schemas


CREDIT_ORDER_PREFIX = "credit:"
STRIPE_CREDIT_SOURCE = "Stripe: "
STRIPE_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{4,120}")


def credit_purchase_logs(db, user_id):
    return db.query(models.CreditLog).filter(
        models.CreditLog.user_id == user_id,
        models.CreditLog.action == "purchase",
        models.CreditLog.amount > 0,
        models.CreditLog.source.startswith(STRIPE_CREDIT_SOURCE),
    )


def credit_purchase_order(log, payment=None):
    return schemas.CreditPurchaseOrder(
        id=f"{CREDIT_ORDER_PREFIX}{log.id}",
        status=payment.status if payment else "paid",
        credits=log.amount,
        created_at=log.created_at,
        paid_at=payment.paid_at if payment else None,
        total_price=payment.total_price if payment else None,
        stripe_checkout_session_id=log.source.removeprefix(STRIPE_CREDIT_SOURCE),
        stripe_payment_intent_id=payment.stripe_payment_intent_id if payment else None,
    )


def _extract_payment_intent(session_payload: dict) -> tuple[str | None, dict | None]:
    pi = session_payload.get("payment_intent")
    if isinstance(pi, dict):
        return pi.get("id"), pi
    if isinstance(pi, str) and pi:
        return pi, None
    return None, None


def _session_refund_status(session_payload: dict) -> str:
    _, pi_obj = _extract_payment_intent(session_payload)
    if isinstance(pi_obj, dict):
        latest_charge = pi_obj.get("latest_charge")
        if isinstance(latest_charge, dict):
            amount = int(latest_charge.get("amount") or 0)
            refunded = int(latest_charge.get("amount_refunded") or 0)
            if amount > 0 and refunded >= amount:
                return "refunded"
            if refunded > 0:
                return "partially_refunded"
    return "paid"


def verified_credit_order(session_payload: dict, log: models.CreditLog) -> models.Order | None:
    """Verify actual captured Stripe Checkout Session amount against a CreditLog."""
    stripe_session_id = log.source.removeprefix(STRIPE_CREDIT_SOURCE)
    if session_payload.get("id") != stripe_session_id:
        return None
    if session_payload.get("mode") != "payment":
        return None
    if session_payload.get("payment_status") != "paid":
        return None

    metadata = session_payload.get("metadata") or {}
    if metadata.get("kind") != "credits":
        return None
    if metadata.get("user_id") != log.user_id or metadata.get("credits") != str(log.amount):
        return None

    currency = str(session_payload.get("currency") or "").lower()
    raw_cents = session_payload.get("amount_total")
    try:
        cents = int(raw_cents)
        if currency != "usd" or cents <= 0:
            return None
        if metadata.get("amount_cents") and int(metadata["amount_cents"]) != cents:
            return None
        value = (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"))
    except (TypeError, ValueError, InvalidOperation):
        return None

    pi_id, pi_obj = _extract_payment_intent(session_payload)
    charge_id = None
    if isinstance(pi_obj, dict):
        latest_charge = pi_obj.get("latest_charge")
        if isinstance(latest_charge, dict):
            charge_id = latest_charge.get("id")
        elif isinstance(latest_charge, str) and latest_charge:
            charge_id = latest_charge
    paid_ts = None
    if isinstance(pi_obj, dict) and pi_obj.get("created"):
        paid_ts = pi_obj.get("created")
    elif session_payload.get("created"):
        paid_ts = session_payload.get("created")

    paid_at = None
    if paid_ts is not None:
        try:
            paid_at = datetime.fromtimestamp(int(paid_ts), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            paid_at = None

    status = _session_refund_status(session_payload)
    return models.Order(
        id=log.id,
        user_id=log.user_id,
        order_type="credits",
        status=status,
        price=float(value),
        total_price=float(value),
        shipping_fee=0.0,
        created_at=log.created_at,
        paid_at=paid_at or datetime.now(timezone.utc),
        stripe_checkout_session_id=stripe_session_id,
        stripe_payment_intent_id=pi_id,
        stripe_charge_id=charge_id,
    )


def fulfill_stripe_credit_session(
    db,
    session_payload: dict,
    *,
    expected_user_id: str | None = None,
    dispute_cleared: bool = False,
) -> dict:
    """Idempotently award credits for a paid Stripe Checkout Session."""
    session_id = str(session_payload.get("id") or "").strip()
    if not STRIPE_SESSION_ID.fullmatch(session_id):
        raise HTTPException(status_code=400, detail="Invalid Stripe checkout session ID")

    metadata = session_payload.get("metadata") or {}
    if session_payload.get("mode") != "payment" or metadata.get("kind") != "credits":
        raise HTTPException(status_code=400, detail="Invalid payment details for credit purchase")

    owner_id = str(metadata.get("user_id") or "").strip()
    if not owner_id:
        raise HTTPException(status_code=400, detail="Missing user ID in payment metadata")

    if expected_user_id is not None and owner_id != expected_user_id:
        raise HTTPException(status_code=403, detail="Payment does not belong to this user")

    try:
        credits_to_award = int(metadata.get("credits") or 0)
        expected_cents = int(metadata.get("amount_cents") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid credit metadata in payment session")

    if credits_to_award <= 0 or expected_cents <= 0:
        raise HTTPException(status_code=400, detail="Invalid credit amount in payment session")

    if session_payload.get("payment_status") != "paid":
        raise HTTPException(status_code=400, detail="Payment not completed")

    currency = str(session_payload.get("currency") or "").lower()
    amount_total = session_payload.get("amount_total")
    try:
        actual_cents = int(amount_total)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid payment amount")

    if currency != "usd" or actual_cents != expected_cents:
        raise HTTPException(status_code=400, detail="Stripe payment amount or currency mismatch")

    user = db.query(models.User).filter_by(id=owner_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    lock_balance(db, user, allow_frozen=True)
    purchase = lock_purchase(db, session_payload, dispute_cleared=dispute_cleared)
    if not user.is_deletion_frozen:
        customer_id = session_payload.get("customer")
        if isinstance(customer_id, dict):
            customer_id = customer_id.get("id")
        if isinstance(customer_id, str) and customer_id and not user.stripe_customer_id:
            conflict = db.query(models.User.id).filter(
                models.User.stripe_customer_id == customer_id,
                models.User.id != user.id,
            ).first()
            if not conflict:
                user.stripe_customer_id = customer_id

    existing = (
        db.query(models.CreditLog)
        .filter(
            models.CreditLog.user_id == user.id,
            models.CreditLog.action == "purchase",
            models.CreditLog.source == f"{STRIPE_CREDIT_SOURCE}{session_id}",
        )
        .first()
    )
    if existing:
        mark_fulfilled(purchase)
        db.commit()
        return {
            "credits_awarded": existing.amount,
            "new_balance": user.credits,
            "duplicate": True,
        }

    ensure_user_writable(user)
    user.credits = (user.credits or 0) + credits_to_award
    log = models.CreditLog(
        user_id=user.id,
        amount=credits_to_award,
        action="purchase",
        source=f"{STRIPE_CREDIT_SOURCE}{session_id}",
        idempotency_key=f"stripe_credit:{session_id}",
    )
    db.add(log)
    db.flush()
    payment = verified_credit_order(session_payload, log)
    if not payment:
        raise HTTPException(400, "Credit payment could not be verified")
    db.add(payment)
    mark_fulfilled(purchase)
    db.commit()
    db.refresh(user)
    return {
        "credits_awarded": credits_to_award,
        "new_balance": user.credits,
    }
