"""Compose independent payment holds while the caller owns the order row lock."""

from fastapi import HTTPException

import models
from digital_payment_status import verified_refunds
from stripe_ids import valid_stripe_id


_REFUND_STATUSES = {"pending", "requires_action", "succeeded", "failed", "canceled"}


def record_dispute(order: models.Order, dispute_id: str, outcome: str) -> bool:
    if not valid_stripe_id(dispute_id):
        return False
    state = dict(order.payment_review_state or {})
    disputes = dict(state.get("disputes", {}))
    if disputes.get(dispute_id) in ("won", "lost"):
        return False
    disputes[dispute_id] = outcome
    state.pop("unresolved_dispute", None)
    order.payment_review_state = {**state, "disputes": disputes}
    return True


def record_refund(order: models.Order, refund_id: str | None, status: str, amount: int) -> bool:
    if not valid_stripe_id(refund_id):
        return False
    if status not in _REFUND_STATUSES or type(amount) is not int or amount <= 0:
        raise HTTPException(503, "Invalid Stripe refund details")
    state = dict(order.payment_review_state or {})
    refunds = dict(state.get("refunds", {}))
    previous = refunds.get(refund_id, {})
    if previous.get("amount") not in (None, 0, amount):
        raise HTTPException(503, "Stripe refund amount changed")
    if previous.get("status") in ("succeeded", "failed", "canceled"):
        return False
    refunds[refund_id] = {"status": status, "amount": amount}
    order.payment_review_state = {**state, "refunds": refunds}
    return True


def charge_refund_details(charge: dict) -> list[dict]:
    """A charge.refunded event can precede refund.created and include pending money."""
    listing = charge.get("refunds")
    if not isinstance(listing, dict) or listing.get("has_more") is not False or not listing.get("data"):
        listing = None  # Stripe normally omits the list. Fetch it by the exact charge ID.
    try:
        items = verified_refunds(charge, listing)
    except HTTPException as exc:
        raise HTTPException(503, "Refund details are unavailable") from exc
    # A stale aggregate can include a refund which has since failed. Require
    # evidence for the reported amount, but only count individual successes.
    reported = charge.get("amount_refunded", 0)
    if not items or type(reported) is not int or not 0 <= reported <= sum(item["amount"] for item in items):
        raise HTTPException(503, "Incomplete Stripe refund history")
    return items


def observe_charge_refunds(order: models.Order, details: list[dict], total: int) -> tuple[int, bool]:
    for item in details:
        intent = item.get("payment_intent")
        if item["amount"] > total or (intent and order.stripe_payment_intent_id not in (None, intent)):
            raise HTTPException(503, "Refund does not match the payment")
        record_refund(order, item["id"], item["status"], item["amount"])
    return refund_totals(order, total)


def refund_totals(order: models.Order, total: int) -> tuple[int, bool]:
    """Apply the same limits to refund events and Charge snapshots."""
    history = (order.payment_review_state or {}).get("refunds", {})
    pending = sum(r["amount"] for r in history.values() if r["status"] in ("pending", "requires_action"))
    succeeded = sum(r["amount"] for r in history.values() if r["status"] == "succeeded")
    if succeeded + pending > total:
        raise HTTPException(503, "Inconsistent Stripe refund history")
    return succeeded, pending > 0


def apply_payment_holds(order: models.Order) -> None:
    """Restore the original production stage only after *all* holds clear."""
    if order.status == "refunded":
        return
    state = dict(order.payment_review_state or {})
    if order.status == "partially_refunded":
        state["partial_refund"] = True
    outcomes = state.get("disputes", {}).values()
    lost = "lost" in outcomes
    disputed = lost or "open" in outcomes or state.get("unresolved_dispute")
    pending = any(r["status"] in ("pending", "requires_action") for r in state.get("refunds", {}).values())
    partial = state.get("partial_refund")
    physical = order.order_type == "print"
    shipped = order.goods_status in ("shipping", "completed")

    if not (disputed or partial or pending):
        resume = state.pop("resume", None)
        if resume:
            for key, value in resume.items():
                setattr(order, key, value)
        elif order.status in ("disputed", "refund_pending") and order.figure_review_status != "rejected":
            # No pre-hold state for historical rows. Do not invent an approval.
            order.refund_status = "manual_review"
            order.refund_error = "Payment hold cleared, but the prior order stage requires manual verification."
        order.payment_review_state = state
        return

    if ("resume" not in state and order.status not in ("disputed", "partially_refunded")
            and (order.status != "refund_pending" or order.figure_review_status == "rejected")):
        state["resume"] = {key: getattr(order, key) for key in (
            "status", "goods_status", "refund_status", "refund_error",
        )}
    order.payment_review_state = state
    if disputed:
        order.status = "disputed"
        order.refund_status = "manual_review"
        order.refund_error = ("Stripe dispute lost; fulfillment permanently blocked." if lost
                              else "Stripe dispute active; fulfillment blocked.")
        if physical and not shipped:
            order.goods_status = "disputed"
    elif partial:
        order.status = "partially_refunded"
        order.refund_status = "manual_review"
        order.refund_error = "Payment partially refunded in Stripe; fulfillment blocked pending review."
        if physical and not shipped:
            order.goods_status = "refunded"
    elif pending:
        order.status = "refund_pending"
        order.refund_status = "pending"
        order.refund_error = None
        if physical and not shipped and order.figure_review_status != "rejected":
            order.goods_status = "refund_pending"
