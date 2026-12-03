"""Stripe subscription billing cycle verification and invoice ledger helpers."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException

from config import settings
import models
import payment_utils


def stripe_price_to_pro_level(price_id: str | None) -> str | None:
    if price_id and settings.STRIPE_PRO_MAX_PRICE_ID and price_id == settings.STRIPE_PRO_MAX_PRICE_ID:
        return "pro-max"
    if price_id and settings.STRIPE_PRO_PLUS_PRICE_ID and price_id == settings.STRIPE_PRO_PLUS_PRICE_ID:
        return "pro-plus"
    return None


def extract_subscription_price_id(subscription: dict) -> tuple[str | None, str | None]:
    items = ((subscription.get("items") or {}).get("data")) or []
    if items and isinstance(items[0], dict):
        first_item = items[0]
        item_id = first_item.get("id")
        price = first_item.get("price")
        if isinstance(price, dict) and price.get("id"):
            return str(price["id"]), item_id
        if isinstance(price, str) and price:
            return price, item_id
        plan = first_item.get("plan")
        if isinstance(plan, dict) and plan.get("id"):
            return str(plan["id"]), item_id
    plan = subscription.get("plan")
    if isinstance(plan, dict) and plan.get("id"):
        return str(plan["id"]), None
    if isinstance(subscription.get("price_id"), str):
        return subscription["price_id"], None
    return None, None


def _subscription_period_bounds(subscription: dict, invoice: dict) -> tuple[int | None, int | None]:
    start_ts = subscription.get("current_period_start")
    end_ts = subscription.get("current_period_end")

    items = ((subscription.get("items") or {}).get("data")) or []
    if items and isinstance(items[0], dict):
        start_ts = start_ts or items[0].get("current_period_start")
        end_ts = end_ts or items[0].get("current_period_end")

    lines = ((invoice.get("lines") or {}).get("data")) or []
    if lines and isinstance(lines[0], dict):
        period = lines[0].get("period") or {}
        start_ts = start_ts or period.get("start")
        end_ts = end_ts or period.get("end")

    return start_ts, end_ts


def paid_cycle(subscription: dict, *, invoice: dict | None = None) -> tuple[datetime, datetime, str, float, str | None]:
    """Verify paid Stripe invoice and return (paid_at, expires_at, invoice_id, amount_usd, payment_intent_id)."""
    inv = invoice if invoice is not None else subscription.get("latest_invoice")
    if isinstance(inv, str) and inv:
        try:
            inv = payment_utils.get_stripe_invoice_api(inv)
        except Exception:
            inv = None

    if not isinstance(inv, dict):
        raise HTTPException(
            status_code=409,
            detail="Subscription payment is not yet verified; retry after payment completes",
        )

    try:
        invoice_id = str(inv["id"]).strip()
        if not invoice_id or inv.get("status") != "paid":
            raise ValueError("Invoice is not paid")
        if str(inv.get("currency") or "").lower() != "usd":
            raise ValueError("Invoice currency must be USD")
        amount_cents = int(inv.get("amount_paid") or 0)
        if amount_cents <= 0:
            raise ValueError("Invoice paid amount must be positive")
        amount_usd = float((Decimal(amount_cents) / Decimal(100)).quantize(Decimal("0.01")))

        start_ts, end_ts = _subscription_period_bounds(subscription, inv)
        paid_ts = ((inv.get("status_transitions") or {}).get("paid_at")) or inv.get("created") or start_ts
        if paid_ts is None:
            raise ValueError("Missing invoice paid timestamp")
        paid_at = datetime.fromtimestamp(int(paid_ts), tz=timezone.utc)
        if paid_at > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise ValueError("Future payment timestamp")

        end = (
            datetime.fromtimestamp(int(end_ts), tz=timezone.utc)
            if end_ts is not None
            else paid_at + timedelta(days=31)
        )
        if end <= paid_at:
            end = paid_at + timedelta(days=31)
    except (KeyError, TypeError, ValueError, InvalidOperation, OSError):
        raise HTTPException(
            status_code=409,
            detail="Subscription payment is not yet verified; retry after payment completes",
        )

    pi = inv.get("payment_intent")
    if isinstance(pi, dict):
        pi_id = pi.get("id")
    elif isinstance(pi, str) and pi:
        pi_id = pi
    else:
        pi_id = None

    return paid_at, end + timedelta(days=3), invoice_id, amount_usd, pi_id


def record_subscription_invoice_order(
    db,
    user: models.User,
    pro_level: str,
    *,
    invoice_id: str,
    payment_intent_id: str | None,
    amount_usd: float,
    paid_at: datetime,
) -> tuple[models.Order, bool]:
    existing = (
        db.query(models.Order)
        .filter(models.Order.stripe_checkout_session_id == invoice_id)
        .first()
    )
    if existing:
        if payment_intent_id and not existing.stripe_payment_intent_id:
            existing.stripe_payment_intent_id = payment_intent_id
        return existing, False

    order = models.Order(
        user_id=user.id,
        order_type="subscription",
        status="paid",
        price=amount_usd,
        shipping_fee=0.0,
        total_price=amount_usd,
        paid_at=paid_at,
        stripe_checkout_session_id=invoice_id,
        stripe_payment_intent_id=payment_intent_id,
        goods_status=None,
        address_id=None,
    )
    db.add(order)
    db.flush()
    db.add(
        models.OrderItem(
            order_id=order.id,
            model_type=pro_level,
            price=amount_usd,
            skin_url=None,
            refer_log_id=None,
        )
    )
    return order, True
