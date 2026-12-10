"""Credit purchase / top-up endpoints via Stripe Checkout."""
from decimal import Decimal, InvalidOperation
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

import auth
import backend_utils
from credit_payments import STRIPE_SESSION_ID, fulfill_stripe_credit_session
from database import get_db
import models
from payment_utils import (
    StripeNotConfiguredError,
    append_checkout_return_params,
    create_stripe_checkout_session_api,
    get_stripe_checkout_session_api,
)
from rate_limit import get_authenticated_or_remote_address, limiter

router = APIRouter(prefix="/api/credits", tags=["credits"])

CREDIT_RATE = 10   # $1 USD = 10 credits
MIN_AMOUNT = 5     # minimum $5 USD
MAX_AMOUNT = 200   # maximum $200 USD per top-up


class CreditPurchaseRequest(BaseModel):
    amount: float = Field(..., description="Whole USD dollar amount to purchase ($5 to $200)")
    return_url: Optional[str] = Field(None, description="Trusted return URL after Stripe Checkout")


class CreditCaptureRequest(BaseModel):
    session_id: str = Field(..., description="Stripe Checkout Session ID to confirm")


def _parse_whole_usd_amount(raw_amount: float) -> int:
    if isinstance(raw_amount, bool):
        raise HTTPException(status_code=400, detail="Invalid purchase amount")
    try:
        dec = Decimal(str(raw_amount))
    except (InvalidOperation, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid purchase amount")
    if not dec.is_finite() or dec != dec.to_integral_value():
        raise HTTPException(
            status_code=400,
            detail=f"Purchase amount must be a whole dollar amount between ${MIN_AMOUNT} and ${MAX_AMOUNT} USD",
        )
    dollars = int(dec)
    if dollars < MIN_AMOUNT or dollars > MAX_AMOUNT:
        raise HTTPException(
            status_code=400,
            detail=f"Purchase amount must be between ${MIN_AMOUNT} and ${MAX_AMOUNT} USD",
        )
    return dollars


@router.get("/packages")
def get_credit_packages():
    """Return reference credit packages in USD for the frontend."""
    return [
        {"dollars": 5, "credits": 50},
        {"dollars": 10, "credits": 100},
        {"dollars": 20, "credits": 200},
        {"dollars": 50, "credits": 500},
    ]


@router.post("/purchase")
@limiter.limit(
    "5/minute; 30/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
def purchase_credits(
    request: Request,
    req: CreditPurchaseRequest,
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
        session = create_stripe_checkout_session_api(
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
                            "name": f"EntropyDrop {credits} Credits",
                            "description": f"{credits} digital generation credits ({CREDIT_RATE} credits per $1.00 USD)",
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
            "amount": whole_dollars,
            "credits": credits,
        }
    except StripeNotConfiguredError:
        raise HTTPException(status_code=503, detail="Payment service is not yet configured")
    except HTTPException:
        raise
    except Exception as exc:
        print(f"Error creating Stripe checkout session for credits: {exc}")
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
    session_id = req.session_id.strip()
    if not STRIPE_SESSION_ID.fullmatch(session_id):
        raise HTTPException(status_code=400, detail="Invalid Stripe checkout session ID")

    try:
        session_payload = get_stripe_checkout_session_api(
            session_id,
            expand=["payment_intent.latest_charge"],
        )
    except StripeNotConfiguredError:
        raise HTTPException(status_code=503, detail="Payment service is not yet configured")
    except Exception as exc:
        print(f"Error fetching Stripe checkout session for credits: {exc}")
        raise HTTPException(status_code=500, detail="Failed to fetch payment session")

    return fulfill_stripe_credit_session(db, session_payload, expected_user_id=current_user.id)
