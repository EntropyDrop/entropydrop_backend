"""Minimal Stripe webhook endpoint for idempotent Checkout payment fulfillment."""
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from requests import RequestException
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

import payment_utils
from config import settings
from credit_payments import STRIPE_SESSION_ID, fulfill_stripe_credit_session
from digital_checkout import ReviewRecorded
from digital_payment_status import fulfillment_charge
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


def _current_digital_session(resource):
    session_id = resource.get("id")
    metadata = resource["metadata"]
    if not isinstance(session_id, str) or not STRIPE_SESSION_ID.fullmatch(session_id):
        raise HTTPException(400, "Invalid digital checkout ID")
    # Stripe events are snapshots. Read current charge data before taking any locks.
    try:
        session = payment_utils.get_stripe_checkout_session_api(
            session_id, expand=["payment_intent.latest_charge"],
        )
    except (payment_utils.StripeNotConfiguredError, TimeoutError, RequestException) as exc:
        raise HTTPException(503, "Payment lookup unavailable") from exc
    if not isinstance(session, dict) or session.get("id") != session_id or session.get("mode") != "payment":
        raise HTTPException(409, "Checkout session mismatch")
    fresh_meta = session.get("metadata") or {}
    if any(fresh_meta.get(k) != metadata.get(k) for k in ("user_id", "kind", "purchase_id")):
        raise HTTPException(409, "Checkout metadata mismatch")
    if session.get("payment_status") != "paid":
        raise HTTPException(503, "Payment is not settled")
    intent_id, _ = fulfillment_charge(session)
    reference = resource.get("payment_intent")
    if isinstance(reference, dict):
        reference = reference.get("id")
    if reference != intent_id:
        raise HTTPException(409, "Payment intent mismatch")
    return session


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

        kind = metadata.get("kind")
        if mode == "payment" and kind in ("credits", "pro_pass", "pro_upgrade"):
            if resource.get("payment_status") != "paid":
                return {"status": "success"}
            session = _current_digital_session(resource)
            try:
                if kind == "credits":
                    fulfill_stripe_credit_session(db, session)
                else:
                    fulfill_stripe_pro_session(db, session, is_webhook=True)
            except ReviewRecorded as outcome:
                return {"status": outcome.state}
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
