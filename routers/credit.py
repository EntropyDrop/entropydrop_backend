"""Credit Pack checkout endpoints via Stripe Checkout."""
from decimal import Decimal, InvalidOperation
from typing import Optional
import uuid

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

import auth
import backend_utils
from credit_payments import fulfill_stripe_credit_session
from database import get_db
from digital_checkout import checkout_attempt, create_tracked_checkout, resume_checkout
import models
from payment_utils import (
    StripeNotConfiguredError,
    append_checkout_return_params,
    create_stripe_checkout_session_api,
    get_stripe_checkout_session_api,
)
from rate_limit import get_authenticated_or_remote_address, limiter
from payment_alerts import observe_paid_checkout
from stripe_ids import valid_stripe_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/credits", tags=["credits"])

CREDIT_RATE = 10   # 10 Credits per $1 USD pack tier
CREDIT_PACKAGES = (
    {"dollars": 5, "credits": 50},
    {"dollars": 10, "credits": 100},
    {"dollars": 20, "credits": 200},
    {"dollars": 50, "credits": 500},
)
ALLOWED_PACK_DOLLARS = frozenset(pkg["dollars"] for pkg in CREDIT_PACKAGES)


class CreditPurchaseRequest(BaseModel):
    amount: float = Field(..., description="Fixed USD pack price ($5, $10, $20, or $50)")
    return_url: Optional[str] = Field(None, description="Trusted return URL after Stripe Checkout")


class CreditCaptureRequest(BaseModel):
    session_id: str = Field(..., description="Stripe Checkout Session ID to confirm")


def _parse_whole_usd_amount(raw_amount: float) -> int:
    if isinstance(raw_amount, bool):
        raise HTTPException(status_code=400, detail="Invalid Credit Pack amount")
    try:
        dec = Decimal(str(raw_amount))
    except (InvalidOperation, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid Credit Pack amount")
    if not dec.is_finite() or dec != dec.to_integral_value():
        raise HTTPException(
            status_code=400,
            detail="Invalid Credit Pack. Choose one of the available packs ($5, $10, $20, or $50 USD).",
        )
    dollars = int(dec)
    if dollars not in ALLOWED_PACK_DOLLARS:
        raise HTTPException(
            status_code=400,
            detail="Invalid Credit Pack. Choose one of the available packs ($5, $10, $20, or $50 USD).",
        )
    return dollars


@router.get("/packages")
def get_credit_packages():
    """Return fixed Credit Packs in USD for the frontend."""
    return [dict(pkg) for pkg in CREDIT_PACKAGES]


@router.post("/purchase")
@limiter.limit(
    "5/minute; 30/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
def purchase_credits(
    request: Request,
    req: CreditPurchaseRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Create a Stripe Checkout Session for a digital credit purchase."""
    if not backend_utils.is_payment_enabled():
        raise HTTPException(status_code=503, detail="Payment service is under maintenance")

    whole_dollars = _parse_whole_usd_amount(req.amount)
    credits = whole_dollars * CREDIT_RATE
    amount_cents = whole_dollars * 100

    success_url = append_checkout_return_params(req.return_url, default_path="/credits", include_session_id=True)
    cancel_url = append_checkout_return_params(
        req.return_url,
        default_path="/credits",
        include_session_id=False,
        checkout_cancelled="1",
    )
    purchase_ref = f"credit:{current_user.id}:{credits}:{uuid.uuid4().hex[:8]}"

    try:
        attempt = checkout_attempt(request.headers.get("idempotency-key"), kind="credits",
                                   amount_cents=amount_cents, success_url=success_url)
        replay = resume_checkout(db, current_user.id, attempt)
        if replay is not None:
            return replay
        quote = {"amount": whole_dollars, "credits": credits}
        session = create_tracked_checkout(
            db, create_stripe_checkout_session_api, attempt=attempt, quote=quote,
            mode="payment",
            success_url=success_url,
            cancel_url=cancel_url,
            client_reference_id=purchase_ref,
            customer=current_user.stripe_customer_id or None,
            customer_email=None if current_user.stripe_customer_id else current_user.email,
            line_items=[
                {
                    "quantity": 1,
                    "price_data": {
                        "currency": "usd",
                        "unit_amount": amount_cents,
                        "product_data": {
                            "name": f"EntropyDrop Credit Pack ({credits} Credits)",
                            "description": f"One-time purchase of {credits} Credits for eligible EntropyDrop digital features, including AI generation.",
                        },
                    },
                }
            ],
            metadata={
                "kind": "credits",
                "user_id": current_user.id,
                "credits": str(credits),
                "amount_cents": str(amount_cents),
            },
            payment_intent_data={
                "statement_descriptor_suffix": "CREDITS",
                "metadata": {
                    "kind": "credits",
                    "user_id": current_user.id,
                    "credits": str(credits),
                },
            },
        )
        checkout_url = session.get("url")
        if not session.get("id") or not checkout_url:
            raise RuntimeError("Stripe session missing checkout URL")
        return {
            "session_id": session["id"],
            "checkout_url": checkout_url,
            **quote,
        }
    except StripeNotConfiguredError:
        raise HTTPException(status_code=503, detail="Payment service is not yet configured")
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Credit Checkout creation failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Failed to create payment session")


@router.post("/capture")
@limiter.limit(
    "5/minute; 30/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
def capture_credits(
    request: Request,
    req: CreditCaptureRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Verify a completed Stripe Checkout Session and award credits idempotently."""
    session_id = req.session_id
    if not valid_stripe_id(session_id):
        raise HTTPException(status_code=400, detail="Invalid Stripe checkout session ID")

    try:
        session_payload = get_stripe_checkout_session_api(
            session_id,
            expand=["payment_intent.latest_charge"],
        )
    except StripeNotConfiguredError:
        raise HTTPException(status_code=503, detail="Payment service is not yet configured")
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Credit Checkout retrieval failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Failed to fetch payment session")

    if not isinstance(session_payload, dict) or session_payload.get("id") != session_id:
        raise HTTPException(409, "Checkout session mismatch")
    owner_id = current_user.id
    observe_paid_checkout(db, session_payload, expected_user_id=owner_id)
    return fulfill_stripe_credit_session(db, session_payload, expected_user_id=owner_id)
