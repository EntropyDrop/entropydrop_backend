"""Cash payment data for CreditLog purchase entries."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re

import models
import schemas


CREDIT_ORDER_PREFIX = "credit:"
PAYPAL_CREDIT_SOURCE = "PayPal: "
PAYPAL_ORDER_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
CAPTURE_STATUSES = {"COMPLETED": "paid", "REFUNDED": "refunded", "PARTIALLY_REFUNDED": "partially_refunded"}


def credit_purchase_logs(db, user_id):
    return db.query(models.CreditLog).filter(
        models.CreditLog.user_id == user_id,
        models.CreditLog.action == "purchase",
        models.CreditLog.amount > 0,
        models.CreditLog.source.startswith(PAYPAL_CREDIT_SOURCE),
    )


def credit_purchase_order(log, payment=None):
    return schemas.CreditPurchaseOrder(
        id=f"{CREDIT_ORDER_PREFIX}{log.id}",
        status=payment.status if payment else "paid",
        credits=log.amount,
        created_at=log.created_at,
        paid_at=payment.paid_at if payment else None,
        total_price=payment.total_price if payment else None,
        paypal_order_id=log.source.removeprefix(PAYPAL_CREDIT_SOURCE),
        paypal_capture_id=payment.paypal_capture_id if payment else None,
    )


def verified_credit_order(payload, log):
    """Use the actual captured amount, which cannot be inferred from rounded credits."""
    paypal_order_id = log.source.removeprefix(PAYPAL_CREDIT_SOURCE)
    units = payload.get("purchase_units") or []
    if payload.get("id") != paypal_order_id or len(units) != 1:
        return None
    unit = units[0]
    custom_id = (unit.get("custom_id") or "").split(":")
    if custom_id[:3] != ["credit", log.user_id, str(log.amount)]:
        return None
    captures = (unit.get("payments") or {}).get("captures") or []
    if len(captures) != 1:
        return None
    capture = captures[0]
    status = CAPTURE_STATUSES.get(capture.get("status"))
    amount = capture.get("amount") or {}
    try:
        value = Decimal(amount.get("value", ""))
        if not status or amount.get("currency_code") != "USD" or not value.is_finite() or value <= 0:
            return None
    except (TypeError, InvalidOperation):
        return None

    paid_at = None
    if capture.get("create_time"):
        try:
            paid_at = datetime.fromisoformat(capture["create_time"].replace("Z", "+00:00"))
            paid_at = paid_at.replace(tzinfo=paid_at.tzinfo or timezone.utc)
        except (AttributeError, ValueError):
            pass

    # A CreditLog and its cash order share an ID so order history can join them
    # without a migration or exposing the credit ledger through the Orders API.
    return models.Order(
        id=log.id, user_id=log.user_id, order_type="credits", status=status,
        price=float(value), total_price=float(value), shipping_fee=0,
        created_at=log.created_at, paid_at=paid_at, paypal_order_id=paypal_order_id,
        paypal_capture_id=capture.get("id"),
    )
