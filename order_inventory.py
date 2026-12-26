"""Inventory holds are durable before capture and consumed exactly once.

Callers lock the order before entering these helpers. An uncertain payment
confirmation keeps its hold until Stripe reconciliation; it must never expire blindly.
"""
from collections import Counter
from datetime import datetime, timedelta, timezone
import logging

from fastapi import HTTPException
from requests import RequestException
import models
from payment_utils import StripeNotConfiguredError, expire_stripe_checkout_session_api, get_stripe_checkout_session_api
import schemas

logger = logging.getLogger(__name__)


def lock_order(db, order_id, user_id=None):
    query = db.query(models.Order).filter(models.Order.id == order_id)
    if user_id is not None:
        query = query.filter(models.Order.user_id == user_id)
    order = query.with_for_update().populate_existing().first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


def quantities(db, order):
    return Counter(item.model_type for item in db.query(models.OrderItem).filter_by(order_id=order.id))


def snapshot_address(db, order):
    if order.address_snapshot is None and order.address_id:
        address = db.query(models.ShippingAddress).filter_by(id=order.address_id, user_id=order.user_id).with_for_update().first()
        if not address:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "invalid_shipping_address",
                    "message": "Shipping address is no longer available",
                },
            )
        order.address_snapshot = schemas.ShippingAddressResponse.model_validate(address).model_dump(mode="json")


class InsufficientStock(HTTPException):
    """Only inventory shortages may become paid backorders."""


def reserve_inventory(db, order, *, refresh_hold: bool = False):
    snapshot_address(db, order)
    if order.order_type != "print":
        return
    if order.inventory_reserved:
        if refresh_hold and not order.capture_started:
            order.inventory_reserved_until = datetime.now(timezone.utc) + timedelta(minutes=30)
            db.flush()
        return
    # Atomic conditional updates also protect SQLite tests; PostgreSQL locks
    # the stock rows. A savepoint rolls back ALL holds if any model sells out.
    with db.begin_nested():
        for model_type, count in sorted(quantities(db, order).items()):
            changed = db.query(models.ModelSalesLimit).filter(
                models.ModelSalesLimit.model_type == model_type,
                models.ModelSalesLimit.order_type == "print",
                models.ModelSalesLimit.stock >= count,
            ).update({models.ModelSalesLimit.stock: models.ModelSalesLimit.stock - count}, synchronize_session=False)
            if changed != 1:
                raise InsufficientStock(
                    status_code=409,
                    detail={
                        "code": "insufficient_stock",
                        "message": f"Insufficient stock for {model_type}",
                        "model_type": model_type,
                    },
                )
        order.inventory_reserved = True
        order.inventory_reserved_until = datetime.now(timezone.utc) + timedelta(minutes=30)
        db.flush()


def release_inventory(db, order):
    if order.capture_started:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "payment_pending",
                "message": "Payment is being reconciled; order cannot be changed yet",
            },
        )
    release_stock_hold(db, order)


def release_stock_hold(db, order):
    """Release a cart hold after a verified payment reversal or an allowed edit."""
    order.checkout_attempt_id = None
    if order.order_type == "print" and order.inventory_reserved:
        for model_type, count in sorted(quantities(db, order).items()):
            db.query(models.ModelSalesLimit).filter_by(model_type=model_type, order_type="print").update(
                {models.ModelSalesLimit.stock: models.ModelSalesLimit.stock + count}, synchronize_session=False
            )
        order.inventory_reserved = False
        order.inventory_reserved_until = None


def restore_unshipped_inventory(db, order):
    """A reversal releases a hold or an allocation, never shipped goods."""
    release_stock_hold(db, order)
    if (order.inventory_consumed and order.status not in ("shipping", "completed")
            and order.goods_status not in ("shipping", "completed")):
        for model_type, count in sorted(quantities(db, order).items()):
            db.query(models.ModelSalesLimit).filter_by(model_type=model_type, order_type="print").update(
                {models.ModelSalesLimit.stock: models.ModelSalesLimit.stock + count}, synchronize_session=False
            )
        order.inventory_consumed = False


def checkout_closed_unpaid(session):
    if session.get("payment_status") != "unpaid":
        return False
    if session.get("status") == "expired":
        return True
    # With delayed payment methods, a completed Checkout can still be processing.
    intent = session.get("payment_intent")
    return session.get("status") == "complete" and isinstance(intent, dict) and intent.get("status") in (
        "canceled", "requires_payment_method",
    )


class CheckoutAlreadyPaid(HTTPException):
    def __init__(self, session):
        super().__init__(409, "Checkout already paid. Refresh the order before trying again.")
        self.session = session


def expire_order_checkout(order):
    """Caller holds the order lock. Only detach a session Stripe can no longer charge."""
    session_id = order.stripe_checkout_session_id
    if not session_id:
        return
    try:
        session = expire_stripe_checkout_session_api(session_id)
    except (RequestException, TimeoutError, StripeNotConfiguredError):
        # An already expired session, a competing payment, or a lost response.
        try:
            session = get_stripe_checkout_session_api(session_id, expand=["payment_intent.latest_charge"])
        except (RequestException, TimeoutError, StripeNotConfiguredError) as exc:
            raise HTTPException(503, "Could not verify checkout expiration") from exc
    if session.get("id") == session_id and session.get("payment_status") == "paid":
        raise CheckoutAlreadyPaid(session)
    if session.get("id") != session_id or not checkout_closed_unpaid(session):
        raise HTTPException(409, "Checkout could not be closed. Refresh the order before trying again.")
    order.stripe_checkout_session_id = None


def expire_inventory_holds(db):
    now = datetime.now(timezone.utc)
    ids = [row.id for row in db.query(models.Order.id).filter(
        models.Order.status == "pending_payment",
        models.Order.inventory_reserved == True,
        models.Order.capture_started == False,
        models.Order.inventory_reserved_until <= now,
    )]
    db.commit()
    for order_id in ids:
        try:
            order = lock_order(db, order_id)
            expires = order.inventory_reserved_until
            if expires and expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if order.status == "pending_payment" and not order.capture_started and expires and expires <= now:
                try:
                    expire_order_checkout(order)
                except HTTPException:
                    # Keep the binding and inventory for reconciliation or the next retry.
                    db.rollback()
                    continue
                release_inventory(db, order)
            db.commit()
        except HTTPException as exc:
            db.rollback()
            if exc.status_code != 404:
                logger.warning("Skipping expired hold cleanup for order %s (HTTP %s)", order_id, exc.status_code)
        except Exception:
            db.rollback()
            logger.exception("Failed expiring inventory hold for order %s", order_id)
