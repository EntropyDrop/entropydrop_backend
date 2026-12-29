"""Order creation, Stripe Checkout confirmation, and Pro subscription endpoints."""
import datetime
from datetime import timezone
from decimal import Decimal, InvalidOperation
import logging
import re
from types import SimpleNamespace
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import literal
from sqlalchemy.orm import Session

from account_deletion import ensure_user_writable
import auth
import backend_utils
from config import settings
from credit_balance import lock_balance
from credit_payments import (
    CREDIT_ORDER_PREFIX,
    STRIPE_SESSION_ID,
    credit_purchase_logs,
    credit_purchase_order,
    verified_credit_order,
)
from database import get_db
from digital_payment_status import fulfillment_charge, verify_digital_payment
from figure_discounts import (
    current_discount,
    discount_amount,
    ensure_discounted_items_editable,
    money,
    reprice_order,
)
from figure_orders import refund_order_credits
from figure_shipping import model_shipping_fee
import generation_priority
import models
from order_inventory import (
    checkout_closed_unpaid,
    expire_inventory_holds,
    CheckoutAlreadyPaid,
    InsufficientStock,
    expire_order_checkout,
    lock_order,
    release_inventory,
    release_stock_hold,
    reserve_inventory,
    snapshot_address,
)
from order_stickers import sticker_snapshot, visible_publisher_snapshot
from payment_review import apply_payment_holds, observe_charge_refunds
from payment_utils import (
    StripeNotConfiguredError,
    append_checkout_return_params,
    create_stripe_checkout_session_api,
    expire_stripe_checkout_session_api,
    get_stripe_checkout_session_api,
)
from rate_limit import get_authenticated_or_remote_address, limiter
from s3_utils import s3_client
import schemas
from shipping_address_rules import (
    ADDRESS_FIELDS,
    ShippingAddressError,
    normalize_address,
    stripe_shipping_address,
    validate_address,
)
from subscription_billing import (
    compute_pro_upgrade_quote,
    create_pro_pass_checkout,
    fulfill_stripe_pro_session,
    pro_pass_catalog_response,
)

logger = logging.getLogger(__name__)

STRIPE_CURRENCY_CODE = "usd"
FIGURE_CREDITS_PER_ITEM = 300
FIGURE_CREDITS_REDEMPTION_ENABLED = False
_STRIPE_ID_RE = re.compile(r"^[A-Za-z0-9\-_]{3,120}$")
_TERMINAL_OR_SETTLED_ORDER_STATUSES = (
    "paid",
    "shipping",
    "completed",
    "refund_pending",
    "refunded",
    "partially_refunded",
    "disputed",
)


def _lock_writable_user(db: Session, user_id: str) -> models.User:
    user = db.query(models.User).filter_by(id=user_id).with_for_update().populate_existing().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    ensure_user_writable(user)
    return user


def _money(value) -> Decimal:
    try:
        return money(value)
    except (InvalidOperation, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid order amount")


def _order_cents(value) -> int:
    return int((_money(value) * Decimal(100)).to_integral_value())


def _validate_stripe_id(value: str | None, label: str = "Stripe ID") -> str:
    if not value or not _STRIPE_ID_RE.match(value):
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    return value


def _stripe_shipping_for_order(order: models.Order) -> dict:
    try:
        return stripe_shipping_address(order.address_snapshot)
    except ShippingAddressError as exc:
        if "recipient_name" in exc.fields:
            message = "This order needs a recipient name. Please recreate it using a complete US shipping address."
        elif exc.fields.get("country") == "country_unsupported":
            message = "Physical figure orders currently ship to United States (US) addresses only under DDP."
        else:
            message = str(exc)
        raise HTTPException(
            status_code=409,
            detail={
                "code": "invalid_shipping_address",
                "message": message,
                "fields": exc.fields,
            },
        )


def _validate_stripe_session_for_order(order: models.Order, payload: dict) -> None:
    if payload.get("id") is not None and payload["id"] != order.stripe_checkout_session_id:
        raise HTTPException(status_code=400, detail="Payment session mismatch")
    if payload.get("mode") != "payment":
        raise HTTPException(status_code=400, detail="Invalid Stripe checkout mode")

    metadata = payload.get("metadata") or {}
    bound_order_id = metadata.get("order_id") or payload.get("client_reference_id")
    if bound_order_id != order.id:
        raise HTTPException(status_code=400, detail="Stripe order binding mismatch")

    currency = str(payload.get("currency") or "").lower()
    if currency != STRIPE_CURRENCY_CODE:
        raise HTTPException(status_code=400, detail="Stripe currency mismatch")

    try:
        amount_total = int(payload.get("amount_total"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Stripe session is missing amount")

    if amount_total != _order_cents(order.total_price):
        raise HTTPException(status_code=400, detail="Stripe amount mismatch")


def _extract_session_payment_refs(payload: dict) -> tuple[str | None, str | None]:
    pi = payload.get("payment_intent")
    if isinstance(pi, dict):
        pi_id = pi.get("id")
        charge = pi.get("latest_charge")
        charge_id = charge.get("id") if isinstance(charge, dict) else (charge if isinstance(charge, str) else None)
        return pi_id, charge_id
    if isinstance(pi, str) and pi:
        return pi, None
    return None, None


def clone_skin_for_order(log_entry, order_id, item_id):
    if not log_entry or not log_entry.result:
        raise HTTPException(status_code=409, detail="Source skin image is unavailable")
    source_bucket = settings.AWS_BUCKET_NAME if log_entry.is_public else settings.AWS_PRIVATE_BUCKET_NAME
    source_key = log_entry.result
    destination_key = f"orders/{order_id}/{item_id}.png"

    try:
        s3_client.copy_object(
            Bucket=settings.AWS_PRIVATE_BUCKET_NAME,
            CopySource={"Bucket": source_bucket, "Key": source_key},
            Key=destination_key,
        )
        return destination_key
    except Exception as e:
        print(f"Failed to copy skin for order: {e}")
        raise HTTPException(status_code=500, detail="Failed to save custom file")


def presign_order_items(db, items):
    from s3_utils import generate_presigned_url_get

    results = []
    for item in items:
        data = schemas.OrderItemResponse.model_validate(item)
        if data.sticker_snapshot:
            snapshot = visible_publisher_snapshot(db, item.sticker_snapshot)
            data.sticker_snapshot.publisher_name = snapshot["publisher_name"]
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
    data.global_discount_amount = float(discount_amount(order.price, order.global_discount_bps))
    if isinstance(order.address_snapshot, dict):
        snap = {
            "id": order.address_id or "snapshot",
            "user_id": order.user_id,
            "is_default": False,
            **order.address_snapshot,
        }
        data.address = schemas.ShippingAddressResponse.model_validate(snap)
    else:
        data.address = None
    data.items = presign_order_items(db, db.query(models.OrderItem).filter_by(order_id=order.id).all())
    missing = {item.model_type for item in data.items if item.kit_specifications_snapshot is None}
    if order.order_type == "print" and missing:
        catalog = {
            product.model_type: product.kit_specifications
            for product in db.query(models.ModelSalesLimit).filter(
                models.ModelSalesLimit.order_type == "print",
                models.ModelSalesLimit.model_type.in_(missing),
            )
        }
        for item in data.items:
            current = catalog.get(item.model_type)
            if item.kit_specifications_snapshot is None and current:
                item.kit_specifications_current = schemas.KitSpecifications.model_validate(current)
    return data


def _activate_order_benefits(order, db: Session, current_user):
    if order.order_type == "subscription":
        if not current_user:
            return
        months = 1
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

        if item and item.model_type == "pro-max":
            current_user.pro_level = "pro-max"
        else:
            current_user.pro_level = "pro-plus"

        generation_priority.grant_pro_priority(db, current_user)
    elif order.order_type == "print":
        order.figure_review_status = "pending"
        order.goods_status = "awaiting_review"


def complete_order_payment(db, order: models.Order, session_id: Optional[str]):
    """Caller holds the order lock. Repeated confirmation is a no-op."""
    if not session_id or session_id != order.stripe_checkout_session_id:
        raise HTTPException(status_code=400, detail="Payment session mismatch")
    _validate_stripe_id(session_id, "Stripe checkout session ID")

    if order.status in _TERMINAL_OR_SETTLED_ORDER_STATUSES:
        return order
    if order.status != "pending_payment":
        raise HTTPException(status_code=400, detail="Order is not in pending payment status")

    payload = get_stripe_checkout_session_api(session_id, expand=["payment_intent.latest_charge"])
    return _record_order_payment(db, order, payload)


def _record_order_payment(db, order, payload):
    """Validate a provider response while holding the pending order lock."""
    _validate_stripe_session_for_order(order, payload)
    if payload.get("payment_status") != "paid":
        raise HTTPException(status_code=400, detail="Stripe payment is not completed")

    pi_id, charge = fulfillment_charge(payload)
    charge_id = charge["id"]
    total_cents = _order_cents(order.total_price)
    amount_refunded, pending_refund = observe_charge_refunds(order, charge, total_cents)
    is_full_refund = total_cents > 0 and amount_refunded >= total_cents
    is_partial_refund = (not is_full_refund) and amount_refunded > 0
    is_disputed = bool(charge.get("disputed"))

    if is_full_refund or is_disputed or is_partial_refund or pending_refund:
        order.stripe_payment_intent_id = pi_id
        order.stripe_charge_id = charge_id
        order.paid_at = order.paid_at or datetime.datetime.now(timezone.utc)
        order.capture_started = True
        release_stock_hold(db, order)
        if is_full_refund:
            if getattr(order, "payment_method", "usd") == "credits":
                refund_order_credits(db, order, reason=f"Figure Order Refunded: {order.id}")
            order.status = "refunded"
            order.refund_status = "completed"
            order.refund_error = None
            if order.order_type == "print":
                order.goods_status = "refunded"
        else:
            # Payment is verified, but no stock was consumed. A later dispute
            # win can resume review only if the charge has no refund hold too.
            order.status = "paid"
            if order.order_type == "print":
                order.figure_review_status = "pending"
                order.goods_status = "awaiting_stock"
            order.payment_review_state = {
                **(order.payment_review_state or {}),
                "unresolved_dispute": is_disputed,
                "partial_refund": is_partial_refund,
            }
            apply_payment_holds(order)
        db.commit()
        return order

    try:
        reserve_inventory(db, order)
    except InsufficientStock:
        pass

    order.capture_started = True
    order.inventory_reserved_until = None
    order_id = order.id
    db.commit()

    order = lock_order(db, order_id)
    if order.status in _TERMINAL_OR_SETTLED_ORDER_STATUSES:
        return order

    order.stripe_payment_intent_id = pi_id
    order.stripe_charge_id = charge_id
    order.status = "paid"
    order.paid_at = datetime.datetime.now(timezone.utc)

    user = db.query(models.User).filter_by(id=order.user_id).with_for_update().first()
    customer_id = payload.get("customer")
    if isinstance(customer_id, dict):
        customer_id = customer_id.get("id")
    if user and isinstance(customer_id, str) and customer_id and not user.stripe_customer_id:
        conflict = db.query(models.User.id).filter(
            models.User.stripe_customer_id == customer_id,
            models.User.id != user.id,
        ).first()
        if not conflict:
            user.stripe_customer_id = customer_id

    if user or order.order_type == "print":
        _activate_order_benefits(order, db, user)
    if order.order_type == "print" and not order.inventory_reserved:
        order.goods_status = "awaiting_stock"
    order.inventory_consumed = bool(order.inventory_reserved)
    order.inventory_reserved = False
    db.commit()
    if order.order_type == "subscription" and user:
        generation_priority.sync_after_payment(db, user.id)
    return order


def _repair_unhandled_orders(db=None):
    from database import SessionLocal
    from sqlalchemy import or_

    should_close = db is None
    db = db if db is not None else SessionLocal()
    try:
        try:
            expire_inventory_holds(db)
        except Exception:
            db.rollback()
            logger.exception("Failed to expire inventory holds during order repair")
        cutoff = datetime.datetime.now(timezone.utc) - datetime.timedelta(days=3)
        ids = [
            row.id
            for row in db.query(models.Order.id).filter(
                models.Order.status == "pending_payment",
                models.Order.stripe_checkout_session_id.isnot(None),
                # A customer can start checkout on a cart that is already days old.
                or_(
                    models.Order.capture_started == True,
                    models.Order.inventory_reserved == True,
                    models.Order.created_at >= cutoff,
                ),
            )
        ]
        db.commit()
        for order_id in ids:
            try:
                order = lock_order(db, order_id)
                if order.stripe_checkout_session_id:
                    complete_order_payment(db, order, order.stripe_checkout_session_id)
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
    from figure_orders import reconcile_figure_refunds

    while True:
        await asyncio.sleep(60)
        try:
            await repair_unhandled_orders()
        except Exception:
            logger.exception("Unhandled error in order reconciliation job")
        try:
            await asyncio.to_thread(reconcile_figure_refunds)
        except Exception:
            logger.exception("Unhandled error in figure refund reconciliation job")


router = APIRouter(prefix="/api/orders", tags=["order"])


@router.get("", response_model=schemas.PaginatedOrders)
def get_orders(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    include_credit_purchases: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Get the current user's orders, optionally including Stripe credit purchases."""
    order = models.Order
    orders = db.query(order).filter(order.user_id == current_user.id)
    cash_orders = orders.filter(order.order_type.is_distinct_from("credits"))
    offset = (page - 1) * page_size
    if not include_credit_purchases:
        rows = cash_orders.order_by(order.created_at.desc(), order.id.desc()).offset(offset).limit(page_size)
        return backend_utils.paginate_response(
            [order_response(db, row) for row in rows],
            cash_orders.count(),
            page,
            page_size,
        )

    log = models.CreditLog
    purchases = credit_purchase_logs(db, current_user.id)
    entries = (
        cash_orders.with_entities(
            order.id.label("id"),
            order.created_at.label("created_at"),
            literal(False).label("is_credit"),
        )
        .union_all(purchases.with_entities(log.id, log.created_at, literal(True)))
        .subquery()
    )
    rows = (
        db.query(entries)
        .order_by(entries.c.created_at.desc(), entries.c.id.desc(), entries.c.is_credit)
        .offset(offset)
        .limit(page_size)
        .all()
    )
    order_ids = [row.id for row in rows if not row.is_credit]
    credit_ids = [row.id for row in rows if row.is_credit]
    order_rows = {row.id: row for row in cash_orders.filter(order.id.in_(order_ids))} if order_ids else {}
    credit_rows = {row.id: row for row in purchases.filter(log.id.in_(credit_ids))} if credit_ids else {}
    payments = (
        {row.id: row for row in orders.filter(order.order_type == "credits", order.id.in_(credit_ids))}
        if credit_ids
        else {}
    )
    items = [
        credit_purchase_order(credit_rows[row.id], payments.get(row.id))
        if row.is_credit
        else order_response(db, order_rows[row.id])
        for row in rows
        if row.id in (credit_rows if row.is_credit else order_rows)
    ]
    return backend_utils.paginate_response(items, cash_orders.count() + purchases.count(), page, page_size)


@router.get("/model-stock", response_model=list[schemas.ModelStockResponse])
def get_model_stock(order_type: Optional[str] = None, db: Session = Depends(get_db)):
    """Get model stock status."""
    query = db.query(models.ModelSalesLimit)
    if order_type:
        query = query.filter(models.ModelSalesLimit.order_type == order_type)
    limits = query.all()
    result = []

    promotion = current_discount(db)
    for limit in limits:
        bps = promotion["discount_bps"] if limit.order_type == "print" else 0
        result.append(
            {
                "global_discount_bps": bps,
                "global_discount_version": promotion["version"] if limit.order_type == "print" else 0,
                "discounted_price": float(_money(limit.price) - discount_amount(limit.price, bps)),
                "model_type": limit.model_type,
                "available": limit.stock > 0,
                "stock": max(0, limit.stock),
                "price": limit.price,
                "credits_price": (
                    FIGURE_CREDITS_PER_ITEM
                    if (limit.order_type == "print" and FIGURE_CREDITS_REDEMPTION_ENABLED)
                    else None
                ),
                "shipping_fee": model_shipping_fee(db, limit.order_type, limit.model_type),
                "kit_specifications": limit.kit_specifications,
            }
        )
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
    current_user: models.User = Depends(auth.get_current_user),
):
    """Create new physical figure print order."""
    if not backend_utils.is_payment_enabled():
        raise HTTPException(status_code=503, detail="Payment service is under maintenance")
    if req.order_type != "print":
        raise HTTPException(
            status_code=400,
            detail="Pro memberships must be purchased via /api/orders/subscription/create",
        )
    if not backend_utils.is_figure_ordering_enabled():
        raise HTTPException(status_code=503, detail="Physical orders are currently unavailable")
    ensure_user_writable(current_user)
    now = datetime.datetime.now(datetime.timezone.utc)
    today_start = datetime.datetime(now.year, now.month, now.day, tzinfo=datetime.timezone.utc)

    order_count = (
        db.query(models.Order)
        .filter(
            models.Order.user_id == current_user.id,
            models.Order.order_type.is_distinct_from("credits"),
            models.Order.created_at >= today_start,
        )
        .count()
    )
    if order_count >= 100:
        raise HTTPException(status_code=429, detail="Daily order limit reached (100 times)")

    use_credits = req.payment_method == "credits"
    if use_credits and not FIGURE_CREDITS_REDEMPTION_ENABLED:
        raise HTTPException(
            status_code=400,
            detail="Credits are for eligible EntropyDrop digital features only and cannot be redeemed for physical products",
        )
    if use_credits and not current_user.is_pro_active:
        raise HTTPException(
            status_code=403,
            detail="Redeeming figures with Credits is exclusive to active Pro members",
        )
    promotion = (
        {"discount_bps": 0, "version": 0}
        if use_credits
        else current_discount(db, req.global_discount_version)
    )
    if not req.address_id:
        raise HTTPException(status_code=400, detail="A saved US shipping address is required")
    address = (
        db.query(models.ShippingAddress)
        .filter(
            models.ShippingAddress.id == req.address_id,
            models.ShippingAddress.user_id == current_user.id,
        )
        .first()
    )
    if not address:
        raise HTTPException(status_code=400, detail="Invalid shipping address or address does not belong to you")
    try:
        shipping_fields = validate_address({key: getattr(address, key) for key in ADDRESS_FIELDS})
    except ShippingAddressError as exc:
        raise HTTPException(status_code=409, detail=exc.detail)
    address_snapshot_payload = {
        **schemas.ShippingAddressResponse.model_validate(address).model_dump(mode="json"),
        **shipping_fields,
    }

    limit_cfg = (
        db.query(models.ModelSalesLimit)
        .filter(
            models.ModelSalesLimit.model_type == req.model_type,
            models.ModelSalesLimit.order_type == "print",
        )
        .first()
    )
    if not limit_cfg:
        raise HTTPException(status_code=400, detail="Invalid model type")
    stock = limit_cfg.stock
    specifications = (
        schemas.KitSpecifications.model_validate(limit_cfg.kit_specifications)
        if limit_cfg.kit_specifications
        else None
    )
    if req.model_type == "Cute DIY Kit" and specifications is None:
        raise HTTPException(status_code=409, detail="Kit specifications are unavailable")
    if stock <= 0:
        raise HTTPException(status_code=400, detail="This model is sold out")
    if req.quantity > stock:
        raise HTTPException(status_code=400, detail="Insufficient stock for this quantity")

    items_to_create = []
    if req.log_id:
        log_entry = (
            db.query(models.GenerationLog)
            .filter(
                models.GenerationLog.id == req.log_id,
                models.GenerationLog.is_deleted == False,
                models.GenerationLog.status == "success",
            )
            .first()
        )
        if not log_entry:
            raise HTTPException(status_code=400, detail="Invalid model reference log")
        if not log_entry.is_public and log_entry.user_id != current_user.id:
            raise HTTPException(status_code=403, detail="Unauthorized to use this private model for ordering")
        if not log_entry.result or log_entry.withdrawal is not None:
            raise HTTPException(status_code=409, detail="Source skin image is unavailable")
        saved_sticker = sticker_snapshot(db, log_entry, req.model_type, req.sticker_language, specifications)
        publisher = db.query(models.User).filter_by(id=log_entry.user_id).first() if log_entry.user_id else None
        log_snapshot = SimpleNamespace(
            id=log_entry.id,
            result=log_entry.result,
            is_public=log_entry.is_public,
            name=log_entry.name,
            user_id=log_entry.user_id,
            parent=log_entry.parent,
            license=log_entry.license,
            public_license=log_entry.public_license,
            license_version=log_entry.license_version,
        )
        items_to_create.extend(
            {
                "item_id": models.generate_base58_id(),
                "log_entry": log_snapshot,
                "model_type": req.model_type,
                "price": 0.0 if use_credits else limit_cfg.price,
                "sticker_snapshot": saved_sticker,
                "publisher_name": publisher.public_username if publisher else None,
            }
            for _ in range(req.quantity)
        )

    if not items_to_create:
        raise HTTPException(status_code=400, detail="Checkout queue is empty")

    shipping_fee = model_shipping_fee(db, "print", req.model_type, req.expected_shipping_fee)

    def _find_matching_cart(*, for_update: bool) -> models.Order | None:
        if req.checkout_mode != "cart":
            return None
        query = (
            db.query(models.Order)
            .filter(
                models.Order.user_id == current_user.id,
                models.Order.address_id == req.address_id,
                models.Order.shipping_source == "address_book",
                models.Order.checkout_mode == "cart",
                models.Order.payment_method == req.payment_method,
                models.Order.status == "pending_payment",
                models.Order.order_type == "print",
                models.Order.capture_started == False,
            )
            .order_by(models.Order.created_at.asc(), models.Order.id.asc())
        )
        if for_update:
            query = query.with_for_update().populate_existing()
        candidates = query.all()
        return next(
            (
                candidate
                for candidate in candidates
                if candidate.global_discount_bps == promotion["discount_bps"]
                and candidate.global_discount_version == promotion["version"]
                and _money(candidate.shipping_fee) == _money(shipping_fee)
                and not (candidate.global_discount_bps and candidate.stripe_checkout_session_id)
                and candidate.address_snapshot
                and normalize_address(candidate.address_snapshot) == shipping_fields
            ),
            None,
        )

    # Pre-check existing cart & limits BEFORE performing external S3 / Stripe I/O.
    preflight_cart = _find_matching_cart(for_update=False)
    preflight_cart_id = preflight_cart.id if preflight_cart else None
    expired_session_id = None
    if preflight_cart:
        current_count = db.query(models.OrderItem).filter(models.OrderItem.order_id == preflight_cart.id).count()
        if current_count + len(items_to_create) > 10:
            raise HTTPException(status_code=400, detail="Item limit for unpaid orders reached")
        model_count = (
            db.query(models.OrderItem)
            .filter(
                models.OrderItem.order_id == preflight_cart.id,
                models.OrderItem.model_type == req.model_type,
            )
            .count()
        )
        available_for_order = stock + (model_count if preflight_cart.inventory_reserved else 0)
        if model_count + req.quantity > available_for_order:
            raise HTTPException(status_code=400, detail="Insufficient stock for this quantity")
        target_order_id = preflight_cart.id
        expired_session_id = preflight_cart.stripe_checkout_session_id
    else:
        target_order_id = models.generate_base58_id()

    # Release any read transaction before external Stripe / S3 HTTP calls.
    db.rollback()

    # Expire any active Stripe checkout on the target cart without holding DB row locks.
    if expired_session_id:
        proxy = SimpleNamespace(stripe_checkout_session_id=expired_session_id)
        try:
            expire_order_checkout(proxy)
        except CheckoutAlreadyPaid as exc:
            paid_order = lock_order(db, target_order_id, current_user.id)
            _record_order_payment(db, paid_order, exc.session)
            raise

    # Copy custom skin snapshots to private S3 without holding DB row locks.
    uploaded_keys: list[str] = []
    cloned_skin_urls: list[str | None] = []
    try:
        for it in items_to_create:
            skin_url = clone_skin_for_order(it["log_entry"], target_order_id, it["item_id"]) if it["log_entry"] else None
            cloned_skin_urls.append(skin_url)
            if skin_url:
                uploaded_keys.append(skin_url)
    except Exception:
        for key in uploaded_keys:
            try:
                s3_client.delete_object(Bucket=settings.AWS_PRIVATE_BUCKET_NAME, Key=key)
            except Exception:
                pass
        raise

    # Purely local DB transaction: lock user row, enforce writability, re-validate, and commit.
    try:
        locked_user = _lock_writable_user(db, current_user.id)
        order_count = (
            db.query(models.Order)
            .filter(
                models.Order.user_id == locked_user.id,
                models.Order.order_type.is_distinct_from("credits"),
                models.Order.created_at >= today_start,
            )
            .count()
        )
        if order_count >= 100:
            raise HTTPException(status_code=429, detail="Daily order limit reached (100 times)")

        locked_limit = (
            db.query(models.ModelSalesLimit)
            .filter(
                models.ModelSalesLimit.model_type == req.model_type,
                models.ModelSalesLimit.order_type == "print",
            )
            .first()
        )
        if not locked_limit or locked_limit.stock <= 0:
            raise HTTPException(status_code=400, detail="This model is sold out")
        if req.quantity > locked_limit.stock:
            raise HTTPException(status_code=400, detail="Insufficient stock for this quantity")

        if req.log_id:
            locked_log = (
                db.query(models.GenerationLog)
                .filter(
                    models.GenerationLog.id == req.log_id,
                    models.GenerationLog.is_deleted == False,
                    models.GenerationLog.status == "success",
                )
                .with_for_update()
                .populate_existing()
                .first()
            )
            if not locked_log:
                raise HTTPException(status_code=400, detail="Invalid model reference log")
            if not locked_log.is_public and locked_log.user_id != locked_user.id:
                raise HTTPException(status_code=403, detail="Unauthorized to use this private model for ordering")
            if not locked_log.result or locked_log.withdrawal is not None:
                raise HTTPException(status_code=409, detail="Source skin image is unavailable")

        existing_order = _find_matching_cart(for_update=True)
        if (existing_order.id if existing_order else None) != preflight_cart_id:
            # The copied keys belong to the preflight cart. Never reuse a cancelled
            # or paid primary key, or silently split a concurrently created cart.
            raise HTTPException(409, "Cart changed while adding items. Refresh and try again.")

        if existing_order:
            if existing_order.stripe_checkout_session_id:
                if existing_order.stripe_checkout_session_id == expired_session_id:
                    existing_order.stripe_checkout_session_id = None
                else:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "payment_pending",
                            "message": "Cart checkout changed concurrently; please refresh and try again.",
                        },
                    )
            current_count = db.query(models.OrderItem).filter(models.OrderItem.order_id == existing_order.id).count()
            if current_count + len(items_to_create) > 10:
                raise HTTPException(status_code=400, detail="Item limit for unpaid orders reached")
            model_count = (
                db.query(models.OrderItem)
                .filter(
                    models.OrderItem.order_id == existing_order.id,
                    models.OrderItem.model_type == req.model_type,
                )
                .count()
            )
            available_for_order = locked_limit.stock + (model_count if existing_order.inventory_reserved else 0)
            if model_count + req.quantity > available_for_order:
                raise HTTPException(status_code=400, detail="Insufficient stock for this quantity")

        credits_needed = FIGURE_CREDITS_PER_ITEM * len(items_to_create) if use_credits else 0
        if use_credits:
            remaining_credits = lock_balance(db, locked_user)
            if remaining_credits < credits_needed:
                raise HTTPException(
                    status_code=400,
                    detail=f"Insufficient credits for figure redemption ({credits_needed} required)",
                )

        added_price = 0.0 if use_credits else sum(item["price"] for item in items_to_create)
        if existing_order:
            order = existing_order
            release_inventory(db, order)
            order.price = 0.0 if use_credits else order.price + added_price
            order.credits_charged = int(order.credits_charged or 0) + credits_needed
        else:
            order = models.Order(
                id=target_order_id,
                user_id=locked_user.id,
                address_id=req.address_id,
                shipping_source="address_book",
                checkout_mode=req.checkout_mode,
                payment_method=req.payment_method,
                credits_charged=credits_needed,
                credits_refunded=False,
                address_snapshot=address_snapshot_payload,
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

        if use_credits and credits_needed > 0:
            locked_user.credits = int(locked_user.credits or 0) - credits_needed
            db.add(
                models.CreditLog(
                    user_id=locked_user.id,
                    amount=-credits_needed,
                    action="figure_redemption",
                    source=f"Figure Order: {order.id}",
                )
            )

        for it, skin_url in zip(items_to_create, cloned_skin_urls):
            db.add(
                models.OrderItem(
                    id=it["item_id"],
                    order_id=order.id,
                    skin_url=skin_url,
                    model_type=it["model_type"],
                    price=it["price"],
                    kit_specifications_snapshot=specifications.model_dump(mode="json") if specifications else None,
                    sticker_snapshot=it["sticker_snapshot"],
                    refer_log_id=it["log_entry"].id if it.get("log_entry") else None,
                    source_snapshot={
                        "skin_id": it["log_entry"].id,
                        "name": it["log_entry"].name,
                        "publisher_id": it["log_entry"].user_id,
                        "publisher_name": it["publisher_name"],
                        "publisher_name_verified": True,
                        "parent_id": it["log_entry"].parent,
                        "license": it["log_entry"].license,
                        "public_license": it["log_entry"].public_license,
                        "is_public": it["log_entry"].is_public,
                        "license_version": it["log_entry"].license_version,
                    }
                    if it.get("log_entry")
                    else None,
                )
            )
        reprice_order(order)
        if use_credits and _order_cents(order.total_price) == 0:
            reserve_inventory(db, order)
            order.status = "paid"
            order.paid_at = now
            order.inventory_consumed = bool(order.inventory_reserved)
            order.inventory_reserved = False
            order.inventory_reserved_until = None
            _activate_order_benefits(order, db, locked_user)

        db.commit()
    except Exception:
        db.rollback()
        # A disconnect during COMMIT can leave the outcome unknown. Only remove
        # snapshots when the database confirms they are not referenced.
        if uploaded_keys:
            try:
                retained = {row[0] for row in db.query(models.OrderItem.skin_url).filter(
                    models.OrderItem.skin_url.in_(uploaded_keys)
                )}
                uploaded_keys = [key for key in uploaded_keys if key not in retained]
                db.rollback()
            except Exception:
                logger.exception("Unable to check snapshot references for order %s", target_order_id)
                uploaded_keys = []
        for key in uploaded_keys:
            try:
                s3_client.delete_object(Bucket=settings.AWS_PRIVATE_BUCKET_NAME, Key=key)
            except Exception:
                pass
        raise

    db.refresh(order)
    return order_response(db, order)


@router.get("/{id}", response_model=schemas.OrderResponse | schemas.CreditPurchaseOrder)
def get_order(
    id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Get order details."""
    if id.startswith(CREDIT_ORDER_PREFIX):
        purchase, payment = _credit_purchase(db, current_user.id, id)
        return credit_purchase_order(purchase, payment)
    order = (
        db.query(models.Order)
        .filter(
            models.Order.id == id,
            models.Order.user_id == current_user.id,
            models.Order.order_type.is_distinct_from("credits"),
        )
        .first()
    )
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


@router.get("/{id}/payment-status", response_model=schemas.DigitalPaymentStatus)
@limiter.limit("10/minute; 60/hour", key_func=get_authenticated_or_remote_address, override_defaults=False)
def get_digital_payment_status(
    request: Request,
    response: Response,
    id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Look up a paid digital order. This never changes a charge, membership, or balance."""
    response.headers["Cache-Control"] = "private, no-store"
    purchase = None
    if id.startswith(CREDIT_ORDER_PREFIX):
        purchase, order = _credit_purchase(db, current_user.id, id)
    else:
        order = db.query(models.Order).filter_by(id=id, user_id=current_user.id, order_type="subscription").first()
        if not order:
            raise HTTPException(404, "Order not found")
    try:
        return verify_digital_payment(id, current_user.id, order, purchase)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, "Unable to retrieve payment details") from exc


@router.get("/{id}/credit-payment", response_model=schemas.CreditPurchaseOrder)
@limiter.limit("20/minute; 150/hour", key_func=get_authenticated_or_remote_address, override_defaults=False)
def get_credit_payment(
    request: Request,
    id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Verify a credit purchase against Stripe when its cash Order row was not stored."""
    purchase, payment = _credit_purchase(db, current_user.id, id)
    if not payment:
        session_id = credit_purchase_order(purchase).stripe_checkout_session_id
        if not STRIPE_SESSION_ID.fullmatch(session_id):
            raise HTTPException(status_code=409, detail="Payment details are unavailable")
        try:
            payload = get_stripe_checkout_session_api(session_id, expand=["payment_intent.latest_charge"])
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
    current_user: models.User = Depends(auth.get_current_user),
):
    """Cancel an unpaid order."""
    order = lock_order(db, id, current_user.id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status == "cancelled":
        return order_response(db, order)
    if order.status not in ["pending_payment"]:
        raise HTTPException(status_code=400, detail="Current order status cannot be cancelled")

    if order.capture_started:
        raise HTTPException(409, "Payment is being reconciled; order cannot be cancelled yet")
    try:
        expire_order_checkout(order)
    except CheckoutAlreadyPaid as exc:
        _record_order_payment(db, order, exc.session)
        raise
    release_inventory(db, order)
    if getattr(order, "payment_method", "usd") == "credits":
        refund_order_credits(db, order, reason=f"Figure Order Cancelled: {order.id}")
    order.status = "cancelled"
    db.commit()
    db.refresh(order)
    return order_response(db, order)


@router.delete("/{id}")
def delete_order(
    id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Delete cancelled order and private S3 skin snapshot."""
    order = lock_order(db, id, current_user.id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status != "cancelled":
        raise HTTPException(status_code=400, detail="Only cancelled orders can be deleted")

    items = db.query(models.OrderItem).filter(models.OrderItem.order_id == id).all()
    for item in items:
        if item.skin_url:
            try:
                s3_client.delete_object(Bucket=settings.AWS_PRIVATE_BUCKET_NAME, Key=item.skin_url)
            except Exception as e:
                print(f"Failed to delete S3 file {item.skin_url}: {e}")
        db.delete(item)

    db.delete(order)
    db.commit()
    return {"status": "success", "message": "Order deleted"}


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
    current_user: models.User = Depends(auth.get_current_user),
):
    """Reconcile an existing Checkout payment even when new checkouts are paused."""

    order = lock_order(db, id, current_user.id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    try:
        order = complete_order_payment(db, order, req.session_id)
    except StripeNotConfiguredError:
        db.rollback()
        raise HTTPException(status_code=503, detail="Payment service is not yet configured")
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
    current_user: models.User = Depends(auth.get_current_user),
):
    """Remove an item from an unpaid order."""
    order_id = db.query(models.OrderItem.order_id).filter_by(id=item_id).scalar()
    if not order_id:
        raise HTTPException(status_code=404, detail="Order item not found")

    order = lock_order(db, order_id, current_user.id)
    # A price edit or removal may have committed while we waited for the order.
    item = db.query(models.OrderItem).filter_by(id=item_id, order_id=order.id).populate_existing().first()
    if not item:
        raise HTTPException(status_code=404, detail="Order item not found")
    if order.status != "pending_payment":
        raise HTTPException(status_code=400, detail="Items can only be deleted from pending payment orders")

    if order.global_discount_bps:
        ensure_discounted_items_editable(order)

    if order.capture_started:
        raise HTTPException(409, "Payment confirmation is pending")
    expire_order_checkout(order)
    release_inventory(db, order)
    if getattr(order, "payment_method", "usd") == "credits":
        refund_qty = min(int(order.credits_charged or 0), FIGURE_CREDITS_PER_ITEM)
        if refund_qty > 0:
            item_refund_key = f"figure_item_refund:{item.id}"
            if not db.query(models.CreditLog.id).filter_by(idempotency_key=item_refund_key).first():
                lock_balance(db, current_user)
                current_user.credits = int(current_user.credits or 0) + refund_qty
                db.add(
                    models.CreditLog(
                        user_id=current_user.id,
                        amount=refund_qty,
                        action="figure_redemption_refund",
                        source=f"Removed Figure Item: {order.id}",
                        idempotency_key=item_refund_key,
                    )
                )
            order.credits_charged = max(0, int(order.credits_charged or 0) - refund_qty)
    else:
        order.price = max(0.0, order.price - item.price)
    reprice_order(order)

    if item.skin_url:
        try:
            s3_client.delete_object(Bucket=settings.AWS_PRIVATE_BUCKET_NAME, Key=item.skin_url)
        except Exception as e:
            print(f"Failed to delete S3 file {item.skin_url}: {e}")

    db.delete(item)
    db.flush()

    remaining_count = db.query(models.OrderItem).filter(models.OrderItem.order_id == order.id).count()
    if remaining_count == 0:
        if getattr(order, "payment_method", "usd") == "credits":
            refund_order_credits(db, order, reason=f"Figure Order Cancelled: {order.id}")
            order.credits_refunded = True
        order.status = "cancelled"
        order.shipping_fee = 0.0
        reprice_order(order)

    db.commit()
    return {"status": "success", "message": "Item deleted"}


def _build_order_stripe_line_items(db: Session, order: models.Order) -> list[dict]:
    items = db.query(models.OrderItem).filter_by(order_id=order.id).order_by(models.OrderItem.id).all()
    item_count = max(1, len(items))
    shipping_cents = _order_cents(order.shipping_fee)
    total_cents = _order_cents(order.total_price)
    goods_cents = max(0, total_cents - shipping_cents)

    line_items: list[dict] = []
    if order.order_type == "print":
        model_label = items[0].model_type if items else "Custom 3D Figure Kit"
        title = (
            f"{model_label} × {item_count}"
            if item_count > 1
            else f"{model_label}"
        )
        if getattr(order, "payment_method", "usd") == "credits":
            line_items.append(
                {
                    "quantity": 1,
                    "price_data": {
                        "currency": STRIPE_CURRENCY_CODE,
                        "unit_amount": shipping_cents,
                        "product_data": {
                            "name": f"US DDP Shipping — {title} (Pro Credits Redemption)",
                            "description": (
                                f"{int(order.credits_charged or 0)} Credits redeemed for custom 3D figure kit · "
                                "Delivered Duty Paid (DDP) from Shanghai, China to US"
                            ),
                        },
                    },
                }
            )
            return line_items
        line_items.append(
            {
                "quantity": 1,
                "price_data": {
                    "currency": STRIPE_CURRENCY_CODE,
                    "unit_amount": goods_cents,
                    "product_data": {
                        "name": f"EntropyDrop {title}",
                        "description": "Custom 3D-printed figure kit · Ships from Shanghai, China · US DDP (import duties included)",
                    },
                },
            }
        )
        if shipping_cents > 0:
            line_items.append(
                {
                    "quantity": 1,
                    "price_data": {
                        "currency": STRIPE_CURRENCY_CODE,
                        "unit_amount": shipping_cents,
                        "product_data": {
                            "name": "US DDP Tracked Air Shipping",
                            "description": "Delivered Duty Paid (DDP) to United States — customs clearance & import duties included",
                        },
                    },
                }
            )
    else:
        plan_name = items[0].model_type if items else "Subscription"
        line_items.append(
            {
                "quantity": 1,
                "price_data": {
                    "currency": STRIPE_CURRENCY_CODE,
                    "unit_amount": total_cents,
                    "product_data": {
                        "name": f"EntropyDrop {plan_name}",
                    },
                },
            }
        )
    return line_items


@router.post("/{id}/create-checkout-session")
@limiter.limit(
    "5/minute; 30/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
def create_order_checkout_session(
    request: Request,
    id: str,
    req: Optional[schemas.OrderCheckoutRequest] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Create or resume a Stripe Checkout Session for an unpaid physical order."""
    if not backend_utils.is_payment_enabled():
        raise HTTPException(status_code=503, detail="Payment service is under maintenance")

    # Phase 1: Lock user (enforce writability) and read order state.
    _lock_writable_user(db, current_user.id)
    order = lock_order(db, id, current_user.id)
    if order.status != "pending_payment":
        db.rollback()
        raise HTTPException(status_code=400, detail="Order is not in pending payment status")
    if order.order_type != "print":
        db.rollback()
        raise HTTPException(status_code=400, detail="Unsupported checkout product")
    if not backend_utils.is_figure_ordering_enabled():
        db.rollback()
        raise HTTPException(status_code=503, detail="Physical orders are currently unavailable")
    if order.capture_started:
        session_id = order.stripe_checkout_session_id
        db.rollback()
        if req is not None and session_id:
            return {"id": session_id, "status": "CAPTURE_PENDING"}
        raise HTTPException(
            status_code=409,
            detail={
                "code": "payment_pending",
                "message": "Payment confirmation is pending",
            },
        )

    existing_session_id = order.stripe_checkout_session_id
    # Release DB locks BEFORE any Stripe lookup so we never block global stock or user rows.
    db.rollback()

    existing_session = None
    if existing_session_id:
        try:
            existing_session = get_stripe_checkout_session_api(existing_session_id, expand=["payment_intent"])
        except StripeNotConfiguredError:
            raise HTTPException(status_code=503, detail="Payment service is not yet configured")
        except HTTPException:
            raise
        except Exception as e:
            print(f"Error fetching Stripe checkout session: {e}")
            raise HTTPException(status_code=500, detail="Failed to create payment session")

        if existing_session.get("payment_status") == "paid":
            return {
                "id": existing_session_id,
                "status": "PAID",
                "checkout_url": None,
            }
        if checkout_closed_unpaid(existing_session):
            existing_session = None
        elif existing_session.get("status") != "open" or not existing_session.get("url"):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "payment_pending",
                    "message": "Payment confirmation is pending",
                },
            )
        else:
            # Resume open session: lock user + order, validate shipping, ensure/refresh hold (+30m), commit.
            try:
                _lock_writable_user(db, current_user.id)
                order = lock_order(db, id, current_user.id)
                if order.status != "pending_payment":
                    raise HTTPException(status_code=400, detail="Order is not in pending payment status")
                if order.capture_started:
                    if req is not None and order.stripe_checkout_session_id:
                        db.rollback()
                        return {"id": order.stripe_checkout_session_id, "status": "CAPTURE_PENDING"}
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "payment_pending",
                            "message": "Payment confirmation is pending",
                        },
                    )
                if order.stripe_checkout_session_id != existing_session_id:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "payment_pending",
                            "message": "Checkout session was updated concurrently; please retry.",
                        },
                    )
                snapshot_address(db, order)
                _stripe_shipping_for_order(order)
                reserve_inventory(db, order, refresh_hold=True)
                db.commit()
            except HTTPException:
                db.rollback()
                raise
            if req is None:
                return {"id": existing_session_id}
            return {
                "id": existing_session_id,
                "status": existing_session.get("status"),
                "checkout_url": existing_session.get("url"),
            }

    # Validate return URLs before reserving stock or calling Stripe.
    base_return = str(req.return_url) if req else None
    success_url = append_checkout_return_params(
        base_return,
        default_path="/skin/orders",
        include_session_id=True,
        order_id=id,
    )
    cancel_url = append_checkout_return_params(
        base_return,
        default_path="/skin/orders",
        include_session_id=False,
        order_id=id,
        checkout_cancelled="1",
    )

    # Phase 2: Short local DB transaction — lock user + order, validate shipping,
    # reserve/refresh inventory (+30m), and COMMIT to release the global ModelSalesLimit lock
    # BEFORE calling Stripe. Because inventory_reserved=True is now committed, concurrent
    # account freeze/deletion is blocked while Stripe creation is in flight.
    try:
        locked_user = _lock_writable_user(db, current_user.id)
        order = lock_order(db, id, current_user.id)
        if order.status != "pending_payment":
            raise HTTPException(status_code=400, detail="Order is not in pending payment status")
        if order.order_type != "print":
            raise HTTPException(status_code=400, detail="Unsupported checkout product")
        if order.capture_started:
            if req is not None and order.stripe_checkout_session_id:
                session_id = order.stripe_checkout_session_id
                db.rollback()
                return {"id": session_id, "status": "CAPTURE_PENDING"}
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "payment_pending",
                    "message": "Payment confirmation is pending",
                },
            )
        if order.stripe_checkout_session_id != existing_session_id:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "payment_pending",
                    "message": "Checkout session was updated concurrently; please retry.",
                },
            )

        # A second request cannot steal an active attempt's stock. A crashed
        # creator can be retried without waiting for the full inventory hold.
        if order.checkout_attempt_id and order.updated_at:
            started = order.updated_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            if started > datetime.datetime.now(timezone.utc) - datetime.timedelta(minutes=2):
                raise HTTPException(409, detail={"code": "payment_pending", "message": "Checkout is being created"})
        snapshot_address(db, order)
        shipping_payload = _stripe_shipping_for_order(order)
        was_reserved = bool(order.inventory_reserved)
        reserve_inventory(db, order, refresh_hold=True)
        attempt_id = uuid.uuid4().hex
        order.checkout_attempt_id = attempt_id
        if existing_session_id is not None:
            order.stripe_checkout_session_id = None

        line_items = _build_order_stripe_line_items(db, order)
        expected_cents = _order_cents(order.total_price)
        order_id = order.id
        order_user_id = order.user_id
        stripe_customer = locked_user.stripe_customer_id or None
        stripe_email = None if locked_user.stripe_customer_id else locked_user.email
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        print(f"Error preparing Stripe checkout session: {e}")
        raise HTTPException(status_code=500, detail="Failed to create payment session")

    # Phase 3: External Stripe API call with ZERO DB row locks held.
    pi_data: dict = {
        "statement_descriptor_suffix": "FIGURE",
        "metadata": {
            "kind": "order",
            "order_id": order_id,
            "user_id": order_user_id,
        },
        "shipping": shipping_payload,
    }
    idempotency_key = f"order-checkout:{order_id}:{attempt_id}"

    def _abandon_checkout_attempt(unpublished_id: str | None = None) -> None:
        try:
            db.rollback()
            locked = lock_order(db, order_id, order_user_id)
            # COMMIT may have succeeded even if the connection failed. Never
            # expire a published session or undo a later attempt's inventory.
            if unpublished_id and db.query(models.Order.id).filter_by(stripe_checkout_session_id=unpublished_id).first():
                db.rollback()
                return
            if (
                locked.status == "pending_payment"
                and not locked.capture_started
                and not locked.stripe_checkout_session_id
                and locked.checkout_attempt_id == attempt_id
            ):
                locked.checkout_attempt_id = None
                if not was_reserved:
                    release_inventory(db, locked)
                db.commit()
            else:
                db.rollback()
        except Exception:
            db.rollback()
            logger.exception("Unable to clear checkout attempt for order %s", order_id)
            return
        if unpublished_id:
            try:
                expire_stripe_checkout_session_api(unpublished_id)
            except Exception:
                logger.warning("Could not expire superseded checkout for order %s", order_id, exc_info=True)

    try:
        created_session = create_stripe_checkout_session_api(
            mode="payment",
            success_url=success_url,
            cancel_url=cancel_url,
            client_reference_id=order_id,
            customer=stripe_customer,
            customer_email=stripe_email,
            line_items=line_items,
            metadata={
                "kind": "order",
                "order_id": order_id,
                "user_id": order_user_id,
            },
            payment_intent_data=pi_data,
            idempotency_key=idempotency_key,
        )
        created_id = created_session.get("id") if isinstance(created_session, dict) else None
        if not isinstance(created_id, str) or not _STRIPE_ID_RE.fullmatch(created_id):
            raise RuntimeError("Stripe checkout session missing id")
    except StripeNotConfiguredError:
        _abandon_checkout_attempt()
        raise HTTPException(status_code=503, detail="Payment service is not yet configured")
    except HTTPException:
        _abandon_checkout_attempt()
        raise
    except Exception as e:
        _abandon_checkout_attempt()
        print(f"Error creating Stripe checkout session: {e}")
        raise HTTPException(status_code=500, detail="Failed to create payment session")

    # Phase 4: Re-verify writable user + order state, bind created session ID, and commit.
    try:
        _lock_writable_user(db, order_user_id)
        order = lock_order(db, order_id, order_user_id)
        expires = order.inventory_reserved_until
        if expires and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if (
            order.status != "pending_payment"
            or order.capture_started
            or order.checkout_attempt_id != attempt_id
            or order.stripe_checkout_session_id
            or not order.inventory_reserved
            or not expires or expires <= datetime.datetime.now(timezone.utc)
            or _order_cents(order.total_price) != expected_cents
            or created_session.get("amount_total", expected_cents) != expected_cents
            or _build_order_stripe_line_items(db, order) != line_items
            or _stripe_shipping_for_order(order) != shipping_payload
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "cart_changed",
                    "message": "Cart changed during checkout. Refresh and try again.",
                },
            )
        order.stripe_checkout_session_id = created_id
        order.checkout_attempt_id = None
        if order.inventory_reserved and not order.capture_started:
            order.inventory_reserved_until = datetime.datetime.now(timezone.utc) + datetime.timedelta(minutes=30)
        db.commit()
    except HTTPException:
        _abandon_checkout_attempt(created_id)
        raise
    except Exception as e:
        _abandon_checkout_attempt(created_id)
        print(f"Error saving Stripe checkout session: {e}")
        raise HTTPException(status_code=500, detail="Failed to create payment session")

    if req is None:
        return {"id": created_id}
    return {
        "id": created_id,
        "status": created_session.get("status"),
        "checkout_url": created_session.get("url"),
    }


@router.get("/stripe/config")
def get_stripe_config():
    """Get Stripe publishable configuration and live payment maintenance status."""
    return {
        "publishable_key": settings.STRIPE_PUBLISHABLE_KEY,
        "payment_enabled": backend_utils.is_payment_enabled(),
    }


@router.get("/pro/plans")
def get_pro_pass_plans():
    """Return all available manual-renewal Pro pass tiers and durations."""
    return pro_pass_catalog_response()


@router.get("/pro/upgrade-quote")
def get_pro_upgrade_quote(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Return prorated Pro-Plus -> Pro-Max upgrade quote for the current user."""
    db.refresh(current_user)
    return compute_pro_upgrade_quote(current_user)


@router.get("/payment/status")
def get_payment_status(response: Response):
    """Digital checkout and physical ordering are independently opt-in."""
    response.headers["Cache-Control"] = "no-store"
    return {
        "payment_enabled": backend_utils.is_payment_enabled(),
        "figure_orders_enabled": backend_utils.is_figure_ordering_enabled(),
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
    current_user: models.User = Depends(auth.get_current_user),
):
    """Create a one-time Stripe Checkout session for a manual-renewal Pro pass or prorated upgrade."""
    if not backend_utils.is_payment_enabled():
        raise HTTPException(status_code=503, detail="Payment service is under maintenance")

    try:
        return create_pro_pass_checkout(
            db,
            current_user.id,
            req.tier,
            duration_days=req.duration_days,
            action=req.action,
            return_url=req.return_url,
            expected_amount_cents=req.expected_amount_cents,
            expected_credits=req.expected_credits,
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="Pro pass checkout could not be created; retry shortly")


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
    current_user: models.User = Depends(auth.get_current_user),
):
    """Verify and activate a manual-renewal Pro pass or prorated upgrade after Stripe Checkout."""
    checkout_session_id = req.session_id.strip() if req.session_id else ""
    if not checkout_session_id:
        raise HTTPException(status_code=400, detail="Checkout session ID is required")
    _validate_stripe_id(checkout_session_id, "Stripe checkout session ID")

    try:
        session_data = get_stripe_checkout_session_api(
            checkout_session_id,
            expand=["payment_intent.latest_charge"],
        )
        return fulfill_stripe_pro_session(
            db,
            session_data,
            expected_user_id=current_user.id,
            is_webhook=False,
        )
    except StripeNotConfiguredError:
        raise HTTPException(status_code=503, detail="Payment service is not yet configured")
    except HTTPException:
        raise
    except Exception as e:
        print(f"Failed to activate Pro pass: {e}")
        raise HTTPException(status_code=500, detail="Failed to verify Pro pass payment")
