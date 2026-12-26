"""Track digital purchases independently of the browser, webhook and paid orders."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging
import uuid

from fastapi import HTTPException
from requests import HTTPError

from account_deletion import ensure_user_writable
from config import settings
from digital_payment_status import fulfillment_charge
from models import DigitalCheckout, User
from order_inventory import checkout_closed_unpaid
import payment_utils

logger = logging.getLogger(__name__)
ACTIVE = ("creating", "pending")
CREATE_RETRY_WINDOW = timedelta(hours=6)


def _locked(db, purchase_id):
    return db.query(DigitalCheckout).filter_by(id=purchase_id).with_for_update().populate_existing().one()


def _bind(db, purchase_id, session):
    session_id = session.get("id")
    if not isinstance(session_id, str) or not session_id or len(session_id) > 120:
        raise HTTPException(503, "Payment service returned an invalid checkout ID")
    purchase = _locked(db, purchase_id)
    if purchase.stripe_checkout_session_id not in (None, session_id):
        raise HTTPException(409, "Checkout ID changed during creation")
    if purchase.state == "creating":  # a webhook can arrive before this response
        purchase.stripe_checkout_session_id = session_id
        purchase.creation_params = None
        purchase.state = "pending"
        purchase.attempts = 0
        purchase.last_error = None
    db.commit()
    return session_id


def create_tracked_checkout(db, create_session, **params):
    """Commit the exact request and its stable key before making the network call."""
    owner = db.get(User, params["metadata"]["user_id"])
    if owner is None:
        raise HTTPException(404, "User not found")
    db.refresh(owner, attribute_names=["deletion_frozen_at"], with_for_update=True)
    ensure_user_writable(owner)
    purchase_id = uuid.uuid4().hex
    params["metadata"] = dict(params["metadata"], purchase_id=purchase_id)
    params["idempotency_key"] = f"digital:{purchase_id}"
    params["consent_collection"] = {"terms_of_service": "required"} if settings.STRIPE_REQUIRE_TOS_CONSENT else {}
    now = datetime.now(timezone.utc)
    db.add(DigitalCheckout(
        id=purchase_id, user_id=owner.id, product=params["metadata"],
        creation_params=params, state="creating", created_at=now,
        next_check_at=now + timedelta(minutes=1),
    ))
    db.commit()
    try:
        session = create_session(**params)
    except (payment_utils.StripeNotConfiguredError, HTTPError) as exc:
        # A lost response or a transient provider error still needs reconciliation.
        if isinstance(exc, payment_utils.StripeNotConfiguredError) or (
            exc.response is not None and exc.response.status_code in (400, 401, 403, 404, 422)
        ):
            _finish(db, purchase_id, "failed", "create_rejected")
        raise
    _bind(db, purchase_id, session)
    return session


def _finish(db, purchase_id, state, error=None):
    purchase = _locked(db, purchase_id)
    if purchase.state in ACTIVE:
        purchase.state = state
        purchase.creation_params = None
        purchase.last_error = error
    db.commit()


class ReviewRecorded(HTTPException):
    """Only a durable review outcome may be acknowledged by the webhook."""

    def __init__(self, state="manual_review"):
        self.state = state
        super().__init__(409, "Payment requires manual review." if state == "manual_review" else "Payment already closed.")


def require_review(db, purchase, reason):
    """Stop automatic attempts while retaining the payment for manual action."""
    purchase.state = "manual_review"
    purchase.last_error = reason
    db.commit()
    raise ReviewRecorded()


def lock_purchase(db, session, *, dispute_cleared=False):
    """Caller holds the user lock. Legacy checkouts predate purchase IDs."""
    meta = session["metadata"]
    purchase_id = meta.get("purchase_id")
    query = db.query(DigitalCheckout)
    if purchase_id:
        query = query.filter_by(id=purchase_id)
    else:
        query = query.filter_by(stripe_checkout_session_id=session["id"])
    purchase = query.with_for_update().populate_existing().first()
    intent = session.get("payment_intent")
    charge = intent.get("latest_charge") if isinstance(intent, dict) else None
    reversed_charge = isinstance(charge, dict) and (
        (charge.get("disputed") and not dispute_cleared) or charge.get("refunded") or charge.get("amount_refunded")
    )
    if not purchase and not purchase_id:
        if reversed_charge:
            raise HTTPException(409, "Legacy payment requires manual review")
        return None
    if (
        not purchase or purchase.stripe_checkout_session_id not in (None, session["id"])
        or purchase.user_id != meta["user_id"]
        or any(meta.get(key) != value for key, value in purchase.product.items())
    ):
        raise HTTPException(409, "Checkout does not match the recorded purchase")
    # A delayed signed event can resolve a previously lost creation response.
    if purchase.state == "manual_review":
        if purchase.last_error != "create_outcome_unknown":
            raise ReviewRecorded()
    elif purchase.state in ("refunded", "dispute_lost") and purchase.review_history:
        raise ReviewRecorded(purchase.state)
    elif purchase.state not in (*ACTIVE, "fulfilled"):
        if purchase.state == "failed" and purchase.last_error == "no_session_confirmed":
            # A late payment takes precedence over the operator's earlier negative lookup.
            purchase.stripe_checkout_session_id = session["id"]
            require_review(db, purchase, "late_payment")
        raise HTTPException(409, "Checkout is closed")
    purchase.stripe_checkout_session_id = session["id"]
    purchase.creation_params = None
    if purchase.state != "fulfilled":
        fulfillment_charge(session)
        if reversed_charge:
            require_review(db, purchase, "refund_or_dispute")
    return purchase


def mark_fulfilled(purchase):
    """Commit this transition in the transaction that grants the entitlement."""
    if purchase is not None:
        purchase.state = "fulfilled"
        purchase.last_error = None


def _check_one(db, purchase_id, now):
    purchase = _locked(db, purchase_id)
    next_check = purchase.next_check_at
    if next_check.tzinfo is None:
        next_check = next_check.replace(tzinfo=timezone.utc)
    if purchase.state not in ACTIVE or next_check > now:
        db.rollback()
        return
    session_id, params = purchase.stripe_checkout_session_id, purchase.creation_params
    user_id, kind = purchase.user_id, purchase.product["kind"]
    created_at = purchase.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    # Release all locks before Stripe I/O. A crash cannot strand this row.
    purchase.attempts += 1
    purchase.next_check_at = now + timedelta(minutes=min(2 ** min(purchase.attempts - 1, 4), 15))
    db.commit()

    if not session_id:
        if not params or now - created_at >= CREATE_RETRY_WINDOW:
            _finish(db, purchase_id, "manual_review", "create_outcome_unknown")
            return
        import backend_utils
        if not backend_utils.is_payment_enabled():
            return
        session_id = _bind(db, purchase_id, payment_utils.create_stripe_checkout_session_api(**params))

    session = payment_utils.get_stripe_checkout_session_api(session_id, expand=["payment_intent.latest_charge"])
    if session.get("id") != session_id or (session.get("metadata") or {}).get("purchase_id") != purchase_id:
        _finish(db, purchase_id, "manual_review", "session_mismatch")
    elif session.get("payment_status") == "paid":
        if kind == "credits":
            from credit_payments import fulfill_stripe_credit_session
            fulfill_stripe_credit_session(db, session, expected_user_id=user_id)
        else:
            from subscription_billing import fulfill_stripe_pro_session
            fulfill_stripe_pro_session(db, session, expected_user_id=user_id)
    elif checkout_closed_unpaid(session):
        _finish(db, purchase_id, "expired")


def reconcile_digital_checkouts(batch_size=50, *, now=None):
    from database import SessionLocal

    now = now or datetime.now(timezone.utc)
    with SessionLocal() as db:
        ids = db.query(DigitalCheckout.id).filter(
            DigitalCheckout.state.in_(ACTIVE), DigitalCheckout.next_check_at <= now,
        ).order_by(DigitalCheckout.next_check_at, DigitalCheckout.id).limit(batch_size).all()
    for (purchase_id,) in ids:
        with SessionLocal() as db:
            try:
                _check_one(db, purchase_id, now)
            except HTTPException as exc:
                db.rollback()
                if exc.status_code in (400, 403, 404, 409):
                    _finish(db, purchase_id, "manual_review", "fulfillment_conflict")
                else:
                    logger.warning("Will retry checkout %s (HTTP %s)", purchase_id, exc.status_code)
            except HTTPError as exc:
                db.rollback()
                if exc.response is not None and exc.response.status_code in (400, 404, 422):
                    _finish(db, purchase_id, "manual_review", "provider_lookup_failed")
                else:
                    logger.warning("Will retry checkout %s after provider error", purchase_id)
            except Exception as exc:
                db.rollback()
                logger.warning("Will retry checkout %s (%s)", purchase_id, type(exc).__name__)


async def start_digital_checkout_job():
    while True:
        try:
            await asyncio.to_thread(reconcile_digital_checkouts)
        except Exception:
            logger.exception("Unhandled error in digital checkout reconciliation job")
        await asyncio.sleep(60)
