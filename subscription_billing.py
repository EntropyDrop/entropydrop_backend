"""Manual-renewal Pro pass checkout, prorated upgrade, and personal 31-day rolling credit grants."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import math
import re
import uuid

from fastapi import HTTPException

import backend_utils
from account_deletion import ensure_user_writable
from digital_checkout import create_tracked_checkout, lock_purchase, mark_fulfilled, require_review
import generation_priority
import models
import payment_utils

logger = logging.getLogger(__name__)

_STRIPE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,120}$")

PRO_CYCLE_DAYS = 31
UPGRADE_MIN_CENTS = 200  # Minimum $2.00 USD prorated upgrade charge

PRO_PASS_CATALOG: dict[tuple[str, int], dict] = {
    ("pro_plus", 31): {
        "tier": "pro_plus",
        "pro_level": "pro-plus",
        "model_type": "pro-plus-1m",
        "period_label": "1 Month",
        "duration_days": 31,
        "cycles": 1,
        "amount_cents": 800,
        "bonus_credits_per_cycle": 90,
        "name": "EntropyDrop Pro-Plus Membership (1 Month)",
        "description": "1-month (31 days) Pro-Plus membership (one-time USD payment, no auto-renewal) + 90 bonus AI Credits",
    },
    ("pro_plus", 93): {
        "tier": "pro_plus",
        "pro_level": "pro-plus",
        "model_type": "pro-plus-3m",
        "period_label": "3 Months",
        "duration_days": 93,
        "cycles": 3,
        "amount_cents": 2100,
        "bonus_credits_per_cycle": 90,
        "name": "EntropyDrop Pro-Plus Membership (3 Months)",
        "description": "3-month (93 days) Pro-Plus membership (one-time USD payment, no auto-renewal) · 90 bonus AI Credits every 31 days (270 total)",
    },
    ("pro_plus", 372): {
        "tier": "pro_plus",
        "pro_level": "pro-plus",
        "model_type": "pro-plus-1y",
        "period_label": "1 Year",
        "duration_days": 372,
        "cycles": 12,
        "amount_cents": 7600,
        "bonus_credits_per_cycle": 90,
        "name": "EntropyDrop Pro-Plus Membership (1 Year)",
        "description": "1-year (372 days) Pro-Plus membership (one-time USD payment, no auto-renewal) · 90 bonus AI Credits every 31 days (1,080 total)",
    },
    ("pro_max", 31): {
        "tier": "pro_max",
        "pro_level": "pro-max",
        "model_type": "pro-max-1m",
        "period_label": "1 Month",
        "duration_days": 31,
        "cycles": 1,
        "amount_cents": 2000,
        "bonus_credits_per_cycle": 280,
        "name": "EntropyDrop Pro-Max Membership (1 Month)",
        "description": "1-month (31 days) Pro-Max membership (one-time USD payment, no auto-renewal) + 280 bonus AI Credits",
    },
    ("pro_max", 93): {
        "tier": "pro_max",
        "pro_level": "pro-max",
        "model_type": "pro-max-3m",
        "period_label": "3 Months",
        "duration_days": 93,
        "cycles": 3,
        "amount_cents": 5400,
        "bonus_credits_per_cycle": 280,
        "name": "EntropyDrop Pro-Max Membership (3 Months)",
        "description": "3-month (93 days) Pro-Max membership (one-time USD payment, no auto-renewal) · 280 bonus AI Credits every 31 days (840 total)",
    },
    ("pro_max", 372): {
        "tier": "pro_max",
        "pro_level": "pro-max",
        "model_type": "pro-max-1y",
        "period_label": "1 Year",
        "duration_days": 372,
        "cycles": 12,
        "amount_cents": 19200,
        "bonus_credits_per_cycle": 280,
        "name": "EntropyDrop Pro-Max Membership (1 Year)",
        "description": "1-year (372 days) Pro-Max membership (one-time USD payment, no auto-renewal) · 280 bonus AI Credits every 31 days (3,360 total)",
    },
}


def utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def credits_per_cycle_for_level(pro_level: str | None) -> int:
    return 280 if pro_level == "pro-max" else 90


def pro_pass_catalog_response() -> list[dict]:
    items = []
    for (tier, duration_days), plan in PRO_PASS_CATALOG.items():
        items.append(
            {
                "tier": tier,
                "pro_level": plan["pro_level"],
                "duration_days": duration_days,
                "cycles": plan["cycles"],
                "amount_cents": plan["amount_cents"],
                "amount_usd": float((Decimal(plan["amount_cents"]) / Decimal(100)).quantize(Decimal("0.01"))),
                "bonus_credits_per_cycle": plan["bonus_credits_per_cycle"],
                "total_bonus_credits": plan["bonus_credits_per_cycle"] * plan["cycles"],
            }
        )
    return items


def compute_pro_upgrade_quote(user: models.User, *, now: datetime | None = None) -> dict:
    """Compute fair tier-matched prorated upgrade quote from active Pro-Plus to Pro-Max."""
    now = utc(now) or datetime.now(timezone.utc)
    expires_at = utc(user.pro_expires_at)
    if not expires_at or expires_at <= now or user.pro_level != "pro-plus":
        return {
            "eligible": False,
            "fallback_to_new_pass": False,
            "reason": "not_active_pro_plus",
        }

    remaining_seconds = (expires_at - now).total_seconds()
    remaining_days_exact = remaining_seconds / 86400.0
    remaining_days = max(1, math.ceil(remaining_days_exact))

    # Continuous, strictly monotonic piecewise-linear spread across the exact
    # catalog anchor points: (0d, $0) -> (31d, $12) -> (93d, $33) -> (372d, $116)
    # and the 1-year daily spread ($116 / 372d) beyond 372 days.
    spread_1m = 2000 - 800    # 1200 cents at 31d
    spread_3m = 5400 - 2100   # 3300 cents at 93d
    spread_1y = 19200 - 7600  # 11600 cents at 372d
    if remaining_days_exact <= 31.0:
        exact_cents = remaining_days_exact * (spread_1m / 31.0)
    elif remaining_days_exact <= 93.0:
        exact_cents = spread_1m + (remaining_days_exact - 31.0) * ((spread_3m - spread_1m) / 62.0)
    elif remaining_days_exact <= 372.0:
        exact_cents = spread_3m + (remaining_days_exact - 93.0) * ((spread_1y - spread_3m) / 279.0)
    else:
        exact_cents = spread_1y + (remaining_days_exact - 372.0) * (spread_1y / 372.0)

    amount_cents = int(round(exact_cents))
    if amount_cents < UPGRADE_MIN_CENTS:
        return {
            "eligible": False,
            "fallback_to_new_pass": True,
            "remaining_days": remaining_days,
            "expires_at": expires_at.isoformat(),
            "reason": "below_minimum_upgrade_amount",
        }

    next_grant = utc(user.pro_credit_next_grant_at)
    future_cycles = max(0, int(user.pro_credit_grants_remaining or 0))
    if future_cycles > 0 and next_grant and next_grant > now:
        current_cycle_remaining_days = min(
            float(PRO_CYCLE_DAYS),
            max(0.0, (next_grant - now).total_seconds() / 86400.0),
        )
    else:
        current_cycle_remaining_days = min(float(PRO_CYCLE_DAYS), remaining_days_exact)

    # Pro-Max minus Pro-Plus cycle delta: 280 - 90 = 190 credits
    immediate_bonus_credits = max(1, int(round(190.0 * current_cycle_remaining_days / float(PRO_CYCLE_DAYS))))
    amount_usd = float((Decimal(amount_cents) / Decimal(100)).quantize(Decimal("0.01")))
    return {
        "eligible": True,
        "fallback_to_new_pass": False,
        "remaining_days": remaining_days,
        "amount_cents": amount_cents,
        "amount_usd": amount_usd,
        "immediate_bonus_credits": immediate_bonus_credits,
        "future_cycles": future_cycles,
        "expires_at": expires_at.isoformat(),
    }


def _pending_cycles(db, user: models.User) -> list[dict]:
    """Read a locked user's future grants, including pre-attribution schedules."""
    count = int(user.pro_credit_grants_remaining or 0)
    first = utc(user.pro_credit_next_grant_at)
    if count <= 0 or not first:
        return []
    schedule = user.pro_credit_schedule or []
    if len(schedule) == count and schedule[0]["at"] == first.isoformat():
        return list(schedule)

    # Existing schedules were FIFO. Fill the unpaid tail from the newest pass
    # backwards, stopping at a fresh start or an ambiguous historical purchase.
    result = [
        {"at": (first + timedelta(days=i * PRO_CYCLE_DAYS)).isoformat(), "order_id": None}
        for i in range(count)
    ]
    orders = (db.query(models.Order)
              .filter_by(user_id=user.id, order_type="subscription")
              .filter(models.Order.status.in_(("paid", "refund_pending", "partially_refunded", "disputed")))
              .order_by(models.Order.created_at.desc(), models.Order.id.desc()).all())
    end = count
    for purchase in orders:
        if (purchase.payment_review_state or {}).get("pro_reversed"):
            continue
        snapshot = purchase.pro_grant_snapshot or {}
        if snapshot.get("kind") == "upgrade":
            for grant in result[:end]:
                grant.setdefault("upgrade_id", purchase.id)
            continue
        size = snapshot.get("scheduled_cycles")
        if not isinstance(size, int) or size < 0:
            if len(orders) != 1:
                break
            size = count
        start = max(0, end - size)
        for grant in result[start:end]:
            grant["order_id"] = purchase.id
        end = start
        if not end or snapshot.get("kind") != "extension":
            break
    return result


def _save_cycles(user: models.User, grants: list[dict]) -> None:
    user.pro_credit_schedule = grants or None
    user.pro_credit_grants_remaining = len(grants)
    user.pro_credit_next_grant_at = datetime.fromisoformat(grants[0]["at"]) if grants else None


def reverse_pro_cycles(db, user: models.User, order: models.Order) -> None:
    """Void only this payment's pending benefits while holding both row locks."""
    review = dict(order.payment_review_state or {})
    if review.get("pro_reversed") or order.status == "refunded":
        return
    grants = _pending_cycles(db, user)
    kept = []
    for grant in grants:
        if grant["order_id"] == order.id:
            continue
        if grant.get("upgrade_id") == order.id:
            # Refunding the upgrade leaves its underlying Plus grants intact.
            grant = {**grant, "level": "pro-plus"}
            grant.pop("upgrade_id")
        kept.append(grant)
    if any(g["order_id"] is None for g in kept):
        review["pro_schedule_review"] = True
        logger.warning("Unattributed historical grants retained for order %s", order.id)
    _save_cycles(user, kept)
    order.payment_review_state = {**review, "pro_reversed": True}


def award_due_pro_cycle_credits(
    db,
    user: models.User,
    *,
    now: datetime | None = None,
) -> int:
    """Grant any due staggered 31-day Pro pass credit cycles for a locked user row. Caller commits."""
    now = utc(now) or datetime.now(timezone.utc)
    next_grant = utc(user.pro_credit_next_grant_at)
    if not next_grant or next_grant > now or not user.pro_credit_grants_remaining:
        return 0
    total_granted = 0

    grants = _pending_cycles(db, user)
    consumed = 0
    for grant in grants:
        grant_at = datetime.fromisoformat(grant["at"])
        if grant_at > now:
            break

        expires_at = utc(user.pro_expires_at)
        if not expires_at or expires_at <= grant_at or user.pro_level not in ("pro-plus", "pro-max"):
            # Pass revoked or scheduled grant falls at/after expiration — clear stale remaining schedule
            consumed = len(grants)
            break

        level = grant.get("level") or user.pro_level
        cycle_credits = credits_per_cycle_for_level(level)
        cycle_key = f"pro_cycle:{user.id}:{grant_at.isoformat()}"
        granted = backend_utils.award_subscription_credits(
            db,
            user,
            level,
            f"cycle-{grant_at.strftime('%Y%m%d')}",
            is_webhook=False,
            paid_at=grant_at,
            custom_credits=cycle_credits,
            source_label=f"Pro Cycle Grant ({level})",
            idempotency_key=cycle_key,
        )
        if granted:
            total_granted += cycle_credits

        consumed += 1

    if consumed:
        _save_cycles(user, grants[consumed:])
    return total_granted


def process_due_pro_credit_grants(batch_size: int = 50) -> int:
    """Background batch sweep granting due Pro cycle credits for users who have not logged in yet."""
    from database import SessionLocal

    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        user_ids = [
            row[0]
            for row in db.query(models.User.id)
            .filter(
                models.User.deletion_frozen_at.is_(None),
                models.User.pro_credit_grants_remaining > 0,
                models.User.pro_credit_next_grant_at.isnot(None),
                models.User.pro_credit_next_grant_at <= now,
            )
            .order_by(models.User.pro_credit_next_grant_at.asc())
            .limit(batch_size)
            .all()
        ]

    processed = 0
    for user_id in user_ids:
        with SessionLocal() as db:
            try:
                user = db.query(models.User).filter_by(id=user_id).with_for_update().populate_existing().first()
                if not user or user.is_deletion_frozen:
                    continue
                previous_remaining = user.pro_credit_grants_remaining
                award_due_pro_cycle_credits(db, user, now=now)
                if user.pro_credit_grants_remaining != previous_remaining:
                    db.commit()
                    processed += 1
            except Exception:
                db.rollback()
                logger.exception("Failed to grant due Pro cycle credits for user %s", user_id)
    return processed


async def start_pro_credit_grant_job() -> None:
    while True:
        try:
            await asyncio.to_thread(process_due_pro_credit_grants)
        except Exception:
            logger.exception("Unhandled error in Pro credit grant job")
        await asyncio.sleep(300)


def create_pro_pass_checkout(
    db,
    user_id: str,
    tier: str,
    *,
    duration_days: int = 31,
    action: str = "purchase",
    return_url: str | None = None,
    expected_amount_cents: int | None = None,
    expected_credits: int | None = None,
) -> dict:
    """Create a one-time Stripe Checkout Session for a manual Pro pass or prorated Pro-Max upgrade."""
    user = db.query(models.User).filter_by(id=user_id).with_for_update().populate_existing().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    ensure_user_writable(user)
    now = datetime.now(timezone.utc)
    award_due_pro_cycle_credits(db, user, now=now)

    success_url = payment_utils.append_checkout_return_params(
        return_url,
        default_path="/pro",
        include_session_id=True,
    )
    cancel_url = payment_utils.append_checkout_return_params(
        return_url,
        default_path="/pro",
        include_session_id=False,
        checkout_cancelled="1",
    )

    if action == "upgrade":
        if tier != "pro_max":
            raise HTTPException(status_code=400, detail="Only upgrading to Pro-Max is supported")
        quote = compute_pro_upgrade_quote(user, now=now)
        if not quote.get("eligible"):
            if quote.get("fallback_to_new_pass"):
                raise HTTPException(
                    status_code=409,
                    detail="The upgrade difference is below the $2 USD minimum. Purchase a new Pro-Max membership to include your remaining days.",
                )
            raise HTTPException(status_code=409, detail="An active Pro-Plus membership is required to upgrade to Pro-Max.")

        amount_cents = quote["amount_cents"]
        upgrade_credits = quote["immediate_bonus_credits"]
        remaining_days = quote["remaining_days"]
        if (
            (expected_amount_cents is not None and expected_amount_cents != amount_cents)
            or (expected_credits is not None and expected_credits != upgrade_credits)
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "quote_changed",
                    "message": "Upgrade quote changed. Please refresh and try again.",
                    "amount_cents": amount_cents,
                    "credits": upgrade_credits,
                },
            )
        pass_ref = f"pro_upgrade:{user.id}:{remaining_days}d:{uuid.uuid4().hex[:8]}"
        try:
            session = create_tracked_checkout(
                db, payment_utils.create_stripe_checkout_session_api,
                mode="payment",
                success_url=success_url,
                cancel_url=cancel_url,
                client_reference_id=pass_ref,
                customer=user.stripe_customer_id or None,
                customer_email=None if user.stripe_customer_id else user.email,
                line_items=[
                    {
                        "quantity": 1,
                        "price_data": {
                            "currency": "usd",
                            "unit_amount": amount_cents,
                            "product_data": {
                                "name": f"EntropyDrop Upgrade to Pro-Max ({remaining_days} Days Remaining)",
                                "description": (
                                    f"Prorated one-time upgrade for your remaining {remaining_days} Pro-Plus days "
                                    f"(expiration unchanged) + {upgrade_credits} immediate bonus AI Credits"
                                ),
                            },
                        },
                    }
                ],
                metadata={
                    "kind": "pro_upgrade",
                    "user_id": user.id,
                    "from_level": "pro-plus",
                    "to_level": "pro-max",
                    "amount_cents": str(amount_cents),
                    "upgrade_credits": str(upgrade_credits),
                    "remaining_days": str(remaining_days),
                    "quoted_expiry": quote["expires_at"],
                    "quoted_remaining_cycles": str(user.pro_credit_grants_remaining or 0),
                    "quoted_next_grant": utc(user.pro_credit_next_grant_at).isoformat() if user.pro_credit_next_grant_at else "none",
                },
                payment_intent_data={
                    "statement_descriptor_suffix": "PRO",
                    "metadata": {
                        "kind": "pro_upgrade",
                        "user_id": user.id,
                        "to_level": "pro-max",
                    },
                },
            )
        except payment_utils.StripeNotConfiguredError:
            raise HTTPException(status_code=503, detail="Payment service is not yet configured")

        session_id = session.get("id")
        checkout_url = session.get("url")
        if not isinstance(session_id, str) or not checkout_url:
            raise HTTPException(status_code=503, detail="Stripe checkout session URL is unavailable")

        return {
            "checkout_url": checkout_url,
            "session_id": session_id,
            "action": "upgrade",
            "tier": "pro_max",
            "pro_level": "pro-max",
            "amount_cents": amount_cents,
            "amount_usd": quote["amount_usd"],
            "credits": upgrade_credits,
            "immediate_bonus_credits": upgrade_credits,
            "remaining_days": remaining_days,
        }

    plan = PRO_PASS_CATALOG.get((tier, int(duration_days)))
    if not plan:
        raise HTTPException(status_code=400, detail="Invalid Pro pass tier or duration")

    current_exp = utc(user.pro_expires_at)
    is_active = bool(current_exp and current_exp > now and user.pro_level in ("pro-plus", "pro-max"))

    # Rule 1: No downgrade while Pro-Max is active
    if is_active and user.pro_level == "pro-max" and tier == "pro_plus":
        raise HTTPException(
            status_code=409,
            detail="You already have an active Pro-Max membership and cannot downgrade until it expires.",
        )

    # Rule 2: Anti-arbitrage — if active Pro-Plus has >= $2 prorated upgrade value, use prorated upgrade first
    if is_active and user.pro_level == "pro-plus" and tier == "pro_max":
        quote = compute_pro_upgrade_quote(user, now=now)
        if quote.get("eligible"):
            raise HTTPException(
                status_code=409,
                detail="Please upgrade your remaining Pro-Plus days via prorated upgrade first; after upgrading you can extend Pro-Max anytime.",
            )

    immediate_credits = (
        0
        if (is_active and user.pro_level == plan["pro_level"])
        else plan["bonus_credits_per_cycle"]
    )
    if (
        (expected_amount_cents is not None and expected_amount_cents != plan["amount_cents"])
        or (expected_credits is not None and expected_credits != immediate_credits)
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "quote_changed",
                "message": "Upgrade quote changed. Please refresh and try again.",
                "amount_cents": plan["amount_cents"],
                "credits": immediate_credits,
            },
        )

    pass_ref = f"pro_pass:{user.id}:{tier}:{plan['duration_days']}d:{uuid.uuid4().hex[:8]}"
    try:
        session = create_tracked_checkout(
            db, payment_utils.create_stripe_checkout_session_api,
            mode="payment",
            success_url=success_url,
            cancel_url=cancel_url,
            client_reference_id=pass_ref,
            customer=user.stripe_customer_id or None,
            customer_email=None if user.stripe_customer_id else user.email,
            line_items=[
                {
                    "quantity": 1,
                    "price_data": {
                        "currency": "usd",
                        "unit_amount": plan["amount_cents"],
                        "product_data": {
                            "name": plan["name"],
                            "description": plan["description"],
                        },
                    },
                }
            ],
            metadata={
                "kind": "pro_pass",
                "user_id": user.id,
                "tier": tier,
                "pro_level": plan["pro_level"],
                "duration_days": str(plan["duration_days"]),
                "cycles": str(plan["cycles"]),
                "amount_cents": str(plan["amount_cents"]),
            },
            payment_intent_data={
                "statement_descriptor_suffix": "PRO",
                "metadata": {
                    "kind": "pro_pass",
                    "user_id": user.id,
                    "tier": tier,
                    "pro_level": plan["pro_level"],
                    "duration_days": str(plan["duration_days"]),
                },
            },
        )
    except payment_utils.StripeNotConfiguredError:
        raise HTTPException(status_code=503, detail="Payment service is not yet configured")

    session_id = session.get("id")
    checkout_url = session.get("url")
    if not isinstance(session_id, str) or not checkout_url:
        raise HTTPException(status_code=503, detail="Stripe checkout session URL is unavailable")

    return {
        "checkout_url": checkout_url,
        "session_id": session_id,
        "action": "purchase",
        "tier": tier,
        "pro_level": plan["pro_level"],
        "duration_days": plan["duration_days"],
        "cycles": plan["cycles"],
        "amount_cents": plan["amount_cents"],
        "credits": immediate_credits,
    }


def _extract_pi_charge_and_paid_at(session_payload: dict) -> tuple[str | None, str | None, datetime]:
    pi = session_payload.get("payment_intent")
    pi_id = None
    charge_id = None
    paid_ts = None
    if isinstance(pi, dict):
        pi_id = pi.get("id")
        paid_ts = pi.get("created")
        latest_charge = pi.get("latest_charge")
        if isinstance(latest_charge, dict):
            charge_id = latest_charge.get("id")
        elif isinstance(latest_charge, str) and latest_charge:
            charge_id = latest_charge
    elif isinstance(pi, str) and pi:
        pi_id = pi
    if paid_ts is None:
        paid_ts = session_payload.get("created")

    now = datetime.now(timezone.utc)
    paid_at = now
    if paid_ts is not None:
        try:
            paid_at = datetime.fromtimestamp(int(paid_ts), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            paid_at = now
    return pi_id, charge_id, paid_at


def _bind_customer_if_safe(db, user: models.User, session_payload: dict) -> None:
    customer_id = session_payload.get("customer")
    if isinstance(customer_id, dict):
        customer_id = customer_id.get("id")
    if isinstance(customer_id, str) and customer_id and not user.stripe_customer_id:
        conflict = db.query(models.User.id).filter(
            models.User.stripe_customer_id == customer_id,
            models.User.id != user.id,
        ).first()
        if not conflict:
            user.stripe_customer_id = customer_id


def fulfill_stripe_pro_session(
    db,
    session_payload: dict,
    *,
    expected_user_id: str | None = None,
    dispute_cleared: bool = False,
    is_webhook: bool = False,
) -> dict:
    """Idempotently fulfill a paid manual Pro pass (`pro_pass`) or prorated upgrade (`pro_upgrade`)."""
    session_id = str(session_payload.get("id") or "").strip()
    if not _STRIPE_SESSION_ID_RE.fullmatch(session_id):
        raise HTTPException(status_code=400, detail="Invalid Stripe checkout session ID")

    metadata = session_payload.get("metadata") or {}
    kind = metadata.get("kind")
    if session_payload.get("mode") != "payment" or kind not in ("pro_pass", "pro_upgrade"):
        raise HTTPException(status_code=400, detail="Invalid payment details for Pro pass")

    owner_id = str(metadata.get("user_id") or "").strip()
    if not owner_id:
        raise HTTPException(status_code=400, detail="Missing user ID in payment metadata")
    if expected_user_id is not None and owner_id != expected_user_id:
        raise HTTPException(status_code=403, detail="Payment does not belong to current user")

    if session_payload.get("payment_status") != "paid":
        if session_payload.get("status") == "open":
            raise HTTPException(status_code=400, detail="Subscription checkout was not completed")
        raise HTTPException(status_code=409, detail="Pro pass payment is still processing; retry shortly")

    currency = str(session_payload.get("currency") or "").lower()
    try:
        actual_cents = int(session_payload.get("amount_total"))
        expected_cents = int(metadata.get("amount_cents") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid Pro pass payment amount")
    if currency != "usd" or actual_cents <= 0 or actual_cents != expected_cents:
        raise HTTPException(status_code=400, detail="Stripe payment amount or currency mismatch")

    user = db.query(models.User).filter_by(id=owner_id).with_for_update().populate_existing().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    purchase = lock_purchase(db, session_payload, dispute_cleared=dispute_cleared)
    _bind_customer_if_safe(db, user, session_payload)

    existing = (
        db.query(models.Order)
        .filter(models.Order.stripe_checkout_session_id == session_id)
        .first()
    )
    if existing:
        if existing.user_id != owner_id or existing.order_type != "subscription":
            raise HTTPException(409, "Payment already belongs to a different order")
        mark_fulfilled(purchase)
        db.commit()
        return {
            "status": "success",
            "duplicate": True,
            "session_id": session_id,
            "kind": kind,
            "pro_level": user.pro_level,
            "pro_expires_at": user.pro_expires_at.isoformat() if user.pro_expires_at else None,
            "pro_credit_next_grant_at": user.pro_credit_next_grant_at.isoformat() if user.pro_credit_next_grant_at else None,
            "pro_credit_grants_remaining": int(user.pro_credit_grants_remaining or 0),
        }

    ensure_user_writable(user)
    now = datetime.now(timezone.utc)
    award_due_pro_cycle_credits(db, user, now=now)
    pending_cycles = _pending_cycles(db, user)
    pi_id, charge_id, paid_at = _extract_pi_charge_and_paid_at(session_payload)
    amount_usd = float((Decimal(actual_cents) / Decimal(100)).quantize(Decimal("0.01")))

    if kind == "pro_upgrade":
        if purchase:
            expiry = utc(user.pro_expires_at)
            next_grant = utc(user.pro_credit_next_grant_at)
            if (
                user.pro_level != "pro-plus" or not expiry or expiry <= now
                or expiry.isoformat() != metadata["quoted_expiry"]
                or str(user.pro_credit_grants_remaining or 0) != metadata["quoted_remaining_cycles"]
                or (next_grant.isoformat() if next_grant else "none") != metadata["quoted_next_grant"]
            ):
                require_review(db, purchase, "upgrade_quote_changed")
        if metadata.get("to_level") != "pro-max":
            raise HTTPException(status_code=400, detail="Unsupported upgrade target")
        try:
            upgrade_credits = int(metadata.get("upgrade_credits") or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid upgrade credit metadata")
        if upgrade_credits < 0 or upgrade_credits > 190:
            raise HTTPException(status_code=400, detail="Invalid upgrade credit metadata")

        order = models.Order(
            user_id=user.id,
            order_type="subscription",
            pro_grant_snapshot={
                "kind": "upgrade", "immediate_credits": upgrade_credits,
                "scheduled_cycles": int(user.pro_credit_grants_remaining or 0),
            },
            status="paid",
            price=amount_usd,
            shipping_fee=0.0,
            total_price=amount_usd,
            paid_at=paid_at,
            stripe_checkout_session_id=session_id,
            stripe_payment_intent_id=pi_id,
            stripe_charge_id=charge_id,
            goods_status=None,
            address_id=None,
        )
        db.add(order)
        db.flush()
        db.add(
            models.OrderItem(
                order_id=order.id,
                model_type="pro-max-upgrade",
                price=amount_usd,
                skin_url=None,
                refer_log_id=None,
            )
        )

        # Expiration date & personal 31-day cycle schedule remain untouched; future cycles yield 280 credits!
        _save_cycles(user, [{**g, "upgrade_id": order.id, "level": None} for g in pending_cycles])
        user.pro_level = "pro-max"
        if upgrade_credits > 0:
            backend_utils.award_subscription_credits(
                db,
                user,
                "pro-max",
                session_id,
                is_webhook=is_webhook,
                paid_at=paid_at,
                custom_credits=upgrade_credits,
                source_label=f"Pro-Max Upgrade Bonus: {session_id}",
                idempotency_key=f"pro_upgrade:{session_id}",
            )
        generation_priority.grant_pro_priority(db, user)
        mark_fulfilled(purchase)
        db.commit()
        db.refresh(user)
        generation_priority.sync_after_payment(db, user.id)
        return {
            "status": "success",
            "session_id": session_id,
            "kind": "pro_upgrade",
            "pro_level": user.pro_level,
            "pro_expires_at": user.pro_expires_at.isoformat() if user.pro_expires_at else None,
            "credits_awarded": upgrade_credits,
            "pro_credit_next_grant_at": user.pro_credit_next_grant_at.isoformat() if user.pro_credit_next_grant_at else None,
            "pro_credit_grants_remaining": int(user.pro_credit_grants_remaining or 0),
        }

    # Regular manual Pro pass purchase (1 month / 3 months / 1 year -> 31 / 93 / 372 days)
    tier = str(metadata.get("tier") or "").strip()
    try:
        duration_days = int(metadata.get("duration_days") or 31)
        cycles = int(metadata.get("cycles") or 1)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid Pro pass metadata")

    plan = PRO_PASS_CATALOG.get((tier, duration_days))
    if (
        not plan
        or metadata.get("pro_level") != plan["pro_level"]
        or cycles != plan["cycles"]
        or actual_cents != plan["amount_cents"]
    ):
        raise HTTPException(status_code=400, detail="Unsupported Pro pass plan or price mismatch")

    current_exp = utc(user.pro_expires_at)
    is_active = bool(current_exp and current_exp > now and user.pro_level in ("pro-plus", "pro-max"))
    is_same_tier_extension = bool(is_active and user.pro_level == plan["pro_level"])

    if purchase and is_active and not is_same_tier_extension:
        # A different checkout may have activated a conflicting plan meanwhile.
        if user.pro_level == "pro-max" or compute_pro_upgrade_quote(user, now=now).get("eligible"):
            require_review(db, purchase, "pass_tier_changed")

    order = models.Order(
        user_id=user.id,
        order_type="subscription",
        status="paid",
        price=amount_usd,
        shipping_fee=0.0,
        total_price=amount_usd,
        paid_at=paid_at,
        stripe_checkout_session_id=session_id,
        stripe_payment_intent_id=pi_id,
        stripe_charge_id=charge_id,
        goods_status=None,
        address_id=None,
    )
    db.add(order)
    db.flush()
    db.add(
        models.OrderItem(
            order_id=order.id,
            model_type=plan["model_type"],
            price=amount_usd,
            skin_url=None,
            refer_log_id=None,
        )
    )

    order.pro_grant_snapshot = {
        "kind": "extension" if is_same_tier_extension else "initial",
        "immediate_credits": 0 if is_same_tier_extension else plan["bonus_credits_per_cycle"],
        "scheduled_cycles": cycles if is_same_tier_extension else cycles - 1,
    }
    base_time = current_exp if is_active else now
    user.pro_expires_at = base_time + timedelta(days=duration_days)
    if not (is_active and user.pro_level == "pro-max"):
        user.pro_level = plan["pro_level"]

    credits_awarded_now = 0
    if not is_same_tier_extension:
        # New pass or a transition below the minimum upgrade charge.
        # Grant cycle 1 now; later cycles use the personal 31-day schedule.
        granted = backend_utils.award_subscription_credits(
            db,
            user,
            plan["pro_level"],
            session_id,
            is_webhook=is_webhook,
            paid_at=paid_at,
            custom_credits=plan["bonus_credits_per_cycle"],
            idempotency_key=f"subscription:{session_id}:{paid_at.isoformat()}",
        )
        if granted:
            credits_awarded_now = plan["bonus_credits_per_cycle"]
    # Preserve absolute dates across reversals, including gaps between passes.
    first = current_exp if is_same_tier_extension else paid_at + timedelta(days=PRO_CYCLE_DAYS)
    if pending_cycles:
        following = datetime.fromisoformat(pending_cycles[-1]["at"]) + timedelta(days=PRO_CYCLE_DAYS)
        # Keep the rolling anchor across ordinary settlement delays. A gap of
        # an entire cycle can be a reversed extension and must not be filled.
        if first < following + timedelta(days=PRO_CYCLE_DAYS):
            first = following
    pending_cycles.extend(
        {"order_id": order.id, "at": (first + timedelta(days=i * PRO_CYCLE_DAYS)).isoformat()}
        for i in range(order.pro_grant_snapshot["scheduled_cycles"])
    )
    _save_cycles(user, pending_cycles)

    generation_priority.grant_pro_priority(db, user)
    mark_fulfilled(purchase)
    db.commit()
    db.refresh(user)
    generation_priority.sync_after_payment(db, user.id)
    return {
        "status": "success",
        "session_id": session_id,
        "kind": "pro_pass",
        "pro_level": user.pro_level,
        "pro_expires_at": user.pro_expires_at.isoformat() if user.pro_expires_at else None,
        "credits_awarded": credits_awarded_now,
        "pro_credit_next_grant_at": user.pro_credit_next_grant_at.isoformat() if user.pro_credit_next_grant_at else None,
        "pro_credit_grants_remaining": int(user.pro_credit_grants_remaining or 0),
    }
