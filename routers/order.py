from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import literal
from sqlalchemy.orm import Session
from typing import List, Optional
from decimal import Decimal, InvalidOperation
import re
from database import get_db
import models
import schemas
import auth
import uuid
import datetime
from datetime import timezone
from config import settings
from s3_utils import s3_client
from payment_utils import (
    PAYPAL_WEBSITE_SHIPPING_REFERENCE,
    PAYPAL_WALLET_SHIPPING_REFERENCE,
    create_paypal_order_api,
    capture_paypal_order_api,
    get_paypal_order_api,
    get_paypal_subscription_api,
)
import backend_utils
import generation_priority
from credit_payments import (
    CREDIT_ORDER_PREFIX, PAYPAL_ORDER_ID, credit_purchase_logs, credit_purchase_order, verified_credit_order,
)
from order_stickers import sticker_snapshot
from paypal_shipping import paypal_address_snapshot
from shipping_address_rules import ADDRESS_FIELDS, ShippingAddressError, normalize_address, paypal_shipping_address, validate_address
from order_inventory import lock_order, reserve_inventory, release_inventory, expire_inventory_holds
from rate_limit import limiter, get_authenticated_or_remote_address
from creator_referrals import active_code, ensure_discounted_items_editable, public_offer, reprice_order, select_offer, set_order_offer

from figure_discounts import current_discount, discount_amount
from figure_shipping import model_shipping_fee

PAYPAL_CURRENCY_CODE = "USD"


def _paypal_shipping_address(order: models.Order) -> dict:
    """Validate the order snapshot before creating a PayPal checkout."""
    try:
        return paypal_shipping_address(order.address_snapshot)
    except ShippingAddressError as exc:
        if "recipient_name" in exc.fields:
            raise HTTPException(status_code=409, detail="This order needs a recipient name. Please recreate it using a complete shipping address.")
        raise HTTPException(status_code=409, detail=str(exc))


def _money(value) -> Decimal:
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid PayPal amount")


def _purchase_unit(payload: dict) -> dict:
    units = payload.get("purchase_units") or []
    if not units:
        raise HTTPException(status_code=400, detail="PayPal order is missing purchase units")
    return units[0]


def _capture_from_unit(unit: dict) -> dict | None:
    captures = (
        unit.get("payments", {})
        .get("captures", [])
    )
    return captures[0] if captures else None


def _payload_amount(unit: dict) -> dict:
    capture = _capture_from_unit(unit)
    if capture and capture.get("amount"):
        return capture["amount"]
    if unit.get("amount"):
        return unit["amount"]
    raise HTTPException(status_code=400, detail="PayPal order is missing amount")


def _validate_paypal_response_id(order: models.Order, payload: dict) -> None:
    if payload.get("id") is not None and payload["id"] != order.paypal_order_id:
        raise HTTPException(status_code=400, detail="Payment voucher mismatch")


def _validate_paypal_payload_for_order(order: models.Order, payload: dict) -> None:
    _validate_paypal_response_id(order, payload)
    unit = _purchase_unit(payload)
    custom_id = unit.get("custom_id")
    if custom_id != order.id:
        raise HTTPException(status_code=400, detail="PayPal order binding mismatch")

    amount = _payload_amount(unit)
    currency = amount.get("currency_code")
    if currency != PAYPAL_CURRENCY_CODE:
        raise HTTPException(status_code=400, detail="PayPal currency mismatch")

    if _money(amount.get("value")) != _money(order.total_price):
        raise HTTPException(status_code=400, detail="PayPal amount mismatch")


_PAYPAL_ID_RE = re.compile(r"^[A-Za-z0-9\-_]+$")


def _validate_paypal_id(value: str, label: str = "PayPal ID") -> str:
    """Ensure a PayPal identifier contains only safe characters."""
    if not value or not _PAYPAL_ID_RE.match(value):
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    return value


def _paypal_payload_is_completed(payload: dict) -> bool:
    if payload.get("status") == "COMPLETED":
        return True
    try:
        capture = _capture_from_unit(_purchase_unit(payload))
        return bool(capture and capture.get("status") == "COMPLETED")
    except HTTPException:
        return False


def confirm_paypal_payment(order: models.Order, paypal_order_id: Optional[str], *, verified_payload=None) -> dict:
    if not paypal_order_id:
        raise HTTPException(status_code=400, detail="PayPal order ID is required")
    _validate_paypal_id(paypal_order_id, "PayPal order ID")
    if not order.paypal_order_id:
        raise HTTPException(status_code=400, detail="PayPal order has not been created for this order")
    if paypal_order_id != order.paypal_order_id:
        raise HTTPException(status_code=400, detail="Payment voucher mismatch")

    paypal_order = verified_payload if verified_payload is not None else get_paypal_order_api(paypal_order_id)
    _validate_paypal_payload_for_order(order, paypal_order)
    status = paypal_order.get("status")

    if status == "COMPLETED":
        return paypal_order
    if status == "APPROVED":
        capture_data = capture_paypal_order_api(paypal_order_id)
        _validate_paypal_response_id(order, capture_data)
        units = capture_data.get("purchase_units") or []
        if not units or units[0].get("custom_id") is None:
            # Capture responses can omit purchase-unit metadata, or include
            # custom_id only on the capture. Read the saved PayPal order again
            # and fully verify its binding and amount before fulfillment.
            capture_data = get_paypal_order_api(paypal_order_id)
        _validate_paypal_payload_for_order(order, capture_data)
        if not _paypal_payload_is_completed(capture_data):
            raise HTTPException(status_code=400, detail="PayPal payment not completed")
        return capture_data

    raise HTTPException(status_code=400, detail=f"Incorrect PayPal order status: {status}")


def _paypal_plan_to_pro_level(plan_id: str) -> Optional[str]:
    if plan_id and plan_id == settings.PAYPAL_PRO_MAX_PLAN_ID:
        return "pro-max"
    if plan_id and plan_id == settings.PAYPAL_PRO_PLUS_PLAN_ID:
        return "pro-plus"
    return None


def _subscription_subscriber_email(subscription: dict) -> Optional[str]:
    subscriber = subscription.get("subscriber") or {}
    email = subscriber.get("email_address")
    return email.lower() if isinstance(email, str) and email else None


def _subscription_custom_id(subscription: dict) -> Optional[str]:
    custom_id = subscription.get("custom_id")
    return custom_id.strip() if isinstance(custom_id, str) and custom_id.strip() else None


def clone_skin_for_order(log_entry, order_id, item_id):
    if not log_entry or not log_entry.result:
        raise HTTPException(status_code=409, detail="Source skin image is unavailable")
    source_bucket = settings.AWS_BUCKET_NAME if log_entry.is_public else settings.AWS_PRIVATE_BUCKET_NAME
    source_key = log_entry.result
    # result typically is subpath or full file path key
    destination_key = f"orders/{order_id}/{item_id}.png"
    
    try:
        s3_client.copy_object(
            Bucket=settings.AWS_PRIVATE_BUCKET_NAME,
            CopySource={'Bucket': source_bucket, 'Key': source_key},
            Key=destination_key
        )
        return destination_key
    except Exception as e:
        print(f"Failed to copy skin for order: {e}")
        raise HTTPException(status_code=500, detail="Failed to save custom file")

def presign_order_items(items):
    from s3_utils import generate_presigned_url_get
    results = []
    for item in items:
        data = schemas.OrderItemResponse.model_validate(item)
        # Older sticker snapshots already have purchase-time visibility in the
        # independent source snapshot. Enrich the response without rewriting it
        # or consulting a source skin whose visibility may have changed.
        if data.sticker_snapshot and data.sticker_snapshot.source_is_public is None:
            source = item.source_snapshot
            if isinstance(source, dict) and isinstance(source.get("is_public"), bool):
                data.sticker_snapshot.source_is_public = source["is_public"]
        if data.skin_url:
            data.skin_url = generate_presigned_url_get(data.skin_url, bucket=settings.AWS_PRIVATE_BUCKET_NAME)
        results.append(data)
    return results


def order_response(db, order):
    data = schemas.OrderResponse.model_validate(order)
    data.creator_discount = public_offer(order.creator_snapshot)
    data.global_discount_amount = float(discount_amount(order.price, order.global_discount_bps))
    data.creator_discount_amount = float(_money(order.discount_amount) - _money(data.global_discount_amount))
    data.creator_code_locked = True
    data.address = schemas.ShippingAddressResponse.model_validate(order.address_snapshot) if order.address_snapshot else None
    data.items = presign_order_items(db.query(models.OrderItem).filter_by(order_id=order.id).all())
    # Legacy orders have no purchase-time specification. Return current catalog
    # data separately so clients never present it as an original order snapshot.
    missing = {item.model_type for item in data.items if item.kit_specifications_snapshot is None}
    if order.order_type == "print" and missing:
        catalog = {product.model_type: product.kit_specifications for product in db.query(models.ModelSalesLimit).filter(
            models.ModelSalesLimit.order_type == "print", models.ModelSalesLimit.model_type.in_(missing)
        )}
        for item in data.items:
            current = catalog.get(item.model_type)
            if item.kit_specifications_snapshot is None and current:
                item.kit_specifications_current = schemas.KitSpecifications.model_validate(current)
    return data


def _activate_order_benefits(order, db: Session, current_user):
    if order.order_type == "subscription":
        months = 1 # All subscriptions are now monthly
        item = db.query(models.OrderItem).filter(models.OrderItem.order_id == order.id).first()
        
        now = datetime.datetime.now(datetime.timezone.utc)
             
        if current_user.pro_expires_at:
             expires_at = current_user.pro_expires_at
             if expires_at.tzinfo is None:
                 expires_at = expires_at.replace(tzinfo=datetime.timezone.utc)
             
             if expires_at > now:
                  current_user.pro_expires_at = expires_at + datetime.timedelta(days=31 * months)
             else:
                  current_user.pro_expires_at = now + datetime.timedelta(days=31 * months)
        else:
             current_user.pro_expires_at = now + datetime.timedelta(days=31 * months)
             
        # Update pro_level
        if item and item.model_type == "pro-max":
            current_user.pro_level = "pro-max"
        else:
            current_user.pro_level = "pro-plus"
             
        generation_priority.grant_pro_priority(db, current_user)
    elif order.order_type == "print":
        order.figure_review_status = "pending"
        order.goods_status = "awaiting_review"

def complete_order_payment(db, order, paypal_order_id):
    """The caller holds the order lock. Repeated confirmation is a no-op."""
    if not paypal_order_id or paypal_order_id != order.paypal_order_id:
        raise HTTPException(status_code=400, detail="Payment voucher mismatch")
    _validate_paypal_id(paypal_order_id)
    if order.status in ("paid", "shipping", "completed"):
        return order
    if order.status != "pending_payment":
        raise HTTPException(status_code=400, detail="Order is not in pending payment status")

    payload = get_paypal_order_api(paypal_order_id)
    _validate_paypal_payload_for_order(order, payload)
    if payload.get("status") not in ("APPROVED", "COMPLETED"):
        raise HTTPException(status_code=400, detail="PayPal payment is not approved")
    if order.order_type == "print" and order.shipping_source == "paypal" and not (order.capture_started and order.address_snapshot):
        try:
            order.address_snapshot = paypal_address_snapshot(payload, order.id, order.user_id)
        except ShippingAddressError as exc:
            if payload.get("status") == "APPROVED" and not order.capture_started:
                # Keep the voucher so browser confirmation and background
                # reconciliation see the same validation result. A new checkout
                # replaces it only while capture has not started.
                raise HTTPException(status_code=409, detail={"code": "invalid_paypal_shipping_address", "fields": exc.fields})
            # A completed/uncertain payment must retain its voucher and stock
            # even if shipping data needs manual recovery. Expiry must never
            # replace it with a new checkout that could charge the buyer again.
            order.capture_started = True
            order.inventory_reserved_until = None
            db.commit()
            raise HTTPException(status_code=409, detail="PayPal shipping address requires review before fulfillment")
    backordered = False
    try:
        reserve_inventory(db, order)
    except HTTPException as exc:
        if payload.get("status") != "COMPLETED" or exc.status_code != 409:
            raise
        # Historical captures may predate holds. Record the received payment
        # for fulfillment review without making stock negative or charging again.
        backordered = True

    order.capture_started = True
    order.inventory_reserved_until = None
    order_id = order.id
    db.commit()  # Survives a timeout/crash after PayPal actually captures.
    order = lock_order(db, order_id)
    if order.status in ("paid", "shipping", "completed"):
        return order
    captured = confirm_paypal_payment(order, paypal_order_id, verified_payload=payload)
    capture = _capture_from_unit(_purchase_unit(captured))
    if capture:
        order.paypal_capture_id = capture.get("id")
    order.status = "paid"
    order.paid_at = datetime.datetime.now(timezone.utc)
    user = db.query(models.User).filter_by(id=order.user_id).with_for_update().first()
    _activate_order_benefits(order, db, user)
    if backordered:
        order.goods_status = "awaiting_stock"
    order.inventory_consumed = bool(order.inventory_reserved)
    order.inventory_reserved = False  # Hold is consumed, never released.
    db.commit()
    if order.order_type == "subscription":
        generation_priority.sync_after_payment(db, user.id)
    return order


def _repair_unhandled_orders(db=None):
    from database import SessionLocal
    should_close = db is None
    db = db if db is not None else SessionLocal()
    try:
        expire_inventory_holds(db)
        from sqlalchemy import or_
        cutoff = datetime.datetime.now(timezone.utc) - datetime.timedelta(days=3)
        ids = [row.id for row in db.query(models.Order.id).filter(
            models.Order.status == "pending_payment", models.Order.paypal_order_id.isnot(None),
            or_(models.Order.capture_started == True, models.Order.created_at >= cutoff),
        )]
        db.commit()
        for order_id in ids:
            try:
                order = lock_order(db, order_id)
                complete_order_payment(db, order, order.paypal_order_id)
            except Exception as exc:
                db.rollback()
                print(f"Payment reconciliation pending for {order_id}: {exc}")
    finally:
        if should_close:
            db.close()


async def repair_unhandled_orders(db=None):
    import asyncio
    await asyncio.to_thread(_repair_unhandled_orders, db)


async def start_order_reconciliation_job():
    import asyncio
    while True:
        await asyncio.sleep(60)
        await repair_unhandled_orders()
        from figure_orders import reconcile_figure_refunds
        await asyncio.to_thread(reconcile_figure_refunds)


router = APIRouter(prefix="/api/orders", tags=["order"])

@router.get("", response_model=schemas.PaginatedOrders)
def get_orders(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    include_credit_purchases: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """Get the current user's orders, optionally including cash credit purchases."""
    order = models.Order
    orders = db.query(order).filter(order.user_id == current_user.id)
    cash_orders = orders.filter(order.order_type.is_distinct_from("credits"))
    offset = (page - 1) * page_size
    if not include_credit_purchases:
        rows = cash_orders.order_by(order.created_at.desc(), order.id.desc()).offset(offset).limit(page_size)
        return backend_utils.paginate_response([order_response(db, row) for row in rows], cash_orders.count(), page, page_size)

    log = models.CreditLog
    purchases = credit_purchase_logs(db, current_user.id)
    entries = cash_orders.with_entities(order.id.label("id"), order.created_at.label("created_at"), literal(False).label("is_credit")).union_all(
        purchases.with_entities(log.id, log.created_at, literal(True))
    ).subquery()
    rows = db.query(entries).order_by(entries.c.created_at.desc(), entries.c.id.desc(), entries.c.is_credit).offset(offset).limit(page_size).all()
    order_ids = [row.id for row in rows if not row.is_credit]
    credit_ids = [row.id for row in rows if row.is_credit]
    order_rows = {row.id: row for row in cash_orders.filter(order.id.in_(order_ids))} if order_ids else {}
    credit_rows = {row.id: row for row in purchases.filter(log.id.in_(credit_ids))} if credit_ids else {}
    payments = {row.id: row for row in orders.filter(order.order_type == "credits", order.id.in_(credit_ids))} if credit_ids else {}
    items = [
        credit_purchase_order(credit_rows[row.id], payments.get(row.id)) if row.is_credit else order_response(db, order_rows[row.id])
        for row in rows if row.id in (credit_rows if row.is_credit else order_rows)
    ]
    return backend_utils.paginate_response(items, cash_orders.count() + purchases.count(), page, page_size)

@router.get("/model-stock", response_model=list[schemas.ModelStockResponse])
def get_model_stock(order_type: Optional[str] = None, db: Session = Depends(get_db)):
    """Get model stock status"""
    query = db.query(models.ModelSalesLimit)
    if order_type:
        query = query.filter(models.ModelSalesLimit.order_type == order_type)
    limits = query.all()
    result = []

    promotion = current_discount(db)
    for limit in limits:
        bps = promotion["discount_bps"] if limit.order_type == "print" else 0
        result.append({
            "global_discount_bps": bps,
            "global_discount_version": promotion["version"] if limit.order_type == "print" else 0,
            "discounted_price": float(_money(limit.price) - discount_amount(limit.price, bps)),
            "model_type": limit.model_type,
            "available": limit.stock > 0,
            "stock": max(0, limit.stock),
            "price": limit.price,
            "shipping_fee": model_shipping_fee(db, limit.order_type, limit.model_type),
            "kit_specifications": limit.kit_specifications,
        })
    return result

@router.post("", response_model=schemas.OrderResponse)
@limiter.limit(
    "10/minute; 100/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
def create_order(
    request: Request,
    req: schemas.OrderCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """Create new order (for direct links/Pro subscriptions)"""
    now = datetime.datetime.now(datetime.timezone.utc)
    today_start = datetime.datetime(now.year, now.month, now.day, tzinfo=datetime.timezone.utc)
    
    order_count = db.query(models.Order).filter(
        models.Order.user_id == current_user.id,
        models.Order.order_type.is_distinct_from("credits"),
        models.Order.created_at >= today_start
    ).count()
    
    if order_count >= 100:
        raise HTTPException(status_code=429, detail="Daily order limit reached (100 times)")

    if req.order_type == "subscription":
        if req.creator_code:
            raise HTTPException(400, "creator_print_only")
        if req.quantity != 1:
            raise HTTPException(status_code=400, detail="Subscriptions must be ordered individually")
        limit_cfg = db.query(models.ModelSalesLimit).filter(
            models.ModelSalesLimit.model_type == req.model_type,
            models.ModelSalesLimit.order_type == req.order_type
        ).first()
        if not limit_cfg:
             raise HTTPException(status_code=400, detail="Invalid subscription type")
        price = limit_cfg.price

        
        order = models.Order(
            user_id=current_user.id,
            address_id=None,
            order_type="subscription",
            status="pending_payment",
            price=price,
            shipping_fee=0.0,
            total_price=price
        )
        db.add(order)
        db.flush() # Generate order.id

        item = models.OrderItem(
            order_id=order.id,
            skin_url=None,
            model_type=req.model_type,
            price=price
        )
        db.add(item)
    else:
        # Direct link print order creation
        promotion = current_discount(db, req.global_discount_version)
        offer = select_offer(db, current_user.id, req.creator_code, req.creator_offer_version)
        address = None
        shipping_fields = None
        if req.shipping_source == "paypal":
            if req.address_id is not None:
                raise HTTPException(status_code=400, detail="PayPal shipping must not include an address-book ID")
        else:
            address = db.query(models.ShippingAddress).filter(
                models.ShippingAddress.id == req.address_id,
                models.ShippingAddress.user_id == current_user.id
            ).first()
            if not address:
                raise HTTPException(status_code=400, detail="Invalid shipping address or address does not belong to you")
            try:
                shipping_fields = validate_address({key: getattr(address, key) for key in ADDRESS_FIELDS})
            except ShippingAddressError as exc:
                raise HTTPException(status_code=409, detail=str(exc))

        items_to_create = []

        # Check stock from DB
        limit_cfg = db.query(models.ModelSalesLimit).filter(
            models.ModelSalesLimit.model_type == req.model_type,
            models.ModelSalesLimit.order_type == req.order_type
        ).first()
        if not limit_cfg:
            raise HTTPException(status_code=400, detail="Invalid model type")
        stock = limit_cfg.stock
        specifications = schemas.KitSpecifications.model_validate(limit_cfg.kit_specifications) if limit_cfg.kit_specifications else None
        if req.model_type == "Cute DIY Kit" and specifications is None:
            raise HTTPException(status_code=409, detail="Kit specifications are unavailable")

        if stock <= 0:
            raise HTTPException(status_code=400, detail="This model is sold out")

        if req.quantity > stock:
            raise HTTPException(status_code=400, detail="Insufficient stock for this quantity")

        if req.log_id:
            log_entry = db.query(models.GenerationLog).filter(
                models.GenerationLog.id == req.log_id,
                models.GenerationLog.is_deleted == False,
                models.GenerationLog.status == "success"
            ).with_for_update().populate_existing().first()
            if not log_entry:
                raise HTTPException(status_code=400, detail="Invalid model reference log")
            if not log_entry.is_public and log_entry.user_id != current_user.id:
                raise HTTPException(status_code=403, detail="Unauthorized to use this private model for ordering")
            if not log_entry.result:
                raise HTTPException(status_code=409, detail="Source skin image is unavailable")
            saved_sticker = sticker_snapshot(db, log_entry, req.model_type, req.sticker_language, specifications)
            publisher = db.query(models.User).filter_by(id=log_entry.user_id).first() if log_entry.user_id else None
            items_to_create.extend({
                "log_entry": log_entry,
                "model_type": req.model_type,
                "price": limit_cfg.price,
                "sticker_snapshot": saved_sticker,
                "publisher_name": publisher.username if publisher else None,
            } for _ in range(req.quantity))




        if not items_to_create:
            raise HTTPException(status_code=400, detail="Checkout queue is empty")

        shipping_fee = model_shipping_fee(db, req.order_type, req.model_type, req.expected_shipping_fee)

        # Address IDs survive edits. Merge only when the saved shipping fields
        # still match; default-address metadata does not affect fulfillment.
        # Direct purchases remain separate even when the buyer later adds
        # another item to their cart while the PayPal popup is still open.
        candidates = []
        if req.checkout_mode == "cart":
            candidates = db.query(models.Order).filter(
                models.Order.user_id == current_user.id,
                models.Order.address_id == req.address_id,
                models.Order.shipping_source == req.shipping_source,
                models.Order.checkout_mode == "cart",
                models.Order.status == "pending_payment",
                models.Order.order_type == "print",
                models.Order.capture_started == False,
            ).order_by(models.Order.created_at.asc(), models.Order.id.asc()).with_for_update().populate_existing().all()
        existing_order = next((candidate for candidate in candidates
                               if candidate.creator_snapshot == offer
                               and candidate.global_discount_bps == promotion["discount_bps"]
                               and candidate.global_discount_version == promotion["version"]
                               and _money(candidate.shipping_fee) == _money(shipping_fee)
                               and not ((offer or candidate.global_discount_bps) and candidate.paypal_order_id)
                               and ((req.shipping_source == "paypal" and candidate.address_snapshot is None)
                                    or (req.shipping_source == "address_book" and candidate.address_snapshot
                                        and normalize_address(candidate.address_snapshot) == shipping_fields))), None)

        if existing_order:
            current_count = db.query(models.OrderItem).filter(models.OrderItem.order_id == existing_order.id).count()
            if current_count + len(items_to_create) > 10:
                raise HTTPException(status_code=400, detail="Item limit for unpaid orders reached")
            model_count = db.query(models.OrderItem).filter(
                models.OrderItem.order_id == existing_order.id,
                models.OrderItem.model_type == req.model_type,
            ).count()
            available_for_order = stock + (model_count if existing_order.inventory_reserved else 0)
            if model_count + req.quantity > available_for_order:
                raise HTTPException(status_code=400, detail="Insufficient stock for this quantity")


        added_price = sum(item["price"] for item in items_to_create)


        if existing_order:
            order = existing_order
            release_inventory(db, order)
            order.price += added_price
            order.total_price = order.price + order.shipping_fee
            order.paypal_order_id = None
        else:
            order = models.Order(
                user_id=current_user.id,
                address_id=req.address_id,
                shipping_source=req.shipping_source,
                checkout_mode=req.checkout_mode,
                address_snapshot={
                    **schemas.ShippingAddressResponse.model_validate(address).model_dump(mode="json"),
                    **shipping_fields,
                } if address is not None else None,
                order_type="print",
                status="pending_payment", 
                price=added_price,
                shipping_fee=shipping_fee,
                total_price=added_price + shipping_fee,
                global_discount_bps=promotion["discount_bps"],
                global_discount_version=promotion["version"],
            )
            db.add(order)
            db.flush()


        created_items = []
        for it in items_to_create:
            item_id = models.generate_base58_id()
            skin_url = None
            if it["log_entry"]:
                skin_url = clone_skin_for_order(it["log_entry"], order.id, item_id)
            
            order_item = models.OrderItem(
                id=item_id,
                order_id=order.id,
                skin_url=skin_url,
                model_type=it["model_type"],
                price=it["price"],
                kit_specifications_snapshot=specifications.model_dump(mode="json") if specifications else None,
                sticker_snapshot=it["sticker_snapshot"],
                refer_log_id=it.get("log_entry").id if it.get("log_entry") else None,
                source_snapshot={
                    "skin_id": it["log_entry"].id, "name": it["log_entry"].name,
                    "publisher_id": it["log_entry"].user_id, "publisher_name": it["publisher_name"], "parent_id": it["log_entry"].parent,
                    "license": it["log_entry"].license, "public_license": it["log_entry"].public_license,
                    "is_public": it["log_entry"].is_public, "license_version": it["log_entry"].license_version,
                } if it.get("log_entry") else None
            )
            db.add(order_item)
            created_items.append(order_item)



        item = created_items[0] if created_items else None # Keep item reference for compatibility
        set_order_offer(order, offer)

    
    db.commit()
    db.refresh(order)
    return order_response(db, order)

class CreatorCodeUpdate(schemas.BaseModel):
    code: str = schemas.Field(max_length=32)
    expected_code: Optional[str] = schemas.Field(None, max_length=32)


@router.patch("/{id}/creator-code", response_model=schemas.OrderResponse)
def update_creator_code(id: str, req: CreatorCodeUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    order = lock_order(db, id, current_user.id)
    if not order:
        raise HTTPException(404, "Order not found")
    if order.order_type != "print":
        raise HTTPException(400, "creator_print_only")
    # Retain the endpoint for older clients; the offer is fixed at order creation.
    raise HTTPException(409, "creator_code_locked")


@router.get("/{id}", response_model=schemas.OrderResponse | schemas.CreditPurchaseOrder)
def get_order(
    id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """Get order details"""
    if id.startswith(CREDIT_ORDER_PREFIX):
        purchase, payment = _credit_purchase(db, current_user.id, id)
        return credit_purchase_order(purchase, payment)
    order = lock_order(db, id, current_user.id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order_response(db, order)


def _credit_purchase(db, user_id, order_id):
    if not order_id.startswith(CREDIT_ORDER_PREFIX):
        raise HTTPException(status_code=404, detail="Order not found")
    purchase = credit_purchase_logs(db, user_id).filter_by(id=order_id.removeprefix(CREDIT_ORDER_PREFIX)).first()
    if not purchase:
        raise HTTPException(status_code=404, detail="Order not found")
    payment = db.query(models.Order).filter_by(id=purchase.id, user_id=user_id, order_type="credits").first()
    return purchase, payment


@router.get("/{id}/credit-payment", response_model=schemas.CreditPurchaseOrder)
@limiter.limit("20/minute; 150/hour", key_func=get_authenticated_or_remote_address, override_defaults=False)
def get_credit_payment(
    request: Request,
    id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Read a historical credit capture when its cash amount was never stored."""
    purchase, payment = _credit_purchase(db, current_user.id, id)
    if not payment:
        paypal_order_id = credit_purchase_order(purchase).paypal_order_id
        if not PAYPAL_ORDER_ID.fullmatch(paypal_order_id):
            raise HTTPException(status_code=409, detail="Payment details are unavailable")
        try:
            payload = get_paypal_order_api(paypal_order_id)
        except Exception:
            raise HTTPException(status_code=503, detail="Unable to retrieve payment details")
        payment = verified_credit_order(payload, purchase)
        if not payment:
            raise HTTPException(status_code=409, detail="Payment details could not be verified")
    return credit_purchase_order(purchase, payment)

@router.put("/{id}/cancel", response_model=schemas.OrderResponse)
def cancel_order(
    id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """Cancel order"""
    order = lock_order(db, id, current_user.id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if order.status == "cancelled":
        return order

    if order.status not in ["pending_payment"]:
         raise HTTPException(status_code=400, detail="Current order status cannot be cancelled")

    release_inventory(db, order)
    order.status = "cancelled"
    db.commit()
    db.refresh(order)
    return order

@router.delete("/{id}")
def delete_order(
    id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """Delete cancelled order and S3 data"""
    order = lock_order(db, id, current_user.id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if order.status != "cancelled":
         raise HTTPException(status_code=400, detail="Only cancelled orders can be deleted")

    items = db.query(models.OrderItem).filter(models.OrderItem.order_id == id).all()
    
    for item in items:
        if item.skin_url:
            try:
                # skin_url typically is orders/xxx/yyy.png
                s3_client.delete_object(
                    Bucket=settings.AWS_PRIVATE_BUCKET_NAME,
                    Key=item.skin_url
                )
            except Exception as e:
                print(f"Failed to delete S3 file {item.skin_url}: {e}")
                # We can choose to continue or abort. Let's continue to delete as much as possible,
                # but maybe we should let database delete happen.
                
        db.delete(item)

    db.delete(order)
    db.commit()
    return {"status": "success", "message": f"Order deleted"}

@router.post("/{id}/pay", response_model=schemas.OrderResponse)
@limiter.limit(
    "5/minute; 30/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
def pay_order(
    request: Request,
    id: str,
    req: schemas.PayRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """Confirm PayPal payment for an order."""
    if not backend_utils.is_payment_enabled():
        raise HTTPException(status_code=503, detail="Payment service is under maintenance")

    order = lock_order(db, id, current_user.id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    try:
        order = complete_order_payment(db, order, req.paypal_order_id)
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="Payment confirmation pending; retry without creating another order")
    return order_response(db, order)

@router.delete("/items/{item_id}")
def delete_order_item(
    item_id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """Remove an item from an unpaid order"""
    item = db.query(models.OrderItem).filter(models.OrderItem.id == item_id).first()
    if not item:
         raise HTTPException(status_code=404, detail="Order item not found")
         
    order = lock_order(db, item.order_id, current_user.id)
    if not order:
         raise HTTPException(status_code=404, detail="Order not found or unauthorized access")
         
    if order.status != "pending_payment":
         raise HTTPException(status_code=400, detail="Items can only be deleted from pending payment orders")

    if order.creator_snapshot or order.global_discount_bps:
        ensure_discounted_items_editable(order)
         
    release_inventory(db, order)

    # Deduct amount, clamped to zero
    order.price = max(0.0, order.price - item.price)
    reprice_order(order)
    order.paypal_order_id = None
    
    if item.skin_url:
        try:
            s3_client.delete_object(
                Bucket=settings.AWS_PRIVATE_BUCKET_NAME,
                Key=item.skin_url
            )
        except Exception as e:
            print(f"Failed to delete S3 file {item.skin_url}: {e}")
            
    db.delete(item)
    db.flush() # Flush session state to get correct remaining items count
    
    remaining_count = db.query(models.OrderItem).filter(models.OrderItem.order_id == order.id).count()
    if remaining_count == 0:
        # If no items left, cancel the order
        order.status = "cancelled"
        order.shipping_fee = 0.0
        reprice_order(order)
        
    db.commit()
    return {"status": "success", "message": "Item deleted"}

@router.post("/{id}/create-paypal-order")
@limiter.limit(
    "5/minute; 30/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
def create_paypal_order(
    request: Request,
    id: str,
    req: Optional[schemas.OrderCheckoutRequest] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """Create PayPal order"""
    if not backend_utils.is_payment_enabled():
        raise HTTPException(status_code=503, detail="Payment service is under maintenance")

    order = lock_order(db, id, current_user.id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    
    if order.status != "pending_payment":
        raise HTTPException(status_code=400, detail="Order is not in pending payment status")
        
    if order.capture_started:
        if req is not None and order.paypal_order_id:
            # The popup client must resume confirmation of this voucher, never
            # create a second payment after a timeout with an unknown outcome.
            return {"id": order.paypal_order_id, "status": "CAPTURE_PENDING"}
        raise HTTPException(status_code=409, detail="Payment confirmation is pending")
    try:
        if order.creator_code and not order.paypal_order_id:
            active_code(db, order.creator_code)
        reserve_inventory(db, order)
        # Print orders also inspect SDK-created vouchers to replace old,
        # unapproved checkouts that still let the buyer choose another address.
        if order.paypal_order_id and req is None and order.order_type != "print":
            db.commit()
            return {"id": order.paypal_order_id}
        paypal_order = get_paypal_order_api(order.paypal_order_id) if order.paypal_order_id else None
        if paypal_order and order.order_type == "print" and order.shipping_source == "paypal" and paypal_order.get("status") == "APPROVED":
            _validate_paypal_payload_for_order(order, paypal_order)
            try:
                paypal_address_snapshot(paypal_order, order.id, order.user_id)
            except ShippingAddressError:
                # Reopen the PayPal address chooser after a rejected address.
                # capture_started is guarded above; completed payments stay bound.
                paypal_order = None
        if paypal_order and order.order_type == "print" and paypal_order.get("status") in ("CREATED", "PAYER_ACTION_REQUIRED"):
            if order.shipping_source != "paypal":
                _paypal_shipping_address(order)
            units = paypal_order.get("purchase_units") or []
            reference = PAYPAL_WALLET_SHIPPING_REFERENCE if order.shipping_source == "paypal" else PAYPAL_WEBSITE_SHIPPING_REFERENCE
            shipping_matches = len(units) == 1 and units[0].get("reference_id") == reference
            if not shipping_matches:
                # Reuse the inventory hold. Approved/completed payments must
                # keep their original voucher so they can be reconciled safely.
                paypal_order = None
        if paypal_order is None:
            checkout_options = {"return_url": str(req.return_url), "cancel_url": str(req.return_url)} if req else {}
            if order.order_type == "print":
                if order.shipping_source == "paypal":
                    checkout_options["use_paypal_shipping"] = True
                else:
                    checkout_options["shipping_address"] = _paypal_shipping_address(order)
                    checkout_options["shipping_name"] = order.address_snapshot["recipient_name"].strip()
            paypal_order = create_paypal_order_api(order.total_price, order.id, **checkout_options)
            order.paypal_order_id = paypal_order["id"]
        db.commit()
        if req is None:
            return {"id": order.paypal_order_id}
        approval_url = next((link.get("href") for link in paypal_order.get("links", [])
                             if link.get("rel") in ("approve", "payer-action") and link.get("href")), None)
        # Older SDK-created vouchers may omit their approval link. Keep the
        # checkout host consistent with the configured PayPal environment.
        host = "www.sandbox.paypal.com" if "sandbox" in settings.PAYPAL_API_BASE else "www.paypal.com"
        return {
            "id": order.paypal_order_id,
            "status": paypal_order.get("status"),
            "approval_url": approval_url or f"https://{host}/checkoutnow?token={order.paypal_order_id}",
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        print(f"Error creating PayPal order: {e}")
        raise HTTPException(status_code=500, detail="Failed to create payment order")



@router.get("/paypal/config")
def get_paypal_config():
    """Get PayPal Client ID and Plan IDs"""
    return {
        "client_id": settings.PAYPAL_CLIENT_ID,
        "pro_plus_plan_id": settings.PAYPAL_PRO_PLUS_PLAN_ID,
        "pro_max_plan_id": settings.PAYPAL_PRO_MAX_PLAN_ID,
        "payment_enabled": backend_utils.is_payment_enabled()
    }

@router.get("/payment/status")
def get_payment_status():
    """Get live payment maintenance status"""
    return {
        "payment_enabled": backend_utils.is_payment_enabled()
    }

@router.post("/subscription/create")
@limiter.limit(
    "5/minute; 30/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
def create_subscription(
    request: Request,
    req: schemas.SubscriptionCreateRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """Create a new subscription or revise an existing subscription (for upgrades)"""
    if not backend_utils.is_payment_enabled():
        raise HTTPException(status_code=503, detail="Payment service is under maintenance")

    if req.tier not in ("pro_plus", "pro_max"):
        raise HTTPException(status_code=400, detail="Invalid subscription tier")
        
    plan_id = settings.PAYPAL_PRO_MAX_PLAN_ID if req.tier == "pro_max" else settings.PAYPAL_PRO_PLUS_PLAN_ID
    
    from subscription_lifecycle import create_checkout
    try:
        return create_checkout(db, current_user.id, plan_id, req.return_url)
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="Subscription checkout could not be verified; retry shortly")



@router.post("/subscription/activate")
@limiter.limit(
    "5/minute; 30/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
def activate_subscription(
    request: Request,
    req: schemas.PayRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """Activate subscription after PayPal approval"""
    if not req.paypal_order_id:
        raise HTTPException(status_code=400, detail="Subscription ID required")

    from subscription_lifecycle import lock_user
    current_user = lock_user(db, current_user.id)
    sub_id = req.paypal_order_id # We reuse paypal_order_id field for subscription ID in PayRequest
    _validate_paypal_id(sub_id, "Subscription ID")
    
    try:
        existing_owner = db.query(models.User).filter(
            models.User.paypal_subscription_id == sub_id,
            models.User.id != current_user.id,
        ).first()
        if existing_owner:
            raise HTTPException(status_code=403, detail="Subscription is already linked to another user")

        sub_data = get_paypal_subscription_api(sub_id)
        status = sub_data.get("status")
        
        if status in ("APPROVAL_PENDING", "APPROVED"):
            raise HTTPException(status_code=409, detail=f"Subscription status is {status}; retry shortly")
        if status != "ACTIVE":
            raise HTTPException(status_code=400, detail=f"Subscription status is {status}")

        actual_plan_id = sub_data.get("plan_id")
        pro_level = _paypal_plan_to_pro_level(actual_plan_id)
        if not pro_level:
            raise HTTPException(status_code=400, detail="Subscription plan is not supported")

        subscription_custom_id = _subscription_custom_id(sub_data)
        if subscription_custom_id:
            if subscription_custom_id != current_user.id:
                raise HTTPException(status_code=403, detail="Subscription does not belong to current user")
        elif current_user.paypal_subscription_id != sub_id:
            subscriber_email = _subscription_subscriber_email(sub_data)
            if not subscriber_email:
                raise HTTPException(status_code=400, detail="Subscription subscriber email is missing")
            if subscriber_email != current_user.email.lower():
                raise HTTPException(status_code=403, detail="Subscription does not belong to current user")

        from subscription_lifecycle import remember, select_contract, utc
        contract = remember(db, current_user, sub_id, sub_data)
        if not select_contract(db, current_user, contract, explicit=True):
            db.commit()
            raise HTTPException(status_code=409, detail="This subscription was cancelled; refresh your account")

        from subscription_billing import paid_cycle
        try:
            paid_at, expires_at = paid_cycle(sub_data)
        except HTTPException:
            # ACTIVE can precede PayPal's first successful payment. Preserve
            # the verified owner binding so its later webhook can find the
            # account, without awarding credits or extending Pro yet.
            db.commit()
            raise
        # Reconfirming the same tier must preserve any later expiry, including gifts.
        if (
            current_user.pro_level != pro_level
            or not current_user.pro_expires_at
            or expires_at > utc(current_user.pro_expires_at)
        ):
            current_user.pro_expires_at = expires_at

        current_user.pro_level = pro_level
        
        # Award monthly credits immediately
        backend_utils.award_subscription_credits(db, current_user, pro_level, sub_id, is_webhook=False, paid_at=paid_at)
        generation_priority.grant_pro_priority(db, current_user)
                 
        db.commit()
        db.refresh(current_user)
        generation_priority.sync_after_payment(db, current_user.id)
        return {"status": "success", "subscription_id": sub_id}
        
    except HTTPException:
        raise
    except Exception as e:
        print(f"Failed to activate subscription: {e}")
        raise HTTPException(status_code=500, detail="Failed to verify subscription")
