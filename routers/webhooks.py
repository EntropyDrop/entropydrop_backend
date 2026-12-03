"""Stripe webhook endpoint and event handlers."""
import json
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import NoResultFound
from starlette.concurrency import run_in_threadpool

import backend_utils
from config import settings
from credit_payments import fulfill_stripe_credit_session
from database import get_db
import generation_priority
import models
from order_inventory import lock_order
from rate_limit import limiter
from subscription_billing import (
    extract_subscription_price_id,
    paid_cycle,
    record_subscription_invoice_order,
    stripe_price_to_pro_level,
)
import subscription_lifecycle as subscriptions

router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])

_STRIPE_ID_RE = re.compile(r"[A-Za-z0-9_-]{3,120}")


def _fetch_stripe_subscription(sub_id: str) -> dict:
    from payment_utils import get_stripe_subscription_api

    try:
        return get_stripe_subscription_api(sub_id, expand=["latest_invoice"])
    except Exception:
        raise HTTPException(status_code=503, detail="Failed to fetch subscription")


def _extract_invoice_subscription_id(invoice: dict) -> str | None:
    sub_ref = invoice.get("subscription")
    if isinstance(sub_ref, dict):
        sub_ref = sub_ref.get("id")
    if isinstance(sub_ref, str) and sub_ref:
        return sub_ref
    parent = invoice.get("parent") or {}
    sub_details = parent.get("subscription_details") or {}
    parent_sub = sub_details.get("subscription")
    if isinstance(parent_sub, dict):
        parent_sub = parent_sub.get("id")
    if isinstance(parent_sub, str) and parent_sub:
        return parent_sub
    return None


def _subscription_context(db, sub_id: str, *, checkout_session_id: str | None = None):
    if not isinstance(sub_id, str) or not _STRIPE_ID_RE.fullmatch(sub_id):
        raise HTTPException(status_code=400, detail="Invalid subscription ID")

    contract = db.query(models.StripeSubscription).filter_by(stripe_subscription_id=sub_id).first()
    if not contract and checkout_session_id:
        contract = db.query(models.StripeSubscription).filter_by(
            stripe_checkout_session_id=checkout_session_id
        ).first()

    user_id = (
        contract.user_id
        if contract
        else db.query(models.User.id).filter_by(stripe_subscription_id=sub_id).scalar()
    )
    if not user_id:
        fetched = _fetch_stripe_subscription(sub_id)
        meta = fetched.get("metadata") or {}
        user_id = meta.get("user_id")
        if not user_id and isinstance(fetched.get("customer"), str):
            user_id = (
                db.query(models.User.id)
                .filter_by(stripe_customer_id=fetched["customer"])
                .scalar()
            )

    try:
        user = subscriptions.lock_user(db, user_id) if user_id else None
    except NoResultFound:
        user = None
    if user is None:
        raise HTTPException(status_code=409, detail="Subscription owner is not linked yet; retry webhook")

    # Fetch AFTER acquiring the owner row lock so concurrent cancellations cannot be overwritten.
    data = _fetch_stripe_subscription(sub_id)
    meta = data.get("metadata") or {}
    if meta.get("user_id") and meta["user_id"] != user.id:
        raise HTTPException(status_code=403, detail="Subscription owner mismatch")
    return user, data


@router.post("/stripe")
@limiter.exempt
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    body = await request.body()
    return await run_in_threadpool(_process_stripe_webhook, body, dict(request.headers), db)


def _process_stripe_webhook(body: bytes, headers: dict, db: Session):
    from payment_utils import verify_stripe_webhook_signature

    if not settings.STRIPE_WEBHOOK_SECRET.strip():
        raise HTTPException(status_code=400, detail="Stripe webhook secret is not configured")

    if not verify_stripe_webhook_signature(headers, body, settings.STRIPE_WEBHOOK_SECRET.strip()):
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid webhook JSON payload")

    event_id = payload.get("id")
    event_type = payload.get("type")
    resource = ((payload.get("data") or {}).get("object")) or {}

    if event_type in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}:
        mode = resource.get("mode")
        metadata = resource.get("metadata") or {}
        session_id = resource.get("id")

        if mode == "payment" and metadata.get("kind") == "credits":
            if resource.get("payment_status") == "paid":
                fulfill_stripe_credit_session(db, resource)
            return {"status": "success"}

        if mode == "payment" and (metadata.get("kind") == "order" or metadata.get("order_id")):
            order_id = metadata.get("order_id") or resource.get("client_reference_id")
            if not order_id or not session_id:
                raise HTTPException(status_code=400, detail="Order identifiers missing in checkout session")
            from routers.order import complete_order_payment

            order = lock_order(db, str(order_id))
            complete_order_payment(db, order, str(session_id))
            return {"status": "success"}

        if mode == "subscription":
            sub_ref = resource.get("subscription")
            sub_id = sub_ref.get("id") if isinstance(sub_ref, dict) else sub_ref
            if isinstance(sub_id, str) and sub_id:
                user, sub_data = _subscription_context(
                    db,
                    sub_id,
                    checkout_session_id=session_id if isinstance(session_id, str) else None,
                )
                price_id, _ = extract_subscription_price_id(sub_data)
                if not stripe_price_to_pro_level(price_id):
                    raise HTTPException(status_code=400, detail="Subscription plan is not supported")
                contract = subscriptions.remember(
                    db,
                    user,
                    sub_id,
                    sub_data,
                    checkout_session_id=session_id if isinstance(session_id, str) else None,
                )
                subscriptions.select_contract(db, user, contract)
                db.commit()
            return {"status": "success"}

    elif event_type in {
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
    }:
        sub_id = resource.get("id")
        user, sub_data = _subscription_context(db, sub_id)
        if event_type == "customer.subscription.deleted":
            sub_data = {
                **sub_data,
                "status": "canceled",
                "canceled_at": resource.get("canceled_at") or resource.get("ended_at") or payload.get("created"),
            }
        else:
            price_id, _ = extract_subscription_price_id(sub_data)
            if not stripe_price_to_pro_level(price_id):
                raise HTTPException(status_code=400, detail="Subscription plan is not supported")
        contract = subscriptions.remember(db, user, sub_id, sub_data)
        subscriptions.select_contract(db, user, contract)
        db.commit()

    elif event_type == "invoice.paid":
        sub_id = _extract_invoice_subscription_id(resource)
        if not sub_id:
            return {"status": "success"}
        amount_paid_cents = int(resource.get("amount_paid") or 0)
        if amount_paid_cents <= 0:
            return {"status": "success"}

        user, sub_data = _subscription_context(db, sub_id)
        price_id, _ = extract_subscription_price_id(sub_data)
        pro_level = stripe_price_to_pro_level(price_id)
        if not pro_level:
            raise HTTPException(status_code=400, detail="Subscription plan is not supported")

        paid_at, expires_at, invoice_id, amount_usd, pi_id = paid_cycle(sub_data, invoice=resource)
        contract = subscriptions.remember(db, user, sub_id, sub_data)
        subscriptions.select_contract(db, user, contract)

        _, created = record_subscription_invoice_order(
            db,
            user,
            pro_level,
            invoice_id=invoice_id,
            payment_intent_id=pi_id,
            amount_usd=amount_usd,
            paid_at=paid_at,
        )

        if not user.pro_expires_at or expires_at > subscriptions.utc(user.pro_expires_at):
            user.pro_expires_at = expires_at
        if user.stripe_subscription_id == sub_id or user.pro_level == "free":
            user.pro_level = pro_level

        backend_utils.award_subscription_credits(
            db,
            user,
            pro_level,
            sub_id,
            is_webhook=True,
            paid_at=paid_at,
        )
        generation_priority.grant_pro_priority(db, user)
        db.commit()
        generation_priority.sync_after_payment(db, user.id)
        if created:
            print(f"Processed Stripe subscription invoice {invoice_id} for user {user.id} from event {event_id}")

    elif event_type == "invoice.payment_failed":
        sub_id = _extract_invoice_subscription_id(resource)
        if sub_id:
            user, sub_data = _subscription_context(db, sub_id)
            contract = subscriptions.remember(db, user, sub_id, sub_data)
            subscriptions.select_contract(db, user, contract)
            db.commit()

    return {"status": "success"}
