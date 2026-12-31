"""Track digital purchases independently of the browser, webhook and paid orders."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
import uuid

from fastapi import HTTPException
from requests import HTTPError, RequestException

from account_deletion import ensure_user_writable
from config import settings
from digital_payment_status import fulfillment_charge
from models import DigitalCheckout, User
from order_inventory import checkout_closed_unpaid
import payment_utils
from payment_alerts import observe_paid_checkout
from stripe_ids import valid_stripe_id

logger = logging.getLogger(__name__)
ACTIVE = ("creating", "pending")
CREATE_RETRY_WINDOW = timedelta(hours=6)


@dataclass(frozen=True)
class CheckoutAttempt:
    key: str
    fingerprint: str


def checkout_attempt(key, **intent):
    """Old clients can omit the header. Never forward a client-controlled key to Stripe."""
    if key is None:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key):
        raise HTTPException(400, "Invalid Idempotency-Key")
    canonical = json.dumps({"currency": "usd", **intent}, sort_keys=True, separators=(",", ":"))
    return CheckoutAttempt(hashlib.sha256(key.encode()).hexdigest(), hashlib.sha256(canonical.encode()).hexdigest())


def _attempt_error(code, message):
    raise HTTPException(409, {"code": code, "message": message})


def resume_checkout(db, user_id, attempt):
    """Serialize lookup and insert on the owner, including the very first request."""
    if attempt is None:
        return None
    owner = db.query(User).filter_by(id=user_id).with_for_update().populate_existing().one_or_none()
    if not owner:
        raise HTTPException(404, "User not found")
    ensure_user_writable(owner)
    row = db.query(DigitalCheckout).filter_by(user_id=user_id, request_key=attempt.key).one_or_none()
    if row is None:
        return None  # keep the user lock through quote validation and the initial insert
    snapshot = row.request_snapshot or {}
    if snapshot.get("fingerprint") != attempt.fingerprint:
        _attempt_error("checkout_conflict", "This checkout attempt is for a different purchase.")
    session_id, state, product = row.stripe_checkout_session_id, row.state, row.product
    db.commit()  # never hold the owner lock during provider I/O
    if state in ("expired", "failed", "refunded", "dispute_lost"):
        _attempt_error("checkout_closed", "This checkout is closed. Start a new purchase.")
    if not session_id:
        _attempt_error("checkout_pending", "The previous checkout is still being verified.")
    result = {**snapshot["quote"], "session_id": session_id}
    if state != "pending":
        return {**result, "checkout_status": state}
    # A Checkout URL is a bearer capability. Fetch the current URL only for an open session.
    try:
        session = payment_utils.get_stripe_checkout_session_api(session_id, expand=["payment_intent"])
    except (payment_utils.StripeNotConfiguredError, TimeoutError, RequestException) as exc:
        raise HTTPException(503, "Payment lookup unavailable") from exc
    meta = session.get("metadata") if isinstance(session, dict) else None
    if (not isinstance(meta, dict) or session.get("id") != session_id or session.get("mode") != "payment"
            or any(meta.get(k) != v for k, v in product.items())):
        raise HTTPException(503, "Checkout session mismatch")
    if checkout_closed_unpaid(session):
        close_unpaid_checkout(db, session)
        _attempt_error("checkout_closed", "This checkout is closed. Start a new purchase.")
    if session.get("payment_status") == "paid" or session.get("status") == "complete":
        observe_paid_checkout(db, session, expected_user_id=user_id)
        return {**result, "checkout_status": "complete"}
    if session.get("status") != "open" or session.get("payment_status") != "unpaid" or not session.get("url"):
        _attempt_error("checkout_pending", "The previous checkout is still being verified.")
    return {**result, "checkout_url": session["url"]}


def _locked(db, purchase_id):
    return db.query(DigitalCheckout).filter_by(id=purchase_id).with_for_update().populate_existing().one()


def _bind(db, purchase_id, session):
    session_id = session.get("id")
    if not valid_stripe_id(session_id):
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


def _configure_digital_session(params, owner):
    """Freeze all provider options in creation_params before the first POST."""
    metadata = params["metadata"]
    params.update(origin_context="web", integration_identifier="hosted_web_0001",
                  adaptive_pricing={"enabled": False})
    behavior = settings.STRIPE_DIGITAL_TAX_BEHAVIOR
    if behavior == "disabled":
        # Freeze the address policy for retries. Let Checkout request only
        # what the selected payment method needs for untaxed digital goods.
        params["billing_address_collection"] = "auto"
    else:
        code = (settings.STRIPE_CREDITS_TAX_CODE if metadata["kind"] == "credits"
                else settings.STRIPE_PRO_TAX_CODE).strip()
        if not re.fullmatch(r"txcd_[0-9]{8}", code):
            raise HTTPException(503, "Digital product tax configuration is incomplete")
        # Stripe prefers an existing Customer's saved shipping address over a new
        # billing address. Never let a past physical delivery determine digital tax.
        params.update(customer=None, customer_email=owner.email, billing_address_collection="required",
                      automatic_tax={"enabled": True})
        price = params["line_items"][0]["price_data"]
        price["tax_behavior"] = behavior
        price["product_data"]["tax_code"] = code
        metadata.update(tax_behavior=behavior, tax_code=code)
    if settings.STRIPE_INVOICE_CREATION_ENABLED:
        metadata["invoice_requested"] = "true"
        params["invoice_creation"] = {
            "enabled": True,
            "invoice_data": {"metadata": {k: metadata[k] for k in ("purchase_id", "kind")}},
        }


def create_tracked_checkout(db, create_session, *, attempt=None, quote=None, **params):
    """Commit the exact request and its stable key before making the network call."""
    owner = db.get(User, params["metadata"]["user_id"])
    if owner is None:
        raise HTTPException(404, "User not found")
    db.refresh(owner, attribute_names=["deletion_frozen_at"], with_for_update=True)
    ensure_user_writable(owner)
    purchase_id = uuid.uuid4().hex
    params["metadata"] = dict(params["metadata"], purchase_id=purchase_id)
    _configure_digital_session(params, owner)
    params["idempotency_key"] = f"digital:{purchase_id}"
    params["consent_collection"] = {"terms_of_service": "required"} if settings.STRIPE_REQUIRE_TOS_CONSENT else {}
    now = datetime.now(timezone.utc)
    db.add(DigitalCheckout(
        id=purchase_id, user_id=owner.id, product=params["metadata"],
        request_key=attempt.key if attempt else None,
        request_snapshot={"fingerprint": attempt.fingerprint, "quote": quote} if attempt else None,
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


def close_unpaid_checkout(db, session):
    """Apply only an authoritative, terminal nonpayment, including before create returns."""
    meta = session.get("metadata") or {}
    if not meta.get("purchase_id") or not checkout_closed_unpaid(session):
        return
    purchase = db.get(DigitalCheckout, meta["purchase_id"], with_for_update=True, populate_existing=True)
    if (not purchase or purchase.stripe_checkout_session_id not in (None, session["id"])
            or any(meta.get(k) != v for k, v in purchase.product.items())):
        raise HTTPException(409, "Checkout does not match the recorded purchase")
    if purchase.state in ACTIVE:
        if purchase.paid_observed_at is not None:
            # A stale close must never hide a signed paid observation from operators.
            purchase.state, purchase.last_error = "manual_review", "paid_status_conflict"
            db.commit()
            return
        purchase.stripe_checkout_session_id = session["id"]
        purchase.creation_params = None
        purchase.state = "expired" if session["status"] == "expired" else "failed"
        purchase.last_error = None if purchase.state == "expired" else "async_payment_failed"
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
        fulfillment_charge(session)
        if reversed_charge:
            raise HTTPException(409, "Legacy payment requires manual review")
        return None
    if (
        not purchase or purchase.stripe_checkout_session_id not in (None, session["id"])
        or purchase.user_id != meta["user_id"]
        or any(meta.get(key) != value for key, value in purchase.product.items())
        or any(meta.get(k) != purchase.product.get(k) for k in ("tax_behavior", "tax_code", "invoice_requested"))
    ):
        raise HTTPException(409, "Checkout does not match the recorded purchase")
    # A delayed signed event can resolve a previously lost creation response.
    if purchase.state == "manual_review":
        if purchase.last_error != "create_outcome_unknown":
            raise ReviewRecorded()
    elif purchase.state in ("refunded", "dispute_lost") and purchase.review_history:
        raise ReviewRecorded(purchase.state)
    elif purchase.state not in (*ACTIVE, "fulfilled"):
        if purchase.state in ("expired", "failed"):
            # Keep a late charge visible after an earlier negative lookup or failed payment.
            fulfillment_charge(session)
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
        observe_paid_checkout(db, session, expected_user_id=user_id, now=now)
        if kind == "credits":
            from credit_payments import fulfill_stripe_credit_session
            fulfill_stripe_credit_session(db, session, expected_user_id=user_id)
        else:
            from subscription_billing import fulfill_stripe_pro_session
            fulfill_stripe_pro_session(db, session, expected_user_id=user_id)
    elif checkout_closed_unpaid(session):
        close_unpaid_checkout(db, session)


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
