"""Minimal Stripe webhook endpoint for idempotent Checkout payment fulfillment."""
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from config import settings
from credit_payments import fulfill_stripe_credit_session
from database import get_db
from order_inventory import lock_order
from rate_limit import limiter
from subscription_billing import fulfill_stripe_pro_session

router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])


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

        if mode == "payment" and metadata.get("kind") in ("pro_pass", "pro_upgrade"):
            if resource.get("payment_status") == "paid":
                fulfill_stripe_pro_session(db, resource, is_webhook=True)
            return {"status": "success"}

        if mode == "payment" and (metadata.get("kind") == "order" or metadata.get("order_id")):
            order_id = metadata.get("order_id") or resource.get("client_reference_id")
            if not order_id or not session_id:
                raise HTTPException(status_code=400, detail="Order identifiers missing in checkout session")
            from routers.order import complete_order_payment

            order = lock_order(db, str(order_id))
            complete_order_payment(db, order, str(session_id))
            return {"status": "success"}

    return {"status": "success"}
