"""Operator reconciliation. Never accept an amount or grant from the operator."""
from datetime import datetime, timezone
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from requests import RequestException
from sqlalchemy.exc import IntegrityError

import payment_utils
from credit_payments import fulfill_stripe_credit_session
from digital_amounts import digital_amounts
from digital_payment_status import dispute_status, fulfillment_charge, refund_summary
from models import DigitalCheckout, User
from order_inventory import checkout_closed_unpaid
from subscription_billing import fulfill_stripe_pro_session
from stripe_ids import STRIPE_ID_PATTERN, valid_stripe_id


class ReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["retry", "close", "no_session"]
    note: str = Field(min_length=3, max_length=500)
    session_id: str | None = Field(default=None, pattern=STRIPE_ID_PATTERN)

    @field_validator("note", mode="before")
    @classmethod
    def trim_note(cls, value):
        return value.strip() if isinstance(value, str) else value


def _require(condition, message):
    if not condition:
        raise HTTPException(409, message)


def _verify(session_id, purchase_id, product, action):
    session = payment_utils.get_stripe_checkout_session_api(
        session_id, expand=["payment_intent.latest_charge"],
    )
    _require(isinstance(session, dict) and session.get("id") == session_id
             and session.get("mode") == "payment", "Checkout mismatch")
    meta = session.get("metadata")
    _require(isinstance(meta, dict) and meta.get("purchase_id") == purchase_id
             and meta.get("user_id") == product.get("user_id") and meta.get("kind") == product.get("kind"),
             "Purchase identity mismatch")
    if checkout_closed_unpaid(session):
        _require(action == "close", "Checkout closed without payment")
        return session, "expired"
    total = session.get("amount_total")
    _require(session.get("payment_status") == "paid" and session.get("currency") == "usd"
             and type(total) is int and total > 0, "Payment not settled")
    _, charge = fulfillment_charge(session)
    refunded, pending = refund_summary(charge, total)
    dispute = dispute_status(charge)
    _require(not pending and dispute != "open", "Refund or dispute is pending")
    if action == "close":
        if dispute == "lost":
            return session, "dispute_lost"
        _require(refunded == total, "A paid checkout requires a confirmed full refund to close")
        return session, "refunded"
    _require(not refunded and not charge.get("refunded") and not dispute, "Payment was reversed")
    _require(all(meta.get(k) == v for k, v in product.items()), "Product or amount mismatch")
    try:
        digital_amounts(session)
    except HTTPException as exc:
        raise HTTPException(409, "Product or amount mismatch") from exc
    return session, "retry"


def resolve_checkout(db, purchase_id, decision: ReviewDecision, admin_id):
    purchase = db.get(DigitalCheckout, purchase_id)
    if not purchase:
        raise HTTPException(404, "Checkout not found")
    _require(purchase.state == "manual_review", "Checkout is not awaiting review")
    product, owner_id = purchase.product, purchase.user_id
    bound_id, reason = purchase.stripe_checkout_session_id, purchase.last_error
    history = purchase.review_history or []
    session_id = decision.session_id or bound_id
    _require(bound_id in (None, session_id) and product.get("user_id") == owner_id, "Checkout mismatch")
    db.rollback()  # No open transaction or account lock during provider I/O.

    if decision.action == "no_session":
        _require(not session_id and reason == "create_outcome_unknown",
                 "Only a missing creation response can be closed without a session")
        outcome = "failed"
    else:
        _require(valid_stripe_id(session_id), "A Stripe session ID is required")
        try:
            session, outcome = _verify(session_id, purchase_id, product, decision.action)
        except (payment_utils.StripeNotConfiguredError, RequestException, TimeoutError) as exc:
            raise HTTPException(503, "Stripe verification unavailable") from exc

    # Match fulfillment's lock order. Reject stale decisions, including another
    # operator's retry which already returned this checkout to manual review.
    owner = db.query(User).filter_by(id=owner_id).with_for_update().populate_existing().first()
    row = db.query(DigitalCheckout).filter_by(id=purchase_id).with_for_update().populate_existing().first()
    _require(owner and row and row.user_id == owner_id and row.state == "manual_review"
             and row.stripe_checkout_session_id == bound_id and row.product == product
             and row.last_error == reason and (row.review_history or []) == history,
             "Checkout changed during verification. Refresh the review list")
    row.review_history = [*history, {
        "admin_id": admin_id, "at": datetime.now(timezone.utc).isoformat(), "reason": reason,
        "action": decision.action, "note": decision.note, "session_id": session_id,
    }]
    row.creation_params = None
    row.stripe_checkout_session_id = session_id
    row.last_error = "no_session_confirmed" if outcome == "failed" else None
    row.state = "pending" if outcome == "retry" else outcome
    try:
        db.flush()
        if outcome == "retry":
            # Normal fulfillment rechecks product, balance, quote and idempotency.
            # It commits the review and grant together, or records a new conflict.
            fulfill = fulfill_stripe_credit_session if product["kind"] == "credits" else fulfill_stripe_pro_session
            fulfill(db, session, expected_user_id=owner_id, dispute_cleared=True)
        else:
            db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Checkout conflicts with another record") from exc
    except Exception:
        db.rollback()
        raise
    return {"purchase_id": purchase_id, "state": row.state}
