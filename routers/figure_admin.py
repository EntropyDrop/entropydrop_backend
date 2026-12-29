"""Administrator-only human review and physical figure fulfillment."""
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

import auth
from config import settings
from database import get_db
from figure_discounts import money, reprice_order
from figure_orders import can_sync_external_refund, notify_order, process_refund
import models
from order_inventory import expire_order_checkout, lock_order, quantities, release_inventory, reserve_inventory
from order_stickers import visible_publisher_snapshot
from payment_utils import update_stripe_payment_intent_shipping_api
from routers.order import order_response, presign_order_items
import schemas
from shipping_address_rules import ShippingAddressError, stripe_shipping_address, validate_address

router = APIRouter(
    prefix="/api/figure/orders",
    tags=["figure-admin"],
    dependencies=[Depends(auth.get_current_admin)],
)


class ReviewRequest(BaseModel):
    decision: Literal["approve", "reject"]
    reason: str = Field("", max_length=2000)
    model_config = ConfigDict(extra="forbid")


class FulfillmentRequest(BaseModel):
    stage: Literal["printing", "shipping", "completed"]
    shipping_carrier: Optional[str] = Field(None, max_length=100)
    tracking_number: Optional[str] = Field(None, max_length=200)
    model_config = ConfigDict(extra="forbid")


class CartItemPrice(BaseModel):
    id: str = Field(min_length=1, max_length=16)
    price: Decimal = Field(gt=0, max_digits=8, decimal_places=2, allow_inf_nan=False)
    expected_price: Decimal = Field(ge=0, decimal_places=2, allow_inf_nan=False)
    model_config = ConfigDict(extra="forbid")


class CartPricesRequest(BaseModel):
    items: list[CartItemPrice] = Field(min_length=1)
    model_config = ConfigDict(extra="forbid")


def can_edit_cart_prices(order):
    return (
        order.order_type == "print" and order.checkout_mode == "cart" and order.status == "pending_payment"
        and order.payment_method == "usd" and not order.capture_started and not order.paid_at
    )


def figure_order(db, order_id):
    order = lock_order(db, order_id)
    if order.order_type != "print":
        raise HTTPException(404, "Figure order not found")
    return order


def require_shipping_address(order):
    try:
        validate_address(order.address_snapshot)
    except ShippingAddressError as exc:
        raise HTTPException(409, detail=exc.detail) from exc


def admin_response(db, order):
    data = order_response(db, order).model_dump(mode="json")
    data.update(
        can_edit_cart_prices=can_edit_cart_prices(order),
        inventory_consumed=order.inventory_consumed,
        figure_reviewed_by=order.figure_reviewed_by,
        refund_error=order.refund_error,
        stripe_refund_id=order.stripe_refund_id,
    )
    source_map = {item.id: item for item in db.query(models.OrderItem).filter_by(order_id=order.id)}
    for item in data["items"]:
        saved = source_map[item["id"]]
        item.update(
            refer_log_id=saved.refer_log_id,
            source_snapshot=visible_publisher_snapshot(db, saved.source_snapshot),
        )
        if not saved.source_snapshot and saved.refer_log_id:
            log = db.query(models.GenerationLog).filter_by(id=saved.refer_log_id).first()
            if log:
                item["source_current"] = dict(
                    skin_id=log.id,
                    name=log.name,
                    publisher_id=log.user_id,
                    parent_id=log.parent,
                    license=log.license,
                    public_license=log.public_license,
                    is_public=log.is_public,
                    license_version=log.license_version,
                )
    return data


@router.get("")
def list_orders(
    stage: Literal["review", "cart", "production", "shipping", "refunds", "all"] = "review",
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=50),
    order_id: Optional[str] = Query(None, max_length=16),
    cart_lookup: Optional[str] = Query(None, max_length=16),
    db: Session = Depends(get_db),
):
    query = db.query(models.Order).filter(models.Order.order_type == "print")
    if order_id:
        query = query.filter(models.Order.id == order_id)
    if stage == "review":
        query = query.filter(
            models.Order.status == "paid",
            (models.Order.figure_review_status == "pending") | models.Order.figure_review_status.is_(None)
            | ((models.Order.figure_review_status == "approved") & ~models.Order.inventory_consumed
               & (models.Order.goods_status == "preparing")),
        )
    elif stage == "cart":
        query = query.filter_by(status="pending_payment", checkout_mode="cart")
        if cart_lookup:
            query = query.filter((models.Order.id == cart_lookup) | (models.Order.user_id == cart_lookup))
    elif stage == "production":
        query = query.filter_by(status="paid", figure_review_status="approved", inventory_consumed=True)
    elif stage == "shipping":
        query = query.filter(models.Order.status == "shipping")
    elif stage == "refunds":
        query = query.filter(models.Order.status.in_(["refund_pending", "refunded", "partially_refunded", "disputed"]))
    total = query.count()
    order_by = (models.Order.created_at, models.Order.id)
    if stage == "cart":
        order_by = (models.Order.created_at.desc(), models.Order.id.desc())
    orders = (
        query.order_by(*order_by)
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {
        "items": [admin_response(db, order) for order in orders],
        "total": total,
        "page": page,
        "total_pages": max(1, (total + page_size - 1) // page_size),
    }


@router.patch("/{order_id}/item-prices")
def update_cart_prices(order_id: str, req: CartPricesRequest, db: Session = Depends(get_db)):
    order = figure_order(db, order_id)
    if not can_edit_cart_prices(order):
        raise HTTPException(409, "Only unpaid USD figure carts can be repriced")
    items = db.query(models.OrderItem).filter_by(order_id=order.id).populate_existing().all()
    updates = {entry.id: entry for entry in req.items}
    if len(updates) != len(req.items):
        raise HTTPException(422, "Duplicate cart item")
    if updates.keys() != {item.id for item in items} or any(
        money(item.price) != updates[item.id].expected_price for item in items
    ):
        raise HTTPException(409, "Cart items or prices have changed")
    if any(money(item.price) != updates[item.id].price for item in items):
        expire_order_checkout(order)
        release_inventory(db, order)
        for item in items:
            item.price = float(updates[item.id].price)
        order.price = float(sum(entry.price for entry in req.items))
        reprice_order(order)
        db.commit()
    return admin_response(db, order)


@router.post("/{order_id}/review")
def review_order(
    order_id: str,
    req: ReviewRequest,
    db: Session = Depends(get_db),
    admin: models.User = Depends(auth.get_current_admin),
):
    order = figure_order(db, order_id)
    target = "approved" if req.decision == "approve" else "rejected"
    reason = req.reason.strip()
    if target == "rejected" and not reason:
        raise HTTPException(422, "A rejection reason is required")
    # Pre-fix approvals could enter preparing without any allocation.
    unallocated = (
        order.status == "paid" and order.figure_review_status == "approved"
        and order.goods_status == "preparing" and not order.inventory_consumed
    )
    if order.figure_review_status == target and not unallocated:
        return admin_response(db, order)
    if order.status != "paid" or order.refund_status or (order.figure_review_status not in (None, "pending") and not unallocated):
        raise HTTPException(409, "Only paid orders awaiting review can be reviewed")
    if target == "approved":
        require_shipping_address(order)
    if target == "approved" and not order.inventory_consumed:
        if not quantities(db, order):
            raise HTTPException(409, "No order items to allocate")
        reserve_inventory(db, order)
        order.inventory_consumed = True
        order.inventory_reserved = False
        order.inventory_reserved_until = None
    order.figure_review_status = target
    order.figure_review_reason = reason or None
    order.figure_reviewed_by = admin.id
    order.figure_reviewed_at = datetime.now(timezone.utc)
    if target == "approved":
        order.goods_status = "preparing"
        if not unallocated:
            notify_order(db, order, "approved")
    else:
        order.goods_status = "rejected"
        order.status = "refund_pending"
        order.refund_status = "queued"
        order.refund_requested_at = datetime.now(timezone.utc)
        notify_order(db, order, "rejected", reason)
    db.commit()
    if target == "rejected":
        order = process_refund(db, order.id)
    return admin_response(db, order)


@router.post("/{order_id}/refund/sync")
def sync_refund(order_id: str, db: Session = Depends(get_db)):
    order = figure_order(db, order_id)
    if order.figure_review_status != "rejected" and not can_sync_external_refund(order):
        raise HTTPException(409, "No outstanding refund to sync")
    order = process_refund(db, order.id)
    return admin_response(db, order)


def _sync_tracking_to_stripe(order: models.Order) -> None:
    if not order.stripe_payment_intent_id:
        return
    try:
        shipping_payload = stripe_shipping_address(order.address_snapshot)
        shipping_payload["tracking_number"] = order.tracking_number
        if order.shipping_carrier:
            shipping_payload["carrier"] = order.shipping_carrier
        update_stripe_payment_intent_shipping_api(
            order.stripe_payment_intent_id,
            shipping=shipping_payload,
            metadata={
                "order_id": order.id,
                "shipping_carrier": order.shipping_carrier or "",
                "tracking_number": order.tracking_number or "",
            },
        )
    except Exception as exc:
        print(f"Warning: failed to sync tracking to Stripe PaymentIntent {order.stripe_payment_intent_id}: {exc}")


@router.post("/{order_id}/fulfillment")
def update_fulfillment(order_id: str, req: FulfillmentRequest, db: Session = Depends(get_db)):
    order = figure_order(db, order_id)
    if order.figure_review_status != "approved" or order.refund_status or order.status not in ("paid", "shipping", "completed"):
        raise HTTPException(409, "Human approval is required before production or shipment")
    if order.goods_status == req.stage:
        return admin_response(db, order)
    if req.stage in ("printing", "shipping"):
        require_shipping_address(order)
    sync_stripe_tracking = False
    if req.stage == "printing" and order.status == "paid" and order.goods_status == "preparing":
        if not order.inventory_consumed:
            raise HTTPException(409, "Inventory must be allocated before production")
        order.goods_status = "printing"
    elif req.stage == "shipping" and order.status == "paid" and order.goods_status == "printing":
        carrier = (req.shipping_carrier or "").strip() or None
        tracking = (req.tracking_number or "").strip()
        if not tracking:
            raise HTTPException(422, "A carrier and tracking number are required")
        order.shipping_carrier = carrier
        order.tracking_number = tracking
        order.goods_status = order.status = "shipping"
        shipped_label = f"{carrier} · {tracking}" if carrier else tracking
        notify_order(db, order, "shipped", shipped_label)
        sync_stripe_tracking = True
    elif req.stage == "completed" and order.status == "shipping":
        order.goods_status = order.status = "completed"
        notify_order(db, order, "completed")
    else:
        raise HTTPException(409, "Invalid fulfillment transition")
    db.commit()
    if sync_stripe_tracking:
        _sync_tracking_to_stripe(order)
    return admin_response(db, order)


@router.get("/{order_id}/items/{item_id}/production-source", response_model=schemas.OrderItemResponse)
def production_source(order_id: str, item_id: str, db: Session = Depends(get_db)):
    order = figure_order(db, order_id)
    if order.figure_review_status != "approved" or order.refund_status or order.status not in ("paid", "shipping", "completed"):
        raise HTTPException(409, "An approved paid order is required for production")
    if not order.inventory_consumed:
        raise HTTPException(409, "Inventory must be allocated before production")
    require_shipping_address(order)
    item = db.query(models.OrderItem).filter_by(id=item_id, order_id=order.id).first()
    if not item:
        raise HTTPException(404, "Order item not found")
    if item.model_type != "Cute DIY Kit":
        raise HTTPException(409, "This model is not supported by the figure generator")
    if not item.skin_url or not item.skin_url.startswith(f"orders/{order.id}/{item.id}."):
        raise HTTPException(409, "The saved order skin is unavailable")
    if not item.sticker_snapshot or item.sticker_snapshot.get("missing_fields"):
        raise HTTPException(409, "Sticker snapshot is incomplete; review historical order data")
    return presign_order_items(db, [item])[0]
