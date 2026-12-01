"""Credit purchase / top-up endpoints."""
from credit_balance import lock_balance
from credit_payments import PAYPAL_CREDIT_SOURCE, PAYPAL_ORDER_ID, verified_credit_order
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import Optional
import uuid

from database import get_db
import models
import auth
import backend_utils
from payment_utils import create_paypal_order_api, capture_paypal_order_api, get_paypal_order_api
from rate_limit import limiter, get_authenticated_or_remote_address

router = APIRouter(prefix="/api/credits", tags=["credits"])

CREDIT_RATE = 10  # 1 USD = 10 credits
MIN_AMOUNT = 1    # minimum $1


class CreditPurchaseRequest(BaseModel):
    amount: float = Field(..., description="Dollar amount to purchase")
    return_url: Optional[str] = Field(None, description="URL to redirect after PayPal approval")


class CreditCaptureRequest(BaseModel):
    paypal_order_id: str = Field(..., description="PayPal order ID to capture")


@router.get("/packages")
def get_credit_packages():
    """Return reference credit packages for the frontend."""
    return [
        {"dollars": 1, "credits": 10},
        {"dollars": 5, "credits": 50},
        {"dollars": 10, "credits": 100},
        {"dollars": 20, "credits": 200},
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
    """Create a PayPal order for a credit purchase."""
    if not backend_utils.is_payment_enabled():
        raise HTTPException(status_code=503, detail="Payment service is under maintenance")

    if req.amount < MIN_AMOUNT:
        raise HTTPException(status_code=400, detail=f"Minimum purchase amount is ${MIN_AMOUNT}")

    credits = int(req.amount * CREDIT_RATE)

    # Bind the user and credit amount into the PayPal order custom_id
    purchase_id = f"credit:{current_user.id}:{credits}:{uuid.uuid4().hex[:8]}"

    try:
        paypal_order = create_paypal_order_api(
            req.amount,
            purchase_id,
            return_url=req.return_url,
            cancel_url=req.return_url,  # same URL, page will check params
        )

        # Extract approval URL from PayPal response
        approval_url = None
        for link in paypal_order.get("links", []):
            if link.get("rel") == "approve":
                approval_url = link.get("href")
                break

        return {
            "paypal_order_id": paypal_order["id"],
            "approval_url": approval_url or f"https://www.paypal.com/checkoutnow?token={paypal_order['id']}",
            "amount": req.amount,
            "credits": credits,
        }
    except Exception as e:
        print(f"Error creating PayPal order for credits: {e}")
        raise HTTPException(status_code=500, detail="Failed to create payment order")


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
    """Capture a PayPal order and award credits."""
    paypal_order_id = req.paypal_order_id.strip()
    if not PAYPAL_ORDER_ID.fullmatch(paypal_order_id):
        raise HTTPException(status_code=400, detail="Invalid PayPal order ID")

    # Fetch the PayPal order to verify it and extract metadata
    try:
        paypal_order = get_paypal_order_api(paypal_order_id)
    except Exception as e:
        print(f"Error fetching PayPal order for credits: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch payment order")

    # Extract custom_id from purchase unit
    purchase_units = paypal_order.get("purchase_units") or []
    if not purchase_units:
        raise HTTPException(status_code=400, detail="PayPal order is missing purchase units")
    unit = purchase_units[0]
    custom_id = unit.get("custom_id", "")

    # Parse and validate credit amount from custom_id: credit:{user_id}:{credits}:{random}
    if not custom_id or not custom_id.startswith("credit:"):
        raise HTTPException(status_code=400, detail="Invalid payment details for credit purchase")

    parts = custom_id.split(":")
    if len(parts) < 3:
        raise HTTPException(status_code=400, detail="Invalid payment custom ID format")

    try:
        credits_to_award = int(parts[2])
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid credit amount in payment custom ID")

    # Verify ownership
    if parts[1] != current_user.id:
        raise HTTPException(status_code=403, detail="Payment does not belong to this user")

    # Check payment status and capture if needed
    status = paypal_order.get("status")
    if status == "APPROVED":
        try:
            paypal_order = capture_paypal_order_api(paypal_order_id)
        except Exception as e:
            print(f"Error capturing PayPal order for credits: {e}")
            raise HTTPException(status_code=500, detail="Failed to capture payment")

    # Verify capture is completed
    capture_completed = False
    if paypal_order.get("status") == "COMPLETED":
        capture_completed = True
    else:
        captured_units = paypal_order.get("purchase_units") or [{}]
        captures = (captured_units[0].get("payments") or {}).get("captures") or []
        if captures and captures[0].get("status") == "COMPLETED":
            capture_completed = True

    if not capture_completed:
        raise HTTPException(status_code=400, detail="Payment not completed")

    lock_balance(db, current_user)
    # Check for duplicate capture (idempotency)
    existing = (
        db.query(models.CreditLog)
        .filter(
            models.CreditLog.user_id == current_user.id,
            models.CreditLog.action == "purchase",
            models.CreditLog.source == f"{PAYPAL_CREDIT_SOURCE}{paypal_order_id}",
        )
        .first()
    )
    if existing:
        return {
            "credits_awarded": existing.amount,
            "new_balance": current_user.credits,
            "duplicate": True,
        }

    # Award credits
    current_user.credits = (current_user.credits or 0) + credits_to_award

    # Create credit log
    log = models.CreditLog(
        user_id=current_user.id,
        amount=credits_to_award,
        action="purchase",
        source=f"{PAYPAL_CREDIT_SOURCE}{paypal_order_id}",
    )
    db.add(log)
    db.flush()
    payment = verified_credit_order(paypal_order, log)
    if payment:
        db.add(payment)
    db.commit()
    db.refresh(current_user)

    return {
        "credits_awarded": credits_to_award,
        "new_balance": current_user.credits,
    }


YOUTUBE_REWARD_CREDITS = 5
YOUTUBE_CHANNEL_URL = "https://www.youtube.com/@EntropyDrop?sub_confirmation=1"
YOUTUBE_TASK_IDEMPOTENCY_PREFIX = "reward:youtube_subscribe:"


@router.get("/tasks/youtube-subscription")
def get_youtube_subscription_task_status(
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(auth.get_current_user_optional),
):
    """Check whether the current user has already claimed the YouTube subscription reward."""
    claimed = False
    if current_user:
        idempotency_key = f"{YOUTUBE_TASK_IDEMPOTENCY_PREFIX}{current_user.id}"
        existing = (
            db.query(models.CreditLog)
            .filter(
                models.CreditLog.user_id == current_user.id,
                models.CreditLog.idempotency_key == idempotency_key,
            )
            .first()
        )
        if existing:
            claimed = True

    return {
        "claimed": claimed,
        "reward_credits": YOUTUBE_REWARD_CREDITS,
        "channel_url": YOUTUBE_CHANNEL_URL,
    }


@router.post("/tasks/youtube-subscription/claim")
@limiter.limit(
    "10/minute; 60/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
def claim_youtube_subscription_reward(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Claim the one-time YouTube subscription reward of 5 credits."""
    lock_balance(db, current_user)

    idempotency_key = f"{YOUTUBE_TASK_IDEMPOTENCY_PREFIX}{current_user.id}"
    existing = (
        db.query(models.CreditLog)
        .filter(
            models.CreditLog.user_id == current_user.id,
            models.CreditLog.idempotency_key == idempotency_key,
        )
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=400,
            detail="YouTube subscription reward has already been claimed",
        )

    # Award credits
    current_user.credits = (current_user.credits or 0) + YOUTUBE_REWARD_CREDITS

    # Record credit log
    log = models.CreditLog(
        user_id=current_user.id,
        amount=YOUTUBE_REWARD_CREDITS,
        action="system_gift",
        source="YouTube: @EntropyDrop",
        idempotency_key=idempotency_key,
    )
    db.add(log)
    db.flush()

    # Record forum notification for mailbox
    notif = models.ForumNotification(
        user_id=current_user.id,
        sender_id=None,
        type="system_gift",
        post_id=log.id,
        comment_id=str(YOUTUBE_REWARD_CREDITS),
        action_url="https://www.youtube.com/@EntropyDrop",
        is_read=False,
    )
    db.add(notif)

    db.commit()
    db.refresh(current_user)

    return {
        "status": "success",
        "credits_awarded": YOUTUBE_REWARD_CREDITS,
        "new_balance": current_user.credits,
    }

