"""Serialize Stripe subscription contract changes on the owner row; keep external intents durable."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging
import re
import uuid

from fastapi import HTTPException
from sqlalchemy import func

import models
import payment_utils
from subscription_billing import extract_subscription_price_id

logger = logging.getLogger(__name__)
TERMINAL = {"canceled", "incomplete_expired", "expired"}
PROVIDER_STATUSES = TERMINAL | {
    "create_pending",
    "checkout_open",
    "incomplete",
    "trialing",
    "active",
    "past_due",
    "unpaid",
    "paused",
}
_STRIPE_ID_RE = re.compile(r"[A-Za-z0-9_-]{3,120}")


def now():
    return datetime.now(timezone.utc)


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def stripe_time(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(int(value), tz=timezone.utc)
        except (ValueError, OSError):
            return None
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.isdigit():
            return datetime.fromtimestamp(int(raw), tz=timezone.utc)
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def lock_user(db, user_id):
    user = db.query(models.User).filter_by(id=user_id).with_for_update().populate_existing().one()
    db.query(models.StripeSubscription).filter_by(user_id=user_id).populate_existing().all()
    return user


def contracts(db, user):
    if user.stripe_subscription_id and not db.query(models.StripeSubscription).filter_by(
        stripe_subscription_id=user.stripe_subscription_id
    ).first():
        db.add(
            models.StripeSubscription(
                user_id=user.id,
                stripe_subscription_id=user.stripe_subscription_id,
                stripe_customer_id=user.stripe_customer_id,
                status=(user.stripe_subscription_status or "active").lower(),
                created_at=user.created_at or now(),
            )
        )
        db.flush()
    return (
        db.query(models.StripeSubscription)
        .filter_by(user_id=user.id)
        .order_by(models.StripeSubscription.created_at)
        .all()
    )


def display(user, contract):
    if contract.stripe_subscription_id and user.stripe_subscription_id == contract.stripe_subscription_id:
        user.stripe_subscription_status = contract.status
    elif not user.stripe_subscription_id and contract.status in {"checkout_open", "incomplete"}:
        user.stripe_subscription_status = contract.status


def refresh_display(db, user):
    rows = contracts(db, user)
    if any(row.cancel_requested_at and not row.cancelled_at for row in rows):
        user.stripe_subscription_status = "cancellation_pending"
        return
    selected = next(
        (r for r in rows if r.stripe_subscription_id and r.stripe_subscription_id == user.stripe_subscription_id),
        None,
    )
    if selected:
        user.stripe_subscription_status = selected.status
        return
    open_row = next((r for r in reversed(rows) if not r.cancelled_at), None)
    if open_row:
        user.stripe_subscription_status = open_row.status
    elif rows:
        user.stripe_subscription_status = rows[-1].status


def subscription_cancel_at_period_end(db, user: models.User) -> bool:
    if not user.stripe_subscription_id:
        return False
    row = (
        db.query(models.StripeSubscription)
        .filter_by(user_id=user.id, stripe_subscription_id=user.stripe_subscription_id)
        .first()
    )
    return bool(row and row.cancel_at_period_end and row.status not in TERMINAL)


def _subscription_owner_meta(data: dict) -> str | None:
    meta = data.get("metadata") or {}
    if isinstance(meta, dict) and meta.get("user_id"):
        return str(meta["user_id"]).strip()
    if data.get("client_reference_id"):
        return str(data["client_reference_id"]).strip()
    return None


def remember(db, user, sub_id: str, data: dict, *, checkout_session_id: str | None = None):
    if not isinstance(sub_id, str) or not _STRIPE_ID_RE.fullmatch(sub_id):
        raise HTTPException(400, "Invalid subscription ID")
    if data.get("id", sub_id) != sub_id:
        raise HTTPException(409, "Stripe subscription ID mismatch")
    owner_meta = _subscription_owner_meta(data)
    if owner_meta and owner_meta != user.id:
        raise HTTPException(403, "Subscription does not belong to current user")

    status = str(data.get("status") or "").lower()
    if status not in PROVIDER_STATUSES:
        raise HTTPException(503, "Stripe subscription status is unavailable")

    contracts(db, user)
    row = db.query(models.StripeSubscription).filter_by(stripe_subscription_id=sub_id).first()
    if row and row.user_id != user.id:
        raise HTTPException(403, "Subscription is already linked to another user")

    if not row and checkout_session_id:
        candidate = db.query(models.StripeSubscription).filter_by(
            stripe_checkout_session_id=checkout_session_id
        ).first()
        if candidate:
            if candidate.user_id != user.id:
                raise HTTPException(403, "Subscription checkout belongs to another user")
            candidate.stripe_subscription_id = sub_id
            db.flush()
            row = candidate

    if not row:
        row = models.StripeSubscription(
            user_id=user.id,
            stripe_subscription_id=sub_id,
            stripe_checkout_session_id=checkout_session_id,
            status="incomplete",
            created_at=stripe_time(data.get("created")) or now(),
        )
        db.add(row)
        db.flush()

    apply_status(user, row, data, db=db)
    return row


def _bind_customer_if_safe(db, user: models.User, customer_id: str | None):
    if not customer_id or not isinstance(customer_id, str):
        return
    if user.stripe_customer_id == customer_id:
        return
    if not user.stripe_customer_id and db is not None:
        conflict = db.query(models.User.id).filter(
            models.User.stripe_customer_id == customer_id,
            models.User.id != user.id,
        ).first()
        if not conflict:
            user.stripe_customer_id = customer_id


def apply_status(user, row: models.StripeSubscription, data: dict, *, db=None):
    owner_meta = _subscription_owner_meta(data)
    if (row.stripe_subscription_id and data.get("id", row.stripe_subscription_id) != row.stripe_subscription_id) or (
        owner_meta and owner_meta != user.id
    ):
        raise HTTPException(409, "Stripe subscription ownership mismatch")

    status = str(data.get("status") or "").lower()
    if status not in PROVIDER_STATUSES:
        raise HTTPException(503, "Stripe subscription status is unavailable")

    changed_at = (
        stripe_time(data.get("canceled_at"))
        or stripe_time(data.get("ended_at"))
        or stripe_time(data.get("status_update_time"))
        or stripe_time(data.get("created"))
    )
    if row.cancelled_at or (
        status not in TERMINAL
        and changed_at
        and row.provider_updated_at
        and changed_at < utc(row.provider_updated_at)
    ):
        display(user, row)
        return

    price_id, _ = extract_subscription_price_id(data)
    customer = data.get("customer")
    customer_id = customer.get("id") if isinstance(customer, dict) else customer
    if isinstance(customer_id, str) and customer_id:
        row.stripe_customer_id = customer_id
        _bind_customer_if_safe(db, user, customer_id)

    row.status = status
    row.price_id = price_id or row.price_id
    row.cancel_at_period_end = bool(data.get("cancel_at_period_end", row.cancel_at_period_end))
    period_end = stripe_time(data.get("current_period_end"))
    if period_end:
        row.current_period_end = period_end
    row.provider_updated_at = changed_at or row.provider_updated_at

    if status in TERMINAL:
        row.cancelled_at = changed_at or now()
        row.cancel_at_period_end = False
        row.next_check_at = None
        row.last_error = None
    display(user, row)


def request_cancel(row: models.StripeSubscription):
    row.cancel_requested_at = row.cancel_requested_at or now()
    if not row.cancelled_at:
        row.next_check_at = now()


def recover_create(db, user: models.User, row: models.StripeSubscription):
    """Replay the durable Stripe Checkout Session creation within Stripe's 24h idempotency window."""
    if row.stripe_subscription_id or row.stripe_checkout_session_id:
        return row
    if not row.request_id or not row.create_requested_at or now() - utc(row.create_requested_at) >= timedelta(hours=23):
        row.last_error = "creation_requires_manual_reconciliation"
        raise HTTPException(409, "Subscription creation needs payment reconciliation; contact support")

    success_url = payment_utils.append_checkout_return_params(
        row.return_url,
        default_path="/credits",
        include_session_id=True,
    )
    cancel_url = payment_utils.append_checkout_return_params(
        row.return_url,
        default_path="/credits",
        include_session_id=False,
        checkout_cancelled="1",
    )
    session = payment_utils.create_stripe_checkout_session_api(
        mode="subscription",
        success_url=success_url,
        cancel_url=cancel_url,
        client_reference_id=user.id,
        customer=user.stripe_customer_id or None,
        customer_email=None if user.stripe_customer_id else user.email,
        line_items=[{"price": row.price_id, "quantity": 1}],
        metadata={
            "kind": "subscription",
            "user_id": user.id,
            "price_id": str(row.price_id or ""),
        },
        subscription_data={
            "metadata": {
                "user_id": user.id,
                "price_id": str(row.price_id or ""),
            }
        },
        idempotency_key=row.request_id,
    )
    session_id = session.get("id")
    if not isinstance(session_id, str) or not _STRIPE_ID_RE.fullmatch(session_id):
        raise HTTPException(503, "Stripe checkout session ID is unavailable")

    existing = db.query(models.StripeSubscription).filter_by(stripe_checkout_session_id=session_id).first()
    if existing and existing.id != row.id:
        if existing.user_id != user.id:
            raise HTTPException(403, "Subscription checkout belongs to another user")
        request_id, row.request_id = row.request_id, None
        db.flush()
        existing.request_id = request_id
        existing.return_url = row.return_url
        existing.checkout_url = session.get("url") or existing.checkout_url
        existing.create_requested_at = row.create_requested_at
        existing.cancel_requested_at = existing.cancel_requested_at or row.cancel_requested_at
        db.delete(row)
        db.flush()
        row = existing
    else:
        row.stripe_checkout_session_id = session_id
        row.checkout_url = session.get("url") or row.checkout_url
        if row.status == "CREATE_PENDING":
            row.status = "checkout_open"

    sub_ref = session.get("subscription")
    sub_id = sub_ref.get("id") if isinstance(sub_ref, dict) else sub_ref
    if isinstance(sub_id, str) and sub_id:
        row.stripe_subscription_id = sub_id
        sub_data = (
            sub_ref
            if isinstance(sub_ref, dict) and sub_ref.get("status")
            else payment_utils.get_stripe_subscription_api(sub_id, expand=["latest_invoice"])
        )
        apply_status(user, row, sub_data, db=db)

    db.flush()
    return row


def sync_checkout_session(db, user: models.User, row: models.StripeSubscription):
    if row.cancelled_at or row.stripe_subscription_id or not row.stripe_checkout_session_id:
        return row
    session = payment_utils.get_stripe_checkout_session_api(row.stripe_checkout_session_id)
    sub_ref = session.get("subscription")
    sub_id = sub_ref.get("id") if isinstance(sub_ref, dict) else sub_ref
    if isinstance(sub_id, str) and sub_id:
        existing = db.query(models.StripeSubscription).filter_by(stripe_subscription_id=sub_id).first()
        if existing and existing.id != row.id:
            if existing.user_id != user.id:
                raise HTTPException(403, "Subscription belongs to another user")
            existing.stripe_checkout_session_id = existing.stripe_checkout_session_id or row.stripe_checkout_session_id
            existing.cancel_requested_at = existing.cancel_requested_at or row.cancel_requested_at
            db.delete(row)
            db.flush()
            row = existing
        else:
            row.stripe_subscription_id = sub_id
        sub_data = payment_utils.get_stripe_subscription_api(sub_id, expand=["latest_invoice"])
        apply_status(user, row, sub_data, db=db)
    elif session.get("status") == "expired":
        row.status = "expired"
        row.cancelled_at = now()
        row.next_check_at = None
        row.last_error = None
    return row


def cancel_one(db, user: models.User, row: models.StripeSubscription):
    """Caller has persisted cancel intent and holds the user lock. Never report uncertain success."""
    try:
        row = recover_create(db, user, row)
        row = sync_checkout_session(db, user, row)
        if row.cancelled_at:
            return True
        if row.stripe_subscription_id:
            data = payment_utils.get_stripe_subscription_api(row.stripe_subscription_id)
            if data.get("id", row.stripe_subscription_id) != row.stripe_subscription_id:
                raise ValueError("subscription_id_mismatch")
            apply_status(user, row, data, db=db)
            if row.status not in TERMINAL:
                try:
                    cancelled = payment_utils.cancel_stripe_subscription_api(row.stripe_subscription_id)
                except Exception:
                    apply_status(
                        user,
                        row,
                        payment_utils.get_stripe_subscription_api(row.stripe_subscription_id),
                        db=db,
                    )
                    if not row.cancelled_at:
                        raise
                else:
                    apply_status(
                        user,
                        row,
                        cancelled if isinstance(cancelled, dict) and cancelled.get("status") else {"id": row.stripe_subscription_id, "status": "canceled"},
                        db=db,
                    )
        elif row.stripe_checkout_session_id:
            session = payment_utils.get_stripe_checkout_session_api(row.stripe_checkout_session_id)
            if session.get("status") == "open":
                payment_utils.expire_stripe_checkout_session_api(row.stripe_checkout_session_id)
            row.status = "expired"
            row.cancelled_at = now()

        row.last_error = None
        row.next_check_at = None
        return True
    except Exception as exc:
        row.last_error = row.last_error or "cancellation_unconfirmed"
        row.next_check_at = now() + timedelta(minutes=1)
        logger.warning("Subscription cancellation unconfirmed: %s (%s)", row.id, type(exc).__name__)
        return False


def cancel_all(db, user_id: str):
    user = lock_user(db, user_id)
    rows = contracts(db, user)
    user.subscription_cancel_requested_at = now()
    for row in rows:
        request_cancel(row)
    refresh_display(db, user)
    db.commit()  # survives process failure or Stripe timeout
    user = lock_user(db, user_id)
    complete = True
    for row in contracts(db, user):
        if row.cancel_requested_at:
            complete = cancel_one(db, user, row) and complete
    refresh_display(db, user)
    db.commit()
    if not complete:
        raise HTTPException(503, "Cancellation is not yet confirmed by Stripe; we will keep retrying")
    return {"status": "success", "message": "Subscription cancelled successfully"}


def select_contract(db, user: models.User, row: models.StripeSubscription, *, explicit=False):
    """Never displace another live contract; stop duplicate or pre-cancellation subscriptions."""
    cutoff = utc(user.subscription_cancel_requested_at)
    if cutoff and utc(row.created_at) <= cutoff:
        request_cancel(row)
    current = next(
        (r for r in contracts(db, user) if r.stripe_subscription_id and r.stripe_subscription_id == user.stripe_subscription_id),
        None,
    )
    if row.status not in TERMINAL and current and current.id != row.id:
        if not current.cancelled_at and current.stripe_subscription_id:
            apply_status(
                user,
                current,
                payment_utils.get_stripe_subscription_api(current.stripe_subscription_id),
                db=db,
            )
        if current.status not in TERMINAL:
            request_cancel(row)
    if row.cancel_requested_at and not row.cancelled_at:
        user_id, row_id = user.id, row.id
        db.commit()
        user = lock_user(db, user_id)
        row = db.get(models.StripeSubscription, row_id)
        confirmed = cancel_one(db, user, row)
        refresh_display(db, user)
        db.commit()
        user = lock_user(db, user_id)
        if not confirmed:
            raise HTTPException(503, "Subscription cancellation is pending confirmation")
    if row.cancel_requested_at:
        refresh_display(db, user)
        return False
    if (
        not current
        or current.id == row.id
        or (
            row.status not in TERMINAL
            and current.status in TERMINAL
            and (explicit or utc(row.created_at) > utc(current.created_at))
        )
    ):
        if row.stripe_subscription_id:
            user.stripe_subscription_id = row.stripe_subscription_id
        display(user, row)
    refresh_display(db, user)
    return row.status not in TERMINAL


def create_checkout(db, user_id: str, price_id: str, return_url: str):
    if not price_id:
        raise HTTPException(503, "Subscription plan is not configured")
    validated_return_url = payment_utils.validate_return_url(return_url, default_path="/credits")

    user = lock_user(db, user_id)
    rows = contracts(db, user)
    for row in rows:
        if row.cancel_requested_at and not row.cancelled_at:
            raise HTTPException(409, "Previous subscription cancellation is still being confirmed")
        if not row.stripe_subscription_id and not row.stripe_checkout_session_id:
            row = recover_create(db, user, row)
        if row.stripe_checkout_session_id and not row.stripe_subscription_id and not row.cancelled_at:
            row = sync_checkout_session(db, user, row)
        if row.stripe_subscription_id and not row.cancelled_at:
            apply_status(
                user,
                row,
                payment_utils.get_stripe_subscription_api(row.stripe_subscription_id, expand=["latest_invoice"]),
                db=db,
            )

    rows = contracts(db, user)
    live = [row for row in rows if not row.cancelled_at]
    if len(live) > 1:
        db.commit()
        raise HTTPException(409, "Multiple subscriptions found; cancel existing subscriptions before subscribing again")
    row = live[0] if live else None

    if row and row.stripe_subscription_id and row.status in {"active", "trialing", "past_due", "unpaid", "paused"}:
        user.stripe_subscription_id = row.stripe_subscription_id
        display(user, row)
        if row.status != "active":
            db.commit()
            raise HTTPException(409, "Cancel the existing subscription before starting another")
        if row.price_id == price_id:
            db.commit()
            raise HTTPException(409, "Subscription is already active; refresh your account")

        current_sub = payment_utils.get_stripe_subscription_api(row.stripe_subscription_id)
        _, item_id = extract_subscription_price_id(current_sub)
        updated_sub = payment_utils.modify_stripe_subscription_api(
            row.stripe_subscription_id,
            price_id=price_id,
            subscription_item_id=item_id,
            proration_behavior="always_invoice",
            payment_behavior="pending_if_incomplete",
            metadata={"user_id": user.id, "price_id": price_id},
            expand=["latest_invoice"],
        )
        apply_status(user, row, updated_sub, db=db)
        db.commit()
        latest_invoice = updated_sub.get("latest_invoice")
        if isinstance(latest_invoice, dict) and latest_invoice.get("status") != "paid" and latest_invoice.get("hosted_invoice_url"):
            return {
                "checkout_url": latest_invoice["hosted_invoice_url"],
                "subscription_id": row.stripe_subscription_id,
                "session_id": None,
            }
        return {
            "upgraded": True,
            "subscription_id": row.stripe_subscription_id,
            "checkout_url": None,
            "session_id": None,
        }

    if row and row.status == "checkout_open" and not row.stripe_subscription_id and row.price_id != price_id:
        # Expire the abandoned uncompleted checkout session before starting the new tier.
        if row.stripe_checkout_session_id:
            payment_utils.expire_stripe_checkout_session_api(row.stripe_checkout_session_id)
        row.status = "expired"
        row.cancelled_at = now()
        db.flush()
        row = None
    elif row and row.price_id != price_id:
        db.commit()
        raise HTTPException(409, "Finish or cancel the existing subscription checkout before changing plans")

    if not row:
        row = models.StripeSubscription(
            user_id=user.id,
            price_id=price_id,
            request_id=str(uuid.uuid4()),
            return_url=validated_return_url,
            created_at=now(),
            create_requested_at=now(),
        )
        db.add(row)
        db.flush()

    row_id = row.id
    db.commit()  # reserve the idempotency request ID BEFORE contacting Stripe
    user = lock_user(db, user_id)
    row = db.get(models.StripeSubscription, row_id)
    try:
        row = recover_create(db, user, row)
        if not select_contract(db, user, row, explicit=True):
            db.commit()
            raise HTTPException(409, "This checkout was cancelled; start a new subscription")
        db.commit()
        if not row.checkout_url:
            raise HTTPException(409, "Subscription checkout is pending; refresh your account")
        return {
            "checkout_url": row.checkout_url,
            "session_id": row.stripe_checkout_session_id,
            "subscription_id": row.stripe_subscription_id,
        }
    except payment_utils.StripeNotConfiguredError:
        db.rollback()
        raise HTTPException(503, "Payment service is not yet configured")
    except HTTPException:
        db.commit()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(503, "Subscription creation is unconfirmed; retry the same checkout shortly")


def reconcile_cancellations():
    from database import SessionLocal

    with SessionLocal() as db:
        user_ids = [
            r[0]
            for r in db.query(models.StripeSubscription.user_id)
            .filter(
                models.StripeSubscription.cancel_requested_at.isnot(None),
                models.StripeSubscription.cancelled_at.is_(None),
                models.StripeSubscription.next_check_at <= now(),
            )
            .group_by(models.StripeSubscription.user_id)
            .order_by(func.min(models.StripeSubscription.next_check_at))
            .limit(20)
            .all()
        ]
    for user_id in user_ids:
        with SessionLocal() as db:
            try:
                user = lock_user(db, user_id)
                for row in contracts(db, user):
                    if row.cancel_requested_at and not row.cancelled_at:
                        cancel_one(db, user, row)
                refresh_display(db, user)
                db.commit()
            except Exception:
                db.rollback()
                logger.exception("Subscription cancellation reconciliation failed for user %s", user_id)


async def start_subscription_reconciliation_job():
    while True:
        await asyncio.to_thread(reconcile_cancellations)
        await asyncio.sleep(60)
