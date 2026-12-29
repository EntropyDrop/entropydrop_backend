"""Durable, admin-only alerts for paid digital purchases that still need delivery."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import func

from config import settings
from models import DigitalCheckout, ForumNotification, User
from stripe_ids import valid_stripe_id

logger = logging.getLogger(__name__)
ALERT_DELAY = timedelta(minutes=5)
UNDELIVERED = ("creating", "pending", "manual_review")


def observe_paid_checkout(db, session, *, expected_user_id=None, now=None):
    """Call only at a verified Stripe boundary, before starting a grant transaction.

    Save the first paid observation independently. A failed API lookup or a rolled
    back grant must not erase it. This observation never authorizes a grant.
    """
    meta = session.get("metadata")
    if (session.get("mode") != "payment" or session.get("payment_status") != "paid"
            or not valid_stripe_id(session.get("id")) or not isinstance(meta, dict)
            or not isinstance(meta.get("purchase_id"), str) or not meta["purchase_id"]
            or (expected_user_id is not None and meta.get("user_id") != expected_user_id)):
        return
    purchase = db.query(DigitalCheckout).filter_by(id=meta["purchase_id"]).with_for_update().populate_existing().first()
    if (purchase and purchase.state in (*UNDELIVERED, "expired", "failed") and purchase.paid_observed_at is None
            and purchase.user_id == meta.get("user_id") and purchase.product.get("kind") == meta.get("kind")
            and purchase.stripe_checkout_session_id in (None, session["id"])
            and (purchase.stripe_checkout_session_id is not None
                 or all(meta.get(k) == v for k, v in purchase.product.items()))):
        purchase.paid_observed_at = now or datetime.now(timezone.utc)
        if purchase.stripe_checkout_session_id is None:
            # The signed snapshot can precede the POST response. Do not replay creation.
            purchase.stripe_checkout_session_id = session["id"]
            purchase.creation_params = None
            if purchase.state == "creating":
                purchase.state = "pending"
        if purchase.state in ("expired", "failed"):
            purchase.state, purchase.last_error = "manual_review", "late_payment"
    db.commit()  # release before provider I/O or acquiring the owner lock


def overdue_checkouts(db, now):
    return db.query(DigitalCheckout).filter(
        DigitalCheckout.paid_observed_at <= now - ALERT_DELAY,
        DigitalCheckout.state.in_(UNDELIVERED),
    )


def alert_paid_checkouts(*, now=None, batch_size=50):
    """One notification per purchase and configured admin, even across worker restarts."""
    from database import SessionLocal

    now = now or datetime.now(timezone.utc)
    with SessionLocal() as db:
        rows = (overdue_checkouts(db, now).filter(DigitalCheckout.alert_sent_at.is_(None))
                .order_by(DigitalCheckout.paid_observed_at, DigitalCheckout.id)
                .limit(batch_size).with_for_update(skip_locked=True).all())
        if not rows:
            return 0
        emails = {email.strip().lower() for email in settings.ADMIN_EMAILS.split(",") if email.strip()}
        recipients = db.query(User.id).filter(func.lower(User.email).in_(emails)).all() if emails else []
        for row in rows:
            for (admin_id,) in recipients:
                db.add(ForumNotification(
                    user_id=admin_id, type="digital_payment_overdue",
                    event_key=f"paid-checkout:{row.id}:{admin_id}",
                ))
            row.alert_sent_at = now
        db.commit()
        # No customer identifiers, bearer URLs, event contents or payment details in logs.
        logger.error("digital_payment_overdue count=%d admins=%d", len(rows), len(recipients))
        return len(rows)


async def start_payment_alert_job():
    # Run independently of the provider reconciliation queue and its network timeouts.
    while True:
        try:
            await asyncio.to_thread(alert_paid_checkouts)
        except Exception:
            logger.exception("Failed to check unfulfilled digital payments")
        await asyncio.sleep(60)
