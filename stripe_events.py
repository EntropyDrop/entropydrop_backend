"""Durable receipts for signed Stripe events. Stripe retries all unacknowledged deliveries."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re

from fastapi import HTTPException
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError

from config import settings
from models import StripeWebhookEvent


class AwaitingOrder(HTTPException):
    def __init__(self):
        super().__init__(503, "Stripe event is waiting for the original order")


def _claim(db, key, event_type, object_id):
    now = datetime.now(timezone.utc)
    try:
        db.execute(insert(StripeWebhookEvent).values(
            livemode=key[0], account=key[1], event_id=key[2], event_type=event_type,
            object_id=object_id, state="processing", attempts=1, updated_at=now,
        ))
        db.commit()
        return 1, None
    except IntegrityError:
        db.rollback()
    row = db.get(StripeWebhookEvent, key, with_for_update=True, populate_existing=True)
    if row is None or (row.event_type, row.object_id) != (event_type, object_id):
        raise HTTPException(409, "Stripe event identity mismatch")
    if row.state not in ("retry", "awaiting_order", "processing"):
        outcome = row.state
        db.rollback()
        return None, outcome
    last = row.updated_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if row.state == "processing" and now - last < timedelta(minutes=2):
        raise HTTPException(503, "Another delivery is processing this event")
    attempt = row.attempts + 1
    row.attempts, row.state, row.updated_at = attempt, "processing", now
    db.commit()
    return attempt, None


def _finish(db, key, attempt, state):
    row = db.get(StripeWebhookEvent, key, with_for_update=True, populate_existing=True)
    if row.attempts == attempt:
        row.state = state
        row.updated_at = datetime.now(timezone.utc)
    db.commit()


def handle_delivery(db, event, resource, process):
    """Never acknowledge an in-flight handler. A crash after fulfillment replays safely by order ID."""
    live, account, identifier = event.get("livemode", False), event.get("account") or "platform", event.get("id")
    kind, object_id = event["type"], resource.get("id")
    secret = settings.STRIPE_SECRET_KEY.strip()
    if (type(live) is not bool or (secret.startswith(("sk_live_", "rk_live_")) and not live)
            or (secret.startswith(("sk_test_", "rk_test_")) and live)):
        raise HTTPException(400, "Wrong Stripe event mode")
    if identifier is None:
        # Signed envelopes without IDs still get a stable, non-sensitive receipt.
        identifier = "digest_" + hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
    if not all(isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,120}", s)
               for s in (account, identifier, object_id if object_id is not None else "none")):
        raise HTTPException(400, "Invalid Stripe event identifiers")
    key = (live, account, identifier)
    attempt, previous = _claim(db, key, kind, object_id)
    if attempt is None:
        return {"status": previous}
    try:
        result = process(db, kind, resource)
        _finish(db, key, attempt, result["status"])
        return result
    except Exception as exc:
        db.rollback()
        _finish(db, key, attempt, "awaiting_order" if isinstance(exc, AwaitingOrder) else "retry")
        raise
