"""Global figure promotions and order repricing."""
from decimal import Decimal, ROUND_HALF_UP

from fastapi import HTTPException
import models


def money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def current_discount(db, expected_version=None):
    saved = db.query(models.FigureDiscount).filter_by(id=1).first()
    offer = {"discount_bps": saved.discount_bps, "version": saved.version} if saved else {"discount_bps": 0, "version": 0}
    if expected_version is not None and expected_version != offer["version"]:
        raise HTTPException(409, "figure_discount_changed")
    return offer


def discount_amount(subtotal, bps):
    return money(money(subtotal) * int(bps or 0) / 10000)


def reprice_order(order):
    shipping = money(order.shipping_fee or 0)
    if getattr(order, "payment_method", "usd") == "credits":
        order.price = 0.0
        order.discount_amount = 0.0
        order.total_price = float(shipping)
        return
    subtotal = money(order.price)
    disc = discount_amount(subtotal, order.global_discount_bps or 0)
    order.discount_amount = float(disc)
    order.total_price = float(max(Decimal("0.00"), subtotal - disc) + shipping)


def ensure_discounted_items_editable(order):
    if order.global_discount_bps and order.stripe_checkout_session_id:
        raise HTTPException(409, "Cancel this checkout to change items on a discounted order")
