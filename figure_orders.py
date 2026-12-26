"""Figure fulfillment and Stripe refund state. Every mutation holds the order row lock."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import re
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from credit_balance import lock_balance
from figure_discounts import money
import models
from order_inventory import lock_order, restore_unshipped_inventory
from payment_review import apply_payment_holds
from payment_utils import (
    create_stripe_refund_api,
    get_stripe_charge_items_api,
    get_stripe_checkout_session_api,
    get_stripe_payment_intent_api,
    get_stripe_refund_api,
)

logger = logging.getLogger(__name__)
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


def settle_figure_refund(db, order: models.Order, refund_id: str | None = None) -> None:
    """Settle a verified full refund once, whether observed by webhook or sync."""
    if refund_id:
        order.stripe_refund_id = refund_id
    if order.status == "refunded":
        return
    restore_unshipped_inventory(db, order)
    if order.goods_status not in ("shipping", "completed", "rejected"):
        order.goods_status = "refunded"
    order.status = "refunded"
    order.refund_status = "completed"
    order.refund_error = None
    if getattr(order, "payment_method", "usd") == "credits":
        refund_order_credits(db, order, reason=f"Figure Order Refunded: {order.id}")
    notify_order(db, order, "refunded", order.figure_review_reason)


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
        settle_figure_refund(db, order, refund_id)
    elif status in ("pending", "requires_action"):
        order.refund_status = "pending"
    else:
        order.refund_status = "failed"
        order.refund_error = f"Stripe refund {status}; resolve in Stripe Dashboard, then sync again."
        notify_order(db, order, "refund_delayed", order.figure_review_reason)


def _reconcile_charge_refunds(db, order: models.Order, charge_id: str | None) -> bool:
    """List all refunds on the charge, ignore failed/canceled ones, and settle once succeeded total matches."""
    cid = _validate_stripe_id(charge_id, "Stripe charge ID")
    listing = get_stripe_charge_items_api(cid, "refunds")
    if not isinstance(listing, dict) or listing.get("has_more") is not False or not isinstance(listing.get("data"), list):
        raise ValueError("Truncated refund history requires manual reconciliation")

    expected_cents = _order_cents(order)
    history: dict[str, dict] = {}
    succeeded_total = 0
    pending_total = 0
    succeeded_ids: list[str] = []
    pending_ids: list[str] = []

    for item in listing["data"]:
        if not isinstance(item, dict):
            raise ValueError("Invalid Stripe refund record")
        refund_id = _validate_stripe_id(item.get("id"), "Stripe refund ID")
        if refund_id in history:
            raise ValueError("Duplicate Stripe refund ID in refund listing")

        item_charge = item.get("charge")
        if isinstance(item_charge, dict):
            item_charge = item_charge.get("id")
        if item_charge is not None and item_charge != cid:
            raise ValueError("Refund charge does not match the order")

        item_pi = item.get("payment_intent")
        if isinstance(item_pi, dict):
            item_pi = item_pi.get("id")
        if item_pi and order.stripe_payment_intent_id and item_pi != order.stripe_payment_intent_id:
            raise ValueError("Refund payment intent does not match the order")

        currency = str(item.get("currency") or "").lower()
        if currency != "usd":
            raise ValueError("Refund currency does not match the order")
        raw_amount = item.get("amount")
        if type(raw_amount) is not int or raw_amount <= 0:
            raise ValueError("Invalid Stripe refund amount")

        status = str(item.get("status") or "").lower()
        history[refund_id] = {"status": status, "amount": raw_amount}
        if status == "succeeded":
            succeeded_total += raw_amount
            succeeded_ids.append(refund_id)
        elif status in ("pending", "requires_action"):
            pending_total += raw_amount
            pending_ids.append(refund_id)
        elif status in ("failed", "canceled"):
            continue
        else:
            raise ValueError("Unknown Stripe refund status")

    if succeeded_total + pending_total > expected_cents:
        raise ValueError("Refunds exceed order total; manual reconciliation required")

    # A Dashboard refund is read-only. Never use the rejection path to create a
    # replacement. Do not drop a pending hold based on a stale/incomplete listing.
    external = order.figure_review_status != "rejected"
    if external:
        state = dict(order.payment_review_state or {})
        known = state.get("refunds", {})
        if not history or (order.stripe_refund_id and order.stripe_refund_id not in history):
            raise ValueError("Known refund missing from Stripe history; sync again.")
        for key, previous in known.items():
            if key not in history or (previous["status"] in ("succeeded", "failed", "canceled")
                                      and previous["status"] != history[key]["status"]):
                raise ValueError("Stripe refund history changed; sync again.")
        state["refunds"] = history
        if succeeded_total and succeeded_total < expected_cents:
            state["partial_refund"] = True
        order.payment_review_state = state

    if succeeded_total == expected_cents and pending_total == 0 and succeeded_ids:
        settle_figure_refund(db, order, succeeded_ids[-1])
        return True

    if external:
        if pending_ids:
            order.stripe_refund_id = pending_ids[0]
        apply_payment_holds(order)
        return True

    if pending_total > 0:
        order.refund_status = "pending"
        order.refund_error = None
        if len(pending_ids) == 1 and succeeded_total == 0:
            order.stripe_refund_id = pending_ids[0]
        return True

    if succeeded_total > 0:
        raise ValueError(
            f"Partial refund recorded ({succeeded_total}/{expected_cents} cents); resolve remaining refund in Stripe Dashboard, then sync again."
        )

    return False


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


def can_sync_external_refund(order: models.Order) -> bool:
    return (order.order_type == "print" and order.figure_review_status != "rejected"
            and _order_cents(order) > 0 and (
                order.status in ("refund_pending", "partially_refunded")
                or (order.status in ("shipping", "completed")
                    and order.refund_status in ("pending", "failed", "manual_review"))
            ))


def process_refund(db, order_id):
    order = lock_order(db, order_id)
    external = can_sync_external_refund(order)
    if not external and (order.order_type != "print" or order.figure_review_status != "rejected"
                         or order.status != "refund_pending"):
        return order
    now = datetime.now(timezone.utc)
    order.refund_checked_at = now
    if getattr(order, "payment_method", "usd") == "credits" and _order_cents(order) == 0:
        settle_figure_refund(db, order)
        db.commit()
        return order
    try:
        if external:
            if not order.stripe_charge_id:
                _resolve_payment_intent_for_order(order)
            _reconcile_charge_refunds(db, order, order.stripe_charge_id)
        elif order.refund_status in ("failed", "canceled", "manual_review"):
            _resolve_payment_intent_for_order(order)
            if not _reconcile_charge_refunds(db, order, order.stripe_charge_id):
                order.refund_error = (
                    "No active or succeeded replacement refund found in Stripe; resolve in Stripe Dashboard, then sync again."
                )
        elif order.stripe_refund_id:
            _apply_refund(db, order, get_stripe_refund_api(_validate_stripe_id(order.stripe_refund_id)))
        else:
            pi = _resolve_payment_intent_for_order(order)
            latest_charge = pi.get("latest_charge")
            refunds_obj = latest_charge.get("refunds") if isinstance(latest_charge, dict) else None
            existing_refunds = (refunds_obj.get("data") or []) if isinstance(refunds_obj, dict) else []
            has_more_inline = bool(refunds_obj.get("has_more")) if isinstance(refunds_obj, dict) else False
            if existing_refunds:
                if len(existing_refunds) == 1 and not has_more_inline:
                    existing = existing_refunds[0]
                    refund_obj = (
                        existing
                        if isinstance(existing, dict) and existing.get("status")
                        else get_stripe_refund_api(_validate_stripe_id(existing.get("id")))
                    )
                    _apply_refund(db, order, refund_obj)
                else:
                    if not _reconcile_charge_refunds(db, order, order.stripe_charge_id):
                        _manual(
                            order,
                            "Previous Stripe refund failed or was canceled; resolve in Stripe Dashboard, then sync again.",
                        )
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
        if order.refund_status not in ("failed", "canceled", "manual_review"):
            order.refund_status = "pending"
    db.commit()
    return order


def reconcile_figure_refunds():
    from database import SessionLocal

    with SessionLocal() as db:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
        try:
            ids = [
                row.id
                for row in db.query(models.Order.id)
                .filter(
                    models.Order.order_type == "print",
                    models.Order.status.in_(("refund_pending", "shipping", "completed")),
                    (models.Order.refund_status.in_(["queued", "pending"]))
                    | ((models.Order.figure_review_status.is_distinct_from("rejected"))
                       & (models.Order.refund_status == "failed")),
                    (models.Order.refund_checked_at.is_(None)) | (models.Order.refund_checked_at < cutoff),
                )
                .order_by(models.Order.refund_requested_at)
                .limit(20)
            ]
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Failed to query pending figure refunds")
            return
        for order_id in ids:
            try:
                process_refund(db, order_id)
            except Exception:
                db.rollback()
                logger.exception("Failed to reconcile figure refund for order %s", order_id)
