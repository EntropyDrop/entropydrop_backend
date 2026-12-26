"""Focused regression tests for backend billing, orders, subscriptions, webhooks, addresses, ledger, and schemas."""
import asyncio
from datetime import datetime, timedelta, timezone
import inspect
import json
from unittest.mock import Mock

from fastapi import HTTPException
import pytest

import auth
import credit_payments
import digital_checkout
import figure_orders
from main import app
import models
import order_inventory
import payment_utils
from routers import address as address_router
from routers import figure_admin
from routers import ledger as ledger_router
from routers import order as order_router
import schemas
import subscription_billing


VALID_US_ADDRESS = {
    "recipient_name": "Jane Buyer",
    "country": "US",
    "state": "CA",
    "city": "San Jose",
    "zip_code": "95131",
    "detail_address": "100 Main St",
    "phone": "+1 408 555 0100",
    "is_default": False,
}


def _paid_order_session(
    order: models.Order,
    *,
    amount_captured: int | None = None,
    amount_refunded: int = 0,
    refunded: bool = False,
    disputed: bool = False,
    latest_charge="default",
) -> dict:
    total_cents = int(round(order.total_price * 100))
    pi_id = f"pi_{order.id}"
    if latest_charge == "default":
        charge_obj = {
            "id": f"ch_{order.id}",
            "payment_intent": pi_id,
            "status": "succeeded",
            "currency": "usd",
            "amount_captured": total_cents if amount_captured is None else amount_captured,
            "amount_refunded": amount_refunded,
            "refunded": refunded,
            "disputed": disputed,
        }
    else:
        charge_obj = latest_charge
    return {
        "id": order.stripe_checkout_session_id,
        "mode": "payment",
        "status": "complete",
        "payment_status": "paid",
        "currency": "usd",
        "amount_total": total_cents,
        "client_reference_id": order.id,
        "metadata": {"kind": "order", "order_id": order.id, "user_id": order.user_id},
        "payment_intent": {
            "id": pi_id,
            "status": "succeeded",
            "latest_charge": charge_obj,
        },
    }


def _post_webhook(client, monkeypatch, event: dict):
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", "whsec_billing_review")
    monkeypatch.setattr(payment_utils, "verify_stripe_webhook_signature", lambda *args: True)
    return client.post(
        "/api/webhooks/stripe",
        content=json.dumps(event).encode("utf-8"),
        headers={"content-type": "application/json", "stripe-signature": "t=1,v1=ok"},
    )


@pytest.fixture
def billing_env(db):
    user = models.User(id="BILLUSER00000001", email="billing@example.test", username="BillingUser", credits=100)
    admin = models.User(id="BILLADMIN0000001", email="admin@example.test", username="BillingAdmin", credits=0)
    product = models.ModelSalesLimit(
        model_type="Cute DIY Kit",
        order_type="print",
        stock=5,
        price=30.0,
        kit_specifications={
            "product_name": "CUTE-10cm Kit",
            "dimensions": "10 cm",
            "materials": [{"name": "Resin", "quantity": 1}],
            "assembly_note": "Snap fit",
        },
    )
    address = models.ShippingAddress(user_id=user.id, **VALID_US_ADDRESS)
    log = models.GenerationLog(
        id="BILLSKIN00000001",
        user_id=user.id,
        mode="human_upload",
        status="success",
        is_public=True,
        result="generations/bill.png",
    )
    db.add_all([user, admin, product, address, log])
    db.commit()
    app.dependency_overrides[auth.get_current_user] = lambda: user
    app.dependency_overrides[auth.get_current_admin] = lambda: admin
    try:
        yield dict(user=user, admin=admin, product=product, address=address, log=log)
    finally:
        app.dependency_overrides.pop(auth.get_current_user, None)
        app.dependency_overrides.pop(auth.get_current_admin, None)


# --- BE-BILL-1 ---


def test_be_bill_1_rejects_legacy_subscription_orders_and_guards_missing_user(client, db, billing_env, monkeypatch):
    user = billing_env["user"]
    db.add(models.ModelSalesLimit(model_type="pro-max", order_type="subscription", stock=100, price=20.0))
    legacy_order = models.Order(
        id="LEGACYSUB0000001",
        user_id=user.id,
        order_type="subscription",
        status="pending_payment",
        price=20.0,
        shipping_fee=0.0,
        total_price=20.0,
    )
    db.add(legacy_order)
    db.commit()

    # OrderCreate schema restricts order_type to Literal["print"]
    assert client.post("/api/orders", json={"order_type": "subscription", "model_type": "pro-max"}).status_code == 422

    # Checkout creation rejects any pre-existing legacy subscription order row
    create_sess = Mock()
    monkeypatch.setattr(order_router, "create_stripe_checkout_session_api", create_sess)
    res = client.post(
        f"/api/orders/{legacy_order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/skin/orders"},
    )
    assert res.status_code == 400
    create_sess.assert_not_called()

    # _activate_order_benefits safely handles user=None without AttributeError
    order_router._activate_order_benefits(legacy_order, db, None)


# --- BE-BILL-2 ---


@pytest.mark.parametrize(
    ("charge_kwargs", "expected_http", "expected_status", "expected_goods", "expected_stock"),
    [
        ({"latest_charge": None}, 503, "pending_payment", None, 4),
        ({"amount_captured": 100}, 409, "pending_payment", None, 4),
        ({"refunded": True, "amount_refunded": 3000}, 200, "refunded", "refunded", 5),
        ({"amount_refunded": 1000}, 200, "partially_refunded", "refunded", 5),
        ({"disputed": True}, 200, "disputed", "disputed", 5),
    ],
)
def test_be_bill_2_record_order_payment_validates_charge_and_blocks_reversals(
    client, db, billing_env, monkeypatch, charge_kwargs, expected_http, expected_status, expected_goods, expected_stock
):
    user, product = billing_env["user"], billing_env["product"]
    order = models.Order(
        id="PAYREV0000000001",
        user_id=user.id,
        order_type="print",
        status="pending_payment",
        price=30.0,
        shipping_fee=0.0,
        total_price=30.0,
        stripe_checkout_session_id="cs_rev_check_1",
        address_snapshot=VALID_US_ADDRESS,
    )
    db.add(order)
    db.flush()
    db.add(models.OrderItem(order_id=order.id, model_type=product.model_type, price=30.0))
    db.commit()

    order_inventory.reserve_inventory(db, order_inventory.lock_order(db, order.id))
    db.commit()
    db.refresh(product)
    assert product.stock == 4

    monkeypatch.setattr(
        order_router,
        "get_stripe_checkout_session_api",
        Mock(return_value=_paid_order_session(order, **charge_kwargs)),
    )
    res = client.post(f"/api/orders/{order.id}/pay", json={"session_id": order.stripe_checkout_session_id})
    assert res.status_code == expected_http, res.text
    db.expire_all()
    refreshed = db.get(models.Order, order.id)
    assert refreshed.status == expected_status
    assert refreshed.goods_status == expected_goods
    assert db.get(models.ModelSalesLimit, product.id).stock == expected_stock
    if expected_status in ("refunded", "partially_refunded", "disputed"):
        assert client.post(f"/api/figure/orders/{order.id}/review", json={"decision": "approve"}).status_code == 409


def test_be_bill_2_webhooks_block_figure_fulfillment_and_clear_pro_cycles(client, db, billing_env, monkeypatch):
    user, product = billing_env["user"], billing_env["product"]
    product.stock = 4
    fig_order = models.Order(
        id="FIGWH00000000001",
        user_id=user.id,
        order_type="print",
        status="paid",
        figure_review_status="approved",
        goods_status="preparing",
        inventory_consumed=True,
        price=30.0,
        shipping_fee=0.0,
        total_price=30.0,
        stripe_payment_intent_id="pi_fig_wh_1",
        stripe_charge_id="ch_fig_wh_1",
        address_snapshot=VALID_US_ADDRESS,
    )
    db.add(fig_order)
    db.flush()
    db.add(models.OrderItem(order_id=fig_order.id, model_type=product.model_type, price=30.0))

    user.pro_level = "pro-max"
    user.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=340)
    user.pro_credit_grants_remaining = 11
    user.pro_credit_next_grant_at = datetime.now(timezone.utc) + timedelta(days=20)
    pro_order = models.Order(
        id="PROWH00000000001",
        user_id=user.id,
        order_type="subscription",
        status="paid",
        price=192.0,
        shipping_fee=0.0,
        total_price=192.0,
        stripe_payment_intent_id="pi_pro_wh_1",
        stripe_charge_id="ch_pro_wh_1",
    )
    db.add(pro_order)
    db.commit()

    # 1. Dispute created blocks figure production immediately
    assert _post_webhook(
        client,
        monkeypatch,
        {
            "type": "charge.dispute.created",
            "data": {"object": {"id": "dp_fig_1", "charge": "ch_fig_wh_1", "payment_intent": "pi_fig_wh_1", "status": "needs_response"}},
        },
    ).status_code == 200
    assert client.post(f"/api/figure/orders/{fig_order.id}/fulfillment", json={"stage": "printing"}).status_code == 409

    # 2. Dispute won restores figure order to paid/preparing
    assert _post_webhook(
        client,
        monkeypatch,
        {
            "type": "charge.dispute.closed",
            "data": {"object": {"id": "dp_fig_1", "charge": "ch_fig_wh_1", "payment_intent": "pi_fig_wh_1", "status": "won"}},
        },
    ).status_code == 200
    db.refresh(fig_order)
    assert fig_order.status == "paid" and fig_order.goods_status == "preparing"

    # 3. Full refund via refund.updated marks figure refunded, restores unshipped stock, and blocks production
    assert _post_webhook(
        client,
        monkeypatch,
        {
            "type": "refund.updated",
            "data": {
                "object": {
                    "id": "re_fig_wh_1",
                    "charge": "ch_fig_wh_1",
                    "payment_intent": "pi_fig_wh_1",
                    "amount": 3000,
                    "currency": "usd",
                    "status": "succeeded",
                }
            },
        },
    ).status_code == 200
    db.refresh(fig_order)
    db.refresh(product)
    assert fig_order.status == "refunded"
    assert fig_order.inventory_consumed is False
    assert product.stock == 5
    assert client.post(f"/api/figure/orders/{fig_order.id}/fulfillment", json={"stage": "printing"}).status_code == 409

    # 4. Lost dispute on multi-cycle Pro pass clears pro_credit_grants_remaining
    assert _post_webhook(
        client,
        monkeypatch,
        {
            "type": "charge.dispute.closed",
            "data": {"object": {"id": "dp_pro_1", "charge": "ch_pro_wh_1", "payment_intent": "pi_pro_wh_1", "status": "lost"}},
        },
    ).status_code == 200
    db.refresh(user)
    db.refresh(pro_order)
    assert pro_order.status == "disputed"
    assert user.pro_credit_grants_remaining == 0
    assert user.pro_credit_next_grant_at is None


# --- BE-BILL-3 ---


def test_be_bill_3_failed_refund_deadlock_recovers_via_charge_refund_listing(client, db, billing_env, monkeypatch):
    user, product = billing_env["user"], billing_env["product"]
    product.stock = 3
    order = models.Order(
        id="REFDEAD000000001",
        user_id=user.id,
        order_type="print",
        status="refund_pending",
        figure_review_status="rejected",
        figure_review_reason="Quality issue",
        goods_status="rejected",
        refund_status="failed",
        stripe_payment_intent_id="pi_dead_1",
        stripe_charge_id="ch_dead_1",
        stripe_refund_id="re_failed_1",
        inventory_consumed=True,
        payment_method="credits",
        credits_charged=300,
        credits_refunded=False,
        price=0.0,
        shipping_fee=60.0,
        total_price=60.0,
        address_snapshot=VALID_US_ADDRESS,
    )
    db.add(order)
    db.flush()
    db.add_all([models.OrderItem(order_id=order.id, model_type=product.model_type, price=0.0) for _ in range(2)])
    db.commit()

    pi_payload = {
        "id": "pi_dead_1",
        "status": "succeeded",
        "currency": "usd",
        "amount": 6000,
        "amount_received": 6000,
        "metadata": {"order_id": order.id},
        "latest_charge": {"id": "ch_dead_1"},
    }
    monkeypatch.setattr(figure_orders, "get_stripe_payment_intent_api", Mock(return_value=pi_payload))
    poll_single = Mock(side_effect=AssertionError("Must not poll dead failed refund ID forever"))
    monkeypatch.setattr(figure_orders, "get_stripe_refund_api", poll_single)

    # 1. Truncated listing (has_more=True) refuses to settle
    monkeypatch.setattr(
        figure_orders,
        "get_stripe_charge_items_api",
        Mock(return_value={"has_more": True, "data": []}),
    )
    r_trunc = client.post(f"/api/figure/orders/{order.id}/refund/sync")
    assert r_trunc.status_code == 200
    assert r_trunc.json()["status"] == "refund_pending"
    assert r_trunc.json()["refund_status"] == "manual_review"

    # 2. Failed re_failed_1 + canceled re_canceled_1 + split succeeded re_ok_1 (2000) + re_ok_2 (4000) settles cleanly
    monkeypatch.setattr(
        figure_orders,
        "get_stripe_charge_items_api",
        Mock(
            return_value={
                "has_more": False,
                "data": [
                    {"id": "re_failed_1", "charge": "ch_dead_1", "payment_intent": "pi_dead_1", "currency": "usd", "amount": 6000, "status": "failed"},
                    {"id": "re_canceled_1", "charge": "ch_dead_1", "payment_intent": "pi_dead_1", "currency": "usd", "amount": 6000, "status": "canceled"},
                    {"id": "re_ok_1", "charge": "ch_dead_1", "payment_intent": "pi_dead_1", "currency": "usd", "amount": 2000, "status": "succeeded"},
                    {"id": "re_ok_2", "charge": "ch_dead_1", "payment_intent": "pi_dead_1", "currency": "usd", "amount": 4000, "status": "succeeded"},
                ],
            }
        ),
    )
    r_ok = client.post(f"/api/figure/orders/{order.id}/refund/sync")
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["status"] == "refunded"
    assert body["refund_status"] == "completed"
    assert body["stripe_refund_id"] == "re_ok_2"
    poll_single.assert_not_called()
    db.refresh(product)
    db.refresh(user)
    assert product.stock == 5
    assert user.credits == 400


# --- BE-BILL-4 ---


def test_be_bill_4_late_processed_earned_pro_cycles_are_not_wiped_after_expiry(db, billing_env):
    user = billing_env["user"]
    now = datetime.now(timezone.utc)
    # 3-month pass expired 10 days ago, but cycles 2 & 3 were scheduled strictly inside the paid window
    user.pro_level = "pro-max"
    user.pro_expires_at = now - timedelta(days=10)
    user.pro_credit_next_grant_at = now - timedelta(days=72)  # 62 days before expiry
    user.pro_credit_grants_remaining = 2
    db.commit()

    granted = subscription_billing.award_due_pro_cycle_credits(db, user, now=now)
    db.commit()
    db.refresh(user)
    assert granted == 560  # 2 * 280 earned cycles awarded
    assert user.credits == 660
    assert user.pro_credit_grants_remaining == 0
    assert user.pro_credit_next_grant_at is None

    # A cycle scheduled AT/AFTER pro_expires_at (e.g. shortened/revoked) is still cleared without granting
    user.pro_credit_next_grant_at = user.pro_expires_at
    user.pro_credit_grants_remaining = 1
    db.commit()
    assert subscription_billing.award_due_pro_cycle_credits(db, user, now=now) == 0
    assert user.pro_credit_grants_remaining == 0
    assert user.pro_credit_next_grant_at is None


# --- BE-BILL-5 ---


def test_be_bill_5_frozen_user_blocked_and_existing_paid_session_succeeds_at_zero_stock(client, db, billing_env, monkeypatch):
    user, product, address, log = billing_env["user"], billing_env["product"], billing_env["address"], billing_env["log"]
    monkeypatch.setattr(order_router, "clone_skin_for_order", lambda *a, **kw: "orders/x/y.png")

    # 1. Frozen user rejected with 403 on USD order creation
    user.deletion_frozen_at = datetime.now(timezone.utc)
    db.commit()
    r_create = client.post(
        "/api/orders",
        json={"order_type": "print", "model_type": product.model_type, "log_id": log.id, "address_id": address.id},
    )
    assert r_create.status_code == 403
    assert r_create.json()["detail"]["code"] == "ACCOUNT_DELETION_FROZEN"

    # 2. Frozen user rejected with 403 on checkout session creation
    order = models.Order(
        id="FRZORD0000000001",
        user_id=user.id,
        order_type="print",
        status="pending_payment",
        price=30.0,
        shipping_fee=0.0,
        total_price=30.0,
        address_snapshot=VALID_US_ADDRESS,
    )
    db.add(order)
    db.flush()
    db.add(models.OrderItem(order_id=order.id, model_type=product.model_type, price=30.0))
    db.commit()
    create_sess = Mock()
    monkeypatch.setattr(order_router, "create_stripe_checkout_session_api", create_sess)
    r_chk = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/skin/orders"},
    )
    assert r_chk.status_code == 403
    create_sess.assert_not_called()

    # 3. Unfreeze user; with stock=0 and inventory_reserved=False, an already-paid existing session returns PAID (not 409)
    user.deletion_frozen_at = None
    product.stock = 0
    order.stripe_checkout_session_id = "cs_already_paid_0"
    db.commit()
    monkeypatch.setattr(
        order_router,
        "get_stripe_checkout_session_api",
        Mock(return_value={"id": "cs_already_paid_0", "status": "complete", "payment_status": "paid"}),
    )
    r_paid = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/skin/orders"},
    )
    assert r_paid.status_code == 200
    assert r_paid.json()["status"] == "PAID"


def test_be_bill_5_checkout_commits_hold_before_stripe_refreshes_expiry_and_passes_idempotency_key(
    client, db, billing_env, monkeypatch
):
    user, product = billing_env["user"], billing_env["product"]
    order = models.Order(
        id="HOLDORD000000001",
        user_id=user.id,
        order_type="print",
        status="pending_payment",
        price=30.0,
        shipping_fee=0.0,
        total_price=30.0,
        address_snapshot=VALID_US_ADDRESS,
    )
    db.add(order)
    db.flush()
    db.add(models.OrderItem(order_id=order.id, model_type=product.model_type, price=30.0))
    db.commit()

    observed = {}

    def fake_create(**kwargs):
        observed["idempotency_key"] = kwargs.get("idempotency_key")
        # Hold must already be committed in DB before external Stripe call runs
        db.expire_all()
        observed["stock_during_stripe"] = db.get(models.ModelSalesLimit, product.id).stock
        observed["reserved_during_stripe"] = db.get(models.Order, order.id).inventory_reserved
        return {"id": "cs_hold_1", "status": "open", "url": "https://checkout.stripe.com/c/pay/cs_hold_1"}

    monkeypatch.setattr(order_router, "create_stripe_checkout_session_api", fake_create)
    r1 = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/skin/orders"},
    )
    assert r1.status_code == 200
    assert observed["idempotency_key"] and observed["idempotency_key"].startswith(f"order-checkout:{order.id}:")
    assert observed["stock_during_stripe"] == 4
    assert observed["reserved_during_stripe"] is True

    # Simulate near-expiry hold and resume open session -> inventory_reserved_until must refresh by ~30m
    near_expiry = datetime.now(timezone.utc) + timedelta(minutes=1)
    order.inventory_reserved_until = near_expiry
    db.commit()
    monkeypatch.setattr(
        order_router,
        "get_stripe_checkout_session_api",
        Mock(return_value={"id": "cs_hold_1", "status": "open", "payment_status": "unpaid", "url": "https://checkout.stripe.com/c/pay/cs_hold_1"}),
    )
    r2 = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/skin/orders"},
    )
    assert r2.status_code == 200
    db.refresh(order)
    refreshed_until = order.inventory_reserved_until
    if refreshed_until.tzinfo is None:
        refreshed_until = refreshed_until.replace(tzinfo=timezone.utc)
    assert refreshed_until > near_expiry + timedelta(minutes=20)


def test_be_bill_5_open_session_resume_rejects_concurrent_session_change_and_phase4_freeze(
    client, db, billing_env, monkeypatch
):
    user, product = billing_env["user"], billing_env["product"]
    order = models.Order(
        id="RACEORD000000001",
        user_id=user.id,
        order_type="print",
        status="pending_payment",
        price=30.0,
        shipping_fee=0.0,
        total_price=30.0,
        stripe_checkout_session_id="cs_stale_open",
        address_snapshot=VALID_US_ADDRESS,
    )
    db.add(order)
    db.flush()
    db.add(models.OrderItem(order_id=order.id, model_type=product.model_type, price=30.0))
    db.commit()

    # 1. During unlocked Stripe GET of an open session, a concurrent cart edit clears stripe_checkout_session_id
    def concurrent_clear_during_get(session_id, **kwargs):
        assert session_id == "cs_stale_open"
        db.query(models.Order).filter_by(id=order.id).update({"stripe_checkout_session_id": None})
        db.commit()
        return {
            "id": "cs_stale_open",
            "status": "open",
            "payment_status": "unpaid",
            "url": "https://checkout.stripe.com/c/pay/cs_stale_open",
        }

    monkeypatch.setattr(order_router, "get_stripe_checkout_session_api", concurrent_clear_during_get)
    r_race = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/skin/orders"},
    )
    assert r_race.status_code == 409
    assert r_race.json()["detail"]["code"] == "payment_pending"
    db.expire_all()
    assert db.get(models.Order, order.id).inventory_reserved is False
    assert db.get(models.ModelSalesLimit, product.id).stock == 5

    # 2. If account is frozen mid-flight during Stripe create (before Phase 4), Phase 4 rejects 403 and releases hold
    def freeze_during_stripe_create(**kwargs):
        db.query(models.User).filter_by(id=user.id).update({"deletion_frozen_at": datetime.now(timezone.utc)})
        db.commit()
        return {"id": "cs_mid_freeze", "status": "open", "url": "https://checkout.stripe.com/c/pay/cs_mid_freeze"}

    monkeypatch.setattr(order_router, "create_stripe_checkout_session_api", freeze_during_stripe_create)
    r_freeze = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/skin/orders"},
    )
    assert r_freeze.status_code == 403
    assert r_freeze.json()["detail"]["code"] == "ACCOUNT_DELETION_FROZEN"
    db.expire_all()
    refreshed = db.get(models.Order, order.id)
    assert refreshed.stripe_checkout_session_id is None
    assert refreshed.inventory_reserved is False
    assert db.get(models.ModelSalesLimit, product.id).stock == 5


# --- CONTRACT-2 ---


def test_contract_2_upgrade_quote_is_monotonic_continuous_and_pinned(client, db, billing_env, monkeypatch):
    user = billing_env["user"]
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    user.pro_level = "pro-plus"

    # Verify monotonicity and exact anchor values across 6d..744d (especially around 31d and 93d)
    sample_days = [6.0, 15.0, 30.9, 31.0, 31.01, 31.5, 32.0, 60.0, 92.9, 93.0, 93.01, 93.5, 94.0, 200.0, 371.9, 372.0, 372.5, 744.0]
    quotes = []
    for days in sample_days:
        user.pro_expires_at = now + timedelta(days=days)
        q = subscription_billing.compute_pro_upgrade_quote(user, now=now)
        assert q["eligible"] is True
        quotes.append((days, q["amount_cents"]))

    for (d1, c1), (d2, c2) in zip(quotes, quotes[1:]):
        assert c2 >= c1, f"Non-monotonic quote drop from {d1}d ({c1}c) to {d2}d ({c2}c)"

    by_day = dict(quotes)
    assert by_day[31.0] == 1200
    assert by_day[93.0] == 3300
    assert by_day[372.0] == 11600
    assert by_day[744.0] == 23200
    # Continuity at 31d and 93d boundaries (no $1 / $4 jump!)
    assert abs(by_day[31.01] - by_day[31.0]) <= 2
    assert abs(by_day[93.01] - by_day[93.0]) <= 2

    # Pinned expected_amount_cents / expected_credits drift -> 409 quote_changed
    user.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=45)
    db.commit()
    live = client.get("/api/orders/pro/upgrade-quote").json()
    create_sess = Mock(return_value={"id": "cs_upg_pin", "url": "https://checkout.stripe.com/c/pay/cs_upg_pin"})
    monkeypatch.setattr(payment_utils, "create_stripe_checkout_session_api", create_sess)

    r_drift = client.post(
        "/api/orders/subscription/create",
        json={
            "tier": "pro_max",
            "action": "upgrade",
            "expected_amount_cents": live["amount_cents"] + 100,
            "expected_credits": live["immediate_bonus_credits"],
        },
    )
    assert r_drift.status_code == 409
    detail = r_drift.json()["detail"]
    assert detail["code"] == "quote_changed"
    assert detail["amount_cents"] == live["amount_cents"]
    assert detail["credits"] == live["immediate_bonus_credits"]
    create_sess.assert_not_called()

    # Matching quote succeeds and returns amount_cents & credits
    r_ok = client.post(
        "/api/orders/subscription/create",
        json={
            "tier": "pro_max",
            "action": "upgrade",
            "expected_amount_cents": live["amount_cents"],
            "expected_credits": live["immediate_bonus_credits"],
        },
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["amount_cents"] == live["amount_cents"]
    assert body["credits"] == live["immediate_bonus_credits"]
    assert body["immediate_bonus_credits"] == live["immediate_bonus_credits"]


# --- CONTRACT-4 & CONTRACT-5 ---


def test_contract_4_and_5_structured_409_error_details(client, db, billing_env, monkeypatch):
    user, product, log = billing_env["user"], billing_env["product"], billing_env["log"]

    # CONTRACT-4: POST /api/orders returns structured invalid_shipping_address detail
    bad_addr = models.ShippingAddress(user_id=user.id, **{**VALID_US_ADDRESS, "country": "CA", "state": "ON", "zip_code": "K1A 0B1"})
    db.add(bad_addr)
    db.commit()
    r_order = client.post(
        "/api/orders",
        json={"order_type": "print", "model_type": product.model_type, "log_id": log.id, "address_id": bad_addr.id},
    )
    assert r_order.status_code == 409
    assert r_order.json()["detail"]["code"] == "invalid_shipping_address"
    assert r_order.json()["detail"]["fields"]["country"] == "country_unsupported"

    # CONTRACT-5a: invalid shipping address on /create-checkout-session
    order = models.Order(
        id="C5ORD00000000001",
        user_id=user.id,
        order_type="print",
        status="pending_payment",
        price=30.0,
        shipping_fee=0.0,
        total_price=30.0,
        address_snapshot={**VALID_US_ADDRESS, "country": "CA", "state": "ON", "zip_code": "K1A 0B1"},
    )
    db.add(order)
    db.flush()
    db.add(models.OrderItem(order_id=order.id, model_type=product.model_type, price=30.0))
    db.commit()
    r_addr = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/skin/orders"},
    )
    assert r_addr.status_code == 409
    assert r_addr.json()["detail"]["code"] == "invalid_shipping_address"
    assert r_addr.json()["detail"]["message"]

    # CONTRACT-5b: deleted shipping address (address_snapshot=None, missing address_id)
    order.address_snapshot = None
    order.address_id = "deleted-addr-id"
    db.commit()
    r_del = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/skin/orders"},
    )
    assert r_del.status_code == 409
    assert r_del.json()["detail"]["code"] == "invalid_shipping_address"

    # CONTRACT-5c: insufficient stock
    order.address_snapshot = VALID_US_ADDRESS
    order.address_id = None
    product.stock = 0
    db.commit()
    r_stock = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/skin/orders"},
    )
    assert r_stock.status_code == 409
    assert r_stock.json()["detail"]["code"] == "insufficient_stock"

    # CONTRACT-5d: payment pending (capture_started or processing session)
    product.stock = 5
    order.capture_started = True
    db.commit()
    r_pending = client.post(f"/api/orders/{order.id}/create-checkout-session")
    assert r_pending.status_code == 409
    assert r_pending.json()["detail"]["code"] == "payment_pending"

    order.capture_started = False
    order.stripe_checkout_session_id = "cs_async_proc"
    db.commit()
    monkeypatch.setattr(
        order_router,
        "get_stripe_checkout_session_api",
        Mock(return_value={"id": "cs_async_proc", "status": "complete", "payment_status": "unpaid", "payment_intent": {"status": "processing"}}),
    )
    r_proc = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/skin/orders"},
    )
    assert r_proc.status_code == 409
    assert r_proc.json()["detail"]["code"] == "payment_pending"


# --- BE-BG-1 (billing parts) ---


def test_be_bg_1_expire_inventory_holds_handles_deleted_order_and_continues_batch(db, billing_env, monkeypatch):
    user, product = billing_env["user"], billing_env["product"]
    expired_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    o1 = models.Order(
        id="EXPORD0000000001", user_id=user.id, order_type="print", status="pending_payment",
        price=30.0, total_price=30.0, inventory_reserved=True, inventory_reserved_until=expired_at,
    )
    o2 = models.Order(
        id="EXPORD0000000002", user_id=user.id, order_type="print", status="pending_payment",
        price=30.0, total_price=30.0, inventory_reserved=True, inventory_reserved_until=expired_at,
    )
    db.add_all([o1, o2])
    db.flush()
    db.add_all([
        models.OrderItem(order_id=o1.id, model_type=product.model_type, price=30.0),
        models.OrderItem(order_id=o2.id, model_type=product.model_type, price=30.0),
    ])
    product.stock = 3
    db.commit()

    real_lock = order_inventory.lock_order

    def lock_with_mid_batch_delete(session, order_id, user_id=None):
        if order_id == o1.id:
            raise HTTPException(status_code=404, detail="Order not found")
        return real_lock(session, order_id, user_id)

    monkeypatch.setattr(order_inventory, "lock_order", lock_with_mid_batch_delete)
    order_inventory.expire_inventory_holds(db)

    db.refresh(o2)
    db.refresh(product)
    assert o2.inventory_reserved is False
    assert product.stock == 4


def test_be_bg_1_background_jobs_survive_transient_exceptions(monkeypatch):
    async def run_one_iteration(coro_fn, target_module, target_attr):
        calls = 0

        def fail_once(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient DB disconnect")

        async def stop_after_two(_delay):
            if calls >= 1:
                raise asyncio.CancelledError()

        monkeypatch.setattr(target_module, target_attr, fail_once)
        monkeypatch.setattr(asyncio, "sleep", stop_after_two)
        with pytest.raises(asyncio.CancelledError):
            await coro_fn()
        assert calls == 1

    asyncio.run(run_one_iteration(digital_checkout.start_digital_checkout_job, digital_checkout, "reconcile_digital_checkouts"))
    asyncio.run(run_one_iteration(subscription_billing.start_pro_credit_grant_job, subscription_billing, "process_due_pro_credit_grants"))

    # Order reconciliation job: sleeps first, then survives repair & refund exceptions before second sleep cancels
    sleep_calls = 0
    repair_calls = 0

    async def fake_sleep(_delay):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            raise asyncio.CancelledError()

    async def failing_repair():
        nonlocal repair_calls
        repair_calls += 1
        raise RuntimeError("transient DB error")

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(order_router, "repair_unhandled_orders", failing_repair)
    monkeypatch.setattr(figure_orders, "reconcile_figure_refunds", Mock(side_effect=RuntimeError("transient refund DB error")))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(order_router.start_order_reconciliation_job())
    assert repair_calls == 1 and sleep_calls == 2


# --- BE-BILL-7 ---


def test_be_bill_7_unpaid_async_physical_webhook_returns_200_and_frozen_credit_replay_is_idempotent(
    client, db, billing_env, monkeypatch
):
    user = billing_env["user"]

    # 1. Unpaid async physical checkout.session.completed returns 200 without attempting completion
    complete_mock = Mock(side_effect=AssertionError("Must not call complete_order_payment on unpaid session"))
    monkeypatch.setattr(order_router, "complete_order_payment", complete_mock)
    res_unpaid = _post_webhook(
        client,
        monkeypatch,
        {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_async_unpaid",
                    "mode": "payment",
                    "payment_status": "unpaid",
                    "metadata": {"kind": "order", "order_id": "ANYORDER00000001"},
                }
            },
        },
    )
    assert res_unpaid.status_code == 200
    assert res_unpaid.json() == {"status": "success"}
    complete_mock.assert_not_called()

    # 2. Credit replay on a later-frozen user returns duplicate=True (not 403)
    session_payload = {
        "id": "cs_credit_replay_1",
        "mode": "payment",
        "status": "complete",
        "payment_status": "paid",
        "currency": "usd",
        "amount_total": 500,
        "metadata": {"kind": "credits", "user_id": user.id, "credits": "50", "amount_cents": "500"},
        "payment_intent": {
            "id": "pi_cred_replay_1",
            "status": "succeeded",
            "latest_charge": {
                "id": "ch_cred_replay_1",
                "payment_intent": "pi_cred_replay_1",
                "status": "succeeded",
                "currency": "usd",
                "amount_captured": 500,
                "amount_refunded": 0,
                "disputed": False,
            },
        },
    }
    first = credit_payments.fulfill_stripe_credit_session(db, session_payload)
    assert first["credits_awarded"] == 50

    user.deletion_frozen_at = datetime.now(timezone.utc)
    db.commit()
    replay = credit_payments.fulfill_stripe_credit_session(db, session_payload)
    assert replay["duplicate"] is True
    assert replay["credits_awarded"] == 50

    # New credit grant on frozen user is still blocked with 403
    fresh_payload = {**session_payload, "id": "cs_credit_new_frozen"}
    with pytest.raises(HTTPException) as exc:
        credit_payments.fulfill_stripe_credit_session(db, fresh_payload)
    assert exc.value.status_code == 403


# --- BE-BILL-8 ---


def test_be_bill_8_get_order_is_unlocked_and_hides_internal_credit_order_rows(client, db, billing_env, monkeypatch):
    user = billing_env["user"]
    credit_log = models.CreditLog(
        id="CREDLOG000000001",
        user_id=user.id,
        amount=50,
        action="purchase",
        source="Stripe: cs_cred_row_1",
    )
    internal_credit_order = models.Order(
        id=credit_log.id,
        user_id=user.id,
        order_type="credits",
        status="paid",
        price=5.0,
        shipping_fee=0.0,
        total_price=5.0,
        stripe_checkout_session_id="cs_cred_row_1",
    )
    print_order = models.Order(
        id="PRNORD0000000001",
        user_id=user.id,
        order_type="print",
        status="pending_payment",
        price=30.0,
        shipping_fee=0.0,
        total_price=30.0,
    )
    db.add_all([credit_log, internal_credit_order, print_order])
    db.commit()

    monkeypatch.setattr(order_router, "lock_order", Mock(side_effect=AssertionError("GET /api/orders/{id} must not lock")))
    assert client.get(f"/api/orders/{print_order.id}").status_code == 200
    assert client.get(f"/api/orders/{credit_log.id}").status_code == 404
    assert client.get(f"/api/orders/credit:{credit_log.id}").status_code == 200


# --- BE-BILL-9 & BE-CORE-11 ---


def test_be_bill_9_sync_handlers_bounded_ledger_and_address_null_default_guards(client, db, billing_env):
    user, existing_addr = billing_env["user"], billing_env["address"]

    # Sync handlers (threadpool execution)
    assert not inspect.iscoroutinefunction(ledger_router.get_public_ledger)
    for fn in (
        address_router.get_addresses,
        address_router.create_address,
        address_router.update_address,
        address_router.delete_address,
    ):
        assert not inspect.iscoroutinefunction(fn)

    # Ledger pagination & SQL-aggregated summaries keep exact response shape
    base = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
    for i in range(4):
        db.add(
            models.ExternalLedgerEntry(
                id=f"aws:day-{i}",
                provider="aws",
                external_id=f"day-{i}",
                entry_type="expense",
                category="cloud",
                amount=-2.50,
                currency="USD",
                description="AWS",
                public_description="AWS",
                status="posted",
                source=ledger_router.AWS_SOURCE,
                posted_at=base + timedelta(days=i),
            )
        )
    db.commit()

    page = client.get("/api/public/ledger", params={"limit": 2, "offset": 1})
    assert page.status_code == 200
    data = page.json()
    assert set(data.keys()) == {"entries", "summaries", "sync"}
    assert len(data["entries"]) == 2
    assert data["summaries"]["all"]["count"] == 4
    assert data["summaries"]["all"]["total"] == "-$10.00"
    assert client.get("/api/public/ledger", params={"limit": 5000}).status_code == 422

    # Address rejects explicit is_default=None on create & update
    assert client.post("/api/addresses", json={**VALID_US_ADDRESS, "is_default": None}).status_code == 422
    assert client.put(f"/api/addresses/{existing_addr.id}", json={"is_default": None}).status_code == 422

    # Legacy NULL is_default sorts LAST, below True and False
    null_addr = models.ShippingAddress(user_id=user.id, **{**VALID_US_ADDRESS, "city": "NullCity", "is_default": False})
    default_addr = models.ShippingAddress(user_id=user.id, **{**VALID_US_ADDRESS, "city": "DefaultCity", "is_default": True})
    db.add_all([null_addr, default_addr])
    db.commit()
    db.query(models.ShippingAddress).filter_by(id=null_addr.id).update({"is_default": None})
    db.commit()
    db.refresh(null_addr)
    assert null_addr.is_default is None

    listed = client.get("/api/addresses").json()
    assert listed[0]["id"] == default_addr.id
    assert listed[-1]["id"] == null_addr.id

    # Frozen user cannot mutate addresses
    user.deletion_frozen_at = datetime.now(timezone.utc)
    db.commit()
    assert client.post("/api/addresses", json=VALID_US_ADDRESS).status_code == 403
    assert client.put(f"/api/addresses/{existing_addr.id}", json={"city": "Austin"}).status_code == 403
    assert client.delete(f"/api/addresses/{existing_addr.id}").status_code == 403


def test_be_core_11_collection_create_rejects_explicit_null_is_public():
    assert schemas.CollectionCreate(name="Default Public").is_public is True
    assert schemas.CollectionCreate(name="Private", is_public=False).is_public is False
    with pytest.raises(Exception):
        schemas.CollectionCreate.model_validate({"name": "Null Public", "is_public": None})
