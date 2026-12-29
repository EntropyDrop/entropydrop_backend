"""Manual-renewal Pro pass checkout, prorated upgrade, and personal 31-day rolling credit grants."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
import logging
import math
import re
import uuid

from fastapi import HTTPException
from sqlalchemy.orm import object_session

import backend_utils
from account_deletion import ensure_user_writable
from digital_amounts import digital_amounts, requested_invoice_id
from digital_checkout import (
    checkout_attempt, create_tracked_checkout, lock_purchase, mark_fulfilled, require_review, resume_checkout,
)
import generation_priority
import models
import payment_utils

logger = logging.getLogger(__name__)

_STRIPE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,120}$")

PRO_CYCLE_DAYS = 31
UPGRADE_MIN_CENTS = 200  # Minimum $2.00 USD prorated upgrade charge

PRO_CYCLE_CREDITS = {"pro-plus": 100, "pro-max": 300}
UPGRADE_CYCLE_CREDITS = PRO_CYCLE_CREDITS["pro-max"] - PRO_CYCLE_CREDITS["pro-plus"]


def credits_per_cycle_for_level(pro_level: str | None) -> int:
    """Only paid tiers have an automatic cycle grant."""
    return PRO_CYCLE_CREDITS.get(pro_level, 0)


def _pro_pass(tier: str, days: int, amount_cents: int) -> dict:
    level = tier.replace("_", "-")
    title = level.title()
    period, suffix = {31: ("1 Month", "1m"), 93: ("3 Months", "3m"), 372: ("1 Year", "1y")}[days]
    credits = PRO_CYCLE_CREDITS[level]
    cycles = days // PRO_CYCLE_DAYS
    grant = f"{credits} Credits automatically every {PRO_CYCLE_DAYS} days"
    if cycles > 1:
        grant += f" ({credits * cycles:,} total)"
    return {
        "tier": tier,
        "pro_level": level,
        "model_type": f"{level}-{suffix}",
        "period_label": period,
        "duration_days": days,
        "cycles": cycles,
        "amount_cents": amount_cents,
        "bonus_credits_per_cycle": credits,
        "name": f"EntropyDrop {title} Membership ({period})",
        "description": f"{days} days of {title} (one-time USD payment, no auto-renewal) · {grant}",
    }


PRO_PASS_CATALOG: dict[tuple[str, int], dict] = {
    (tier, days): _pro_pass(tier, days, amount_cents)
    for tier, prices in {
        "pro_plus": {31: 800, 93: 2100, 372: 7600},
        "pro_max": {31: 2000, 93: 5400, 372: 19200},
    }.items()
    for days, amount_cents in prices.items()
}
_PLUS_TERMS = {
    plan["model_type"]: days for (tier, days), plan in PRO_PASS_CATALOG.items() if tier == "pro_plus"
}


def utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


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


def _upgrade_spread(days: int) -> int:
    return (PRO_PASS_CATALOG["pro_max", days]["amount_cents"]
            - PRO_PASS_CATALOG["pro_plus", days]["amount_cents"])


def _days(interval: timedelta) -> Fraction:
    """Keep partial days exact until the combined price is rounded once."""
    return Fraction(interval // timedelta(microseconds=1), 86_400_000_000)


def _unattributed_upgrade_cents(days: Fraction) -> Fraction:
    """Preserve the existing continuous curve for time without a priced pass (e.g. admin grants)."""
    previous_days = previous_spread = 0
    for term in sorted(_PLUS_TERMS.values()):
        spread = _upgrade_spread(term)
        if days <= term:
            return previous_spread + (days - previous_days) * (spread - previous_spread) / (term - previous_days)
        previous_days, previous_spread = term, spread
    return days * previous_spread / previous_days


def _plus_purchases(user: models.User) -> list:
    # Use the same session as the locked user at checkout. A grant queue by
    # itself cannot identify a pass once its last cycle has started.
    db = object_session(user) if isinstance(user, models.User) else None
    if db is None:
        return []
    rows = (
        db.query(models.Order.id, models.Order.pro_grant_snapshot, models.Order.created_at,
                 models.Order.payment_review_state, models.OrderItem.model_type)
        .join(models.OrderItem, models.OrderItem.order_id == models.Order.id)
        .filter(
            models.Order.user_id == user.id,
            models.Order.order_type == "subscription",
            models.Order.status.in_(("paid", "partially_refunded", "refund_pending", "disputed")),
            models.OrderItem.model_type.in_(list(_PLUS_TERMS)),
        )
        .all()
    )
    # Old orders can have identical timestamps. Extensions follow the initial
    # pass, and their pending grant positions preserve their purchase order.
    positions = {g.get("order_id"): i for i, g in enumerate(user.pro_credit_schedule or [])}

    def term_order(row):
        snapshot = row.pro_grant_snapshot or {}
        end = snapshot.get("term_end")
        anchor = utc(datetime.fromisoformat(end)) if end else utc(row.created_at)
        return anchor, snapshot.get("kind") == "extension", positions.get(row.id, -1)

    return sorted(rows, key=term_order, reverse=True)


def _remaining_upgrade_cents(user: models.User, now: datetime, expiry: datetime) -> int:
    """Price each paid Plus term independently, including any prepaid extensions."""
    uncovered = expiry - now
    total = Fraction(0)
    cursor = expiry
    for order in _plus_purchases(user):
        if (order.payment_review_state or {}).get("pro_reversed"):
            continue
        snapshot = order.pro_grant_snapshot or {}
        duration = _PLUS_TERMS[order.model_type]
        if "term_end" in snapshot:
            start = utc(datetime.fromisoformat(snapshot["term_start"]))
            end = utc(datetime.fromisoformat(snapshot["term_end"]))
        else:
            # Work backwards from the known expiry. Paying for an extension
            # early does not start its term on the day of purchase.
            end = cursor
            start = end - timedelta(days=duration)
            if snapshot.get("kind") != "extension" and utc(order.created_at) < start:
                break  # An old paid pass must not price a newer manual grant.
        if end <= now:
            break
        overlap = min(end, cursor) - max(start, now)
        if overlap > timedelta(0):
            spread = snapshot.get("upgrade_spread_cents")
            if spread is None:
                spread = _upgrade_spread(duration)
            total += _days(overlap) * spread / duration
            uncovered -= overlap
            cursor = max(start, now)
        if cursor <= now or snapshot.get("kind") == "initial":
            break

    if uncovered:
        total += _unattributed_upgrade_cents(_days(uncovered))
    return int(total + Fraction(1, 2))  # Round half up only after summing all terms.


def compute_pro_upgrade_quote(user: models.User, *, now: datetime | None = None) -> dict:
    """Quote the original Plus terms at their respective Plus-to-Max price differences."""
    now = utc(now) or datetime.now(timezone.utc)
    expires_at = utc(user.pro_expires_at)
    if not expires_at or expires_at <= now or user.pro_level != "pro-plus":
        return {
            "eligible": False,
            "fallback_to_new_pass": False,
            "reason": "not_active_pro_plus",
        }

    remaining_days_exact = _days(expires_at - now)
    remaining_days = math.ceil(remaining_days_exact)
    amount_cents = _remaining_upgrade_cents(user, now, expires_at)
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
    cycle_end = min(next_grant, expires_at) if future_cycles and next_grant and next_grant > now else expires_at
    current_cycle_remaining_days = min(PRO_CYCLE_DAYS, _days(cycle_end - now))
    immediate_bonus_credits = max(1, round(UPGRADE_CYCLE_CREDITS * current_cycle_remaining_days / PRO_CYCLE_DAYS))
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


def _cycle_key(user_id: str, at: datetime) -> str:
    return f"pro_cycle:{user_id}:{at.isoformat()}"


def _settled_upgrade_cycles(db, user: models.User, quote: dict, now: datetime) -> int | None:
    """Allow normal Plus grants during checkout only when the ledger proves each one."""
    expiry = utc(user.pro_expires_at)
    if (user.pro_level != "pro-plus" or not expiry or expiry <= now
            or expiry.isoformat() != quote.get("quoted_expiry")):
        return None
    try:
        count = int(quote["quoted_remaining_cycles"])
        first = quote["quoted_next_grant"]
        first = utc(datetime.fromisoformat(first)) if first != "none" else None
    except (KeyError, ValueError, TypeError):
        return None
    if count < 0 or bool(count) != bool(first):
        return None

    cycle = timedelta(days=PRO_CYCLE_DAYS)
    elapsed = min(count, 1 + (now - first) // cycle) if first and first <= now else 0
    expected_next = first + elapsed * cycle if elapsed < count else None
    if (count - elapsed != (user.pro_credit_grants_remaining or 0)
            or expected_next != utc(user.pro_credit_next_grant_at)):
        return None
    if not elapsed:
        return 0

    # The worker, a profile request, or this very payment may have posted
    # these grants. Never convert a removed or refunded grant into a top-up.
    keys = [_cycle_key(user.id, first + i * cycle) for i in range(elapsed)]
    received = (db.query(models.CreditLog)
                .filter_by(user_id=user.id, action="subscription_grant", amount=PRO_CYCLE_CREDITS["pro-plus"])
                .filter(models.CreditLog.idempotency_key.in_(keys)).count())
    return elapsed if received == elapsed else None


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
        cycle_key = _cycle_key(user.id, grant_at)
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
    request_key: str | None = None,
) -> dict:
    """Create a one-time Stripe Checkout Session for a manual Pro pass or prorated Pro-Max upgrade."""
    user = db.query(models.User).filter_by(id=user_id).with_for_update().populate_existing().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    ensure_user_writable(user)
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

    attempt = checkout_attempt(request_key, kind="pro", action=action, tier=tier, duration_days=duration_days,
                               expected_amount_cents=expected_amount_cents, expected_credits=expected_credits,
                               success_url=success_url)
    replay = resume_checkout(db, user_id, attempt)
    if replay is not None:
        return replay
    now = datetime.now(timezone.utc)
    award_due_pro_cycle_credits(db, user, now=now)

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
        response_quote = {
            "action": "upgrade", "tier": "pro_max", "pro_level": "pro-max",
            "amount_cents": amount_cents, "amount_usd": quote["amount_usd"],
            "credits": upgrade_credits, "immediate_bonus_credits": upgrade_credits,
            "remaining_days": remaining_days,
        }
        try:
            session = create_tracked_checkout(
                db, payment_utils.create_stripe_checkout_session_api, attempt=attempt, quote=response_quote,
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
                                    f"(expiration unchanged) + {upgrade_credits} immediate bonus Credits"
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
            **response_quote,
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
                "message": "The membership price or included Credits changed. Review the plan and try again.",
                "amount_cents": plan["amount_cents"],
                "credits": immediate_credits,
            },
        )

    pass_ref = f"pro_pass:{user.id}:{tier}:{plan['duration_days']}d:{uuid.uuid4().hex[:8]}"
    response_quote = {
        "action": "purchase", "tier": tier, "pro_level": plan["pro_level"],
        "duration_days": plan["duration_days"], "cycles": plan["cycles"],
        "amount_cents": plan["amount_cents"], "credits": immediate_credits,
    }
    try:
        session = create_tracked_checkout(
            db, payment_utils.create_stripe_checkout_session_api, attempt=attempt, quote=response_quote,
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
        **response_quote,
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

    amounts = digital_amounts(session_payload)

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
    amount_usd = amounts.quoted / 100

    if kind == "pro_upgrade":
        settled_cycles = 0
        if purchase:
            settled_cycles = _settled_upgrade_cycles(db, user, purchase.product, now)
            if settled_cycles is None:
                require_review(db, purchase, "upgrade_quote_changed")
        if metadata.get("to_level") != "pro-max":
            raise HTTPException(status_code=400, detail="Unsupported upgrade target")
        try:
            upgrade_credits = int(metadata.get("upgrade_credits") or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid upgrade credit metadata")
        if upgrade_credits < 0 or upgrade_credits > UPGRADE_CYCLE_CREDITS:
            raise HTTPException(status_code=400, detail="Invalid upgrade credit metadata")

        # Honor the quoted partial cycle, plus the Max-minus-Plus difference
        # for each subsequent period already paid out at the Plus rate.
        upgrade_credits += settled_cycles * UPGRADE_CYCLE_CREDITS
        order = models.Order(
            user_id=user.id,
            order_type="subscription",
            pro_grant_snapshot={
                "kind": "upgrade", "immediate_credits": upgrade_credits,
                "settled_plus_cycles": settled_cycles,
                "scheduled_cycles": int(user.pro_credit_grants_remaining or 0),
            },
            status="paid",
            **amounts.order_fields(),
            shipping_fee=0.0,
            stripe_invoice_id=requested_invoice_id(session_payload),
            paid_at=paid_at,
            stripe_checkout_session_id=session_id,
            stripe_payment_intent_id=pi_id,
            stripe_charge_id=charge_id,
            goods_status=None,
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

        # Keep the existing dates and apply the Pro-Max grant to pending cycles.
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
        or amounts.quoted != plan["amount_cents"]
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
        **amounts.order_fields(),
        shipping_fee=0.0,
        stripe_invoice_id=requested_invoice_id(session_payload),
        paid_at=paid_at,
        stripe_checkout_session_id=session_id,
        stripe_payment_intent_id=pi_id,
        stripe_charge_id=charge_id,
        goods_status=None,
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

    base_time = current_exp if is_active else now
    user.pro_expires_at = base_time + timedelta(days=duration_days)
    order.pro_grant_snapshot = {
        "kind": "extension" if is_same_tier_extension else "initial",
        "immediate_credits": 0 if is_same_tier_extension else plan["bonus_credits_per_cycle"],
        "scheduled_cycles": cycles if is_same_tier_extension else cycles - 1,
        "term_start": base_time.isoformat(),
        "term_end": user.pro_expires_at.isoformat(),
        **({"upgrade_spread_cents": _upgrade_spread(duration_days)} if tier == "pro_plus" else {}),
    }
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
