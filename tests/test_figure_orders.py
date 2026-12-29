from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
import pytest

import auth
import figure_orders
from main import app
import models
from routers import figure_admin, webhooks


@pytest.fixture
def context(db, monkeypatch):
    admin = models.User(id="figure-admin", email="figure-admin@example.test")
    owner = models.User(id="figure-owner", email="figure-owner@example.test")
    db.add_all([admin, owner])
    cfg = models.ModelSalesLimit(model_type="Cute DIY Kit", order_type="print", stock=298, price=30)
    order = models.Order(
        id="figure-order",
        user_id=owner.id,
        order_type="print",
        status="paid",
        price=60,
        shipping_fee=0,
        total_price=60,
        paid_at=datetime.now(timezone.utc),
        goods_status="awaiting_review",
        figure_review_status="pending",
        stripe_checkout_session_id="cs_test_fig_1",
        stripe_payment_intent_id="pi_test_fig_1",
        stripe_charge_id="ch_test_fig_1",
        inventory_consumed=True,
        address_snapshot={
            "recipient_name": "Figure Buyer",
            "country": "US",
            "state": "CA",
            "city": "San Jose",
            "detail_address": "2211 N First Street",
            "zip_code": "95131",
            "phone": "+1 555 0100",
        },
    )
    db.add_all([cfg, order])
    db.add_all(
        [
            models.OrderItem(
                order_id=order.id,
                model_type="Cute DIY Kit",
                price=30,
                refer_log_id=f"skin-{i}",
                source_snapshot={"skin_id": f"skin-{i}", "publisher_id": owner.id, "license": "cc-by-nc-4.0"},
            )
            for i in range(2)
        ]
    )
    db.commit()
    app.dependency_overrides[auth.get_current_admin] = lambda: admin
    app.dependency_overrides[auth.get_current_user] = lambda: owner

    pi_payload = {
        "id": "pi_test_fig_1",
        "status": "succeeded",
        "currency": "usd",
        "amount": 6000,
        "amount_received": 6000,
        "metadata": {"order_id": order.id, "user_id": owner.id},
        "latest_charge": {"id": "ch_test_fig_1", "refunds": {"data": []}},
    }
    refund_payload = {
        "id": "re_test_1",
        "status": "succeeded",
        "amount": 6000,
        "currency": "usd",
        "payment_intent": "pi_test_fig_1",
    }
    read_pi = Mock(return_value=pi_payload)
    post_refund = Mock(return_value=refund_payload)
    read_refund = Mock(return_value=refund_payload)
    sync_shipping = Mock(return_value={"id": "pi_test_fig_1"})
    monkeypatch.setattr(figure_orders, "get_stripe_payment_intent_api", read_pi)
    monkeypatch.setattr(figure_orders, "create_stripe_refund_api", post_refund)
    monkeypatch.setattr(figure_orders, "get_stripe_refund_api", read_refund)
    monkeypatch.setattr(figure_admin, "update_stripe_payment_intent_shipping_api", sync_shipping)
    return dict(
        order=order,
        admin=admin,
        owner=owner,
        cfg=cfg,
        pi=pi_payload,
        refund=refund_payload,
        post=post_refund,
        read_refund=read_refund,
        sync_shipping=sync_shipping,
    )


def review(client, **kwargs):
    return client.post("/api/figure/orders/figure-order/review", json=kwargs)


def _start_printing(client):
    assert review(client, decision="approve").status_code == 200
    assert client.post("/api/figure/orders/figure-order/fulfillment", json={"stage": "printing"}).status_code == 200


def _dispute(db, status, dispute_id="dp_1"):
    event = "closed" if status in ("won", "lost") else "created"
    webhooks._handle_dispute_event(db, "charge.dispute." + event, {
        "id": dispute_id, "charge": "ch_test_fig_1", "status": status,
    })


@pytest.mark.parametrize("partial_first", [False, True])
def test_partial_refund_and_disputes_are_independent(client, db, context, partial_first):
    _start_printing(client)
    order = context["order"]
    partial = {**context["refund"], "amount": 1200}
    if partial_first:
        webhooks._handle_refund_updated(db, partial)
    _dispute(db, "needs_response")
    if not partial_first:
        webhooks._handle_refund_updated(db, partial)
    assert order.status == "disputed"
    _dispute(db, "won")
    _dispute(db, "needs_response")  # late open event
    webhooks._handle_refund_updated(db, {**partial, "status": "pending"})
    assert (order.status, order.refund_status) == ("partially_refunded", "manual_review")
    assert order.payment_review_state["resume"]["goods_status"] == "printing"
    assert client.post("/api/figure/orders/figure-order/fulfillment",
                       json={"stage": "shipping", "tracking_number": "abc"}).status_code == 409
    assert order.inventory_consumed and context["cfg"].stock == 298
    webhooks._handle_refund_updated(db, {**partial, "id": "re_rest", "amount": 4800})
    _dispute(db, "lost", "dp_2")
    webhooks._handle_refund_updated(db, partial)
    assert order.status == "refunded" and context["cfg"].stock == 300
    assert db.query(models.ForumNotification).filter_by(type="figure_refunded").count() == 1


def test_only_last_payment_hold_restores_previous_production_stage(client, db, context):
    _start_printing(client)
    order = context["order"]
    _dispute(db, "needs_response")
    _dispute(db, "under_review", "dp_2")
    webhooks._handle_refund_updated(db, {**context["refund"], "status": "pending"})
    _dispute(db, "won")
    assert order.status == "disputed"
    _dispute(db, "won", "dp_2")
    assert order.status == "refund_pending"
    webhooks._handle_refund_updated(db, {**context["refund"], "status": "failed"})
    webhooks._handle_refund_updated(db, {**context["refund"], "status": "pending"})
    assert (order.status, order.goods_status, order.refund_status) == ("paid", "printing", None)
    assert context["cfg"].stock == 298
    context["post"].assert_not_called()


@pytest.mark.parametrize("terminal", ["failed", "canceled", "succeeded"])
def test_dashboard_refund_sync_is_read_only_and_checks_complete_history(client, db, context, monkeypatch, terminal):
    _start_printing(client)
    order = context["order"]
    webhooks._handle_refund_updated(db, {**context["refund"], "status": "pending"})
    listing = {"has_more": True, "data": [{**context["refund"], "status": terminal}]}
    read = Mock(return_value=listing)
    monkeypatch.setattr(figure_orders, "get_stripe_charge_items_api", read)
    path = "/api/figure/orders/figure-order/refund/sync"
    assert client.post(path).json()["refund_status"] == "manual_review"
    assert order.status == "refund_pending"
    listing["has_more"] = False
    assert client.post(path).status_code == 200
    if terminal == "succeeded":
        assert (order.status, order.goods_status) == ("refunded", "refunded")
        assert context["cfg"].stock == 300
    else:
        assert (order.status, order.goods_status, order.refund_status) == ("paid", "printing", None)
        assert context["cfg"].stock == 298
    assert read.call_count == 2
    context["post"].assert_not_called()


def test_legacy_failed_external_refund_requires_manual_stage_check(client, db, context, monkeypatch):
    order = context["order"]
    order.status = order.goods_status = "refund_pending"
    order.figure_review_status = "approved"
    order.refund_status = "failed"
    order.stripe_refund_id = "re_test_1"
    db.commit()
    listing = {"has_more": False, "data": [{**context["refund"], "status": "failed"}]}
    monkeypatch.setattr(figure_orders, "get_stripe_charge_items_api", Mock(return_value=listing))
    result = client.post("/api/figure/orders/figure-order/refund/sync")
    assert result.status_code == 200
    assert result.json()["refund_status"] == "manual_review"
    assert order.status == "refund_pending"
    assert client.post("/api/figure/orders/figure-order/fulfillment", json={"stage": "printing"}).status_code == 409
    context["post"].assert_not_called()


@pytest.mark.parametrize("inline", [False, True])
def test_charge_total_including_pending_refund_does_not_settle_it(client, db, context, inline, monkeypatch):
    _start_printing(client)
    order = context["order"]
    pending = {**context["refund"], "status": "pending", "charge": order.stripe_charge_id}
    listing = {"data": [pending], "has_more": False}
    monkeypatch.setattr("payment_utils.get_stripe_charge_items_api", lambda *_: listing)
    charge = {"id": order.stripe_charge_id, "amount_refunded": 6000, "refunded": True}
    if inline:
        charge["refunds"] = listing
    else:
        webhooks._handle_refund_updated(db, pending)
    webhooks._handle_charge_refunded(db, charge)
    assert order.status == "refund_pending" and order.inventory_consumed
    webhooks._handle_refund_updated(db, {**pending, "status": "failed"})
    assert (order.status, order.goods_status) == ("paid", "printing")
    if inline:
        webhooks._handle_charge_refunded(db, charge)
        assert (order.status, order.goods_status) == ("paid", "printing")
    assert context["cfg"].stock == 298
    assert db.query(models.ForumNotification).filter_by(type="figure_refunded").count() == 0
    context["post"].assert_not_called()


def test_shipped_order_refund_never_returns_inventory(client, db, context, monkeypatch):
    _start_printing(client)
    assert client.post("/api/figure/orders/figure-order/fulfillment",
                       json={"stage": "shipping", "tracking_number": "abc"}).status_code == 200
    webhooks._handle_refund_updated(db, {**context["refund"], "status": "pending"})
    assert context["order"].status == "refund_pending"
    assert context["order"].goods_status == "shipping"
    listing = {"has_more": False, "data": [context["refund"]]}
    monkeypatch.setattr(figure_orders, "get_stripe_charge_items_api", Mock(return_value=listing))
    result = client.post("/api/figure/orders/figure-order/refund/sync")
    assert result.status_code == 200
    assert (result.json()["status"], result.json()["goods_status"]) == ("refunded", "shipping")
    assert context["cfg"].stock == 298
    context["post"].assert_not_called()


def test_non_admin_cannot_read_or_mutate(client, context, monkeypatch):
    app.dependency_overrides.pop(auth.get_current_admin)
    monkeypatch.setattr(auth.settings, "ADMIN_EMAILS", "figure-admin@example.test")
    for method, path, body in [
        ("get", "", None),
        ("post", "/figure-order/review", {"decision": "approve"}),
        ("post", "/figure-order/refund/sync", None),
        ("post", "/figure-order/fulfillment", {"stage": "printing"}),
    ]:
        result = getattr(client, method)("/api/figure/orders" + path, **({"json": body} if body else {}))
        assert result.status_code == 403
    context["post"].assert_not_called()


def test_production_requires_review_and_syncs_carrier_and_tracking_to_stripe(client, db, context):
    path = "/api/figure/orders/figure-order/fulfillment"
    for stage in ["printing", "shipping", "completed"]:
        assert client.post(path, json={"stage": stage, "shipping_carrier": "USPS", "tracking_number": "94001000"}).status_code == 409
    assert review(client, decision="approve").status_code == 200
    assert review(client, decision="approve").status_code == 200
    assert client.post(path, json={"stage": "shipping", "shipping_carrier": "USPS", "tracking_number": "94001000"}).status_code == 409
    for _ in range(2):
        assert client.post(path, json={"stage": "printing"}).status_code == 200
    assert client.post(path, json={"stage": "shipping", "tracking_number": "  "}).status_code == 422
    shipped = client.post(
        path,
        json={"stage": "shipping", "shipping_carrier": "Cainiao US DDP / USPS", "tracking_number": "9400111899"},
    )
    assert shipped.status_code == 200
    assert shipped.json()["shipping_carrier"] == "Cainiao US DDP / USPS"
    assert shipped.json()["tracking_number"] == "9400111899"
    context["sync_shipping"].assert_called_once()
    assert context["sync_shipping"].call_args.kwargs["shipping"]["carrier"] == "Cainiao US DDP / USPS"
    assert context["sync_shipping"].call_args.kwargs["shipping"]["tracking_number"] == "9400111899"
    assert client.post(path, json={"stage": "completed"}).status_code == 200
    assert review(client, decision="reject", reason="late rejection").status_code == 409
    assert db.query(models.ForumNotification).filter_by(type="figure_approved").count() == 1
    assert "9400111899" in db.query(models.ForumNotification).filter_by(type="figure_shipped").one().message
    context["post"].assert_not_called()


def test_review_does_not_gate_production_on_remaining_stock(client, db, context):
    context["cfg"].stock = 0
    db.commit()
    assert review(client, decision="approve").status_code == 200
    assert client.post("/api/figure/orders/figure-order/fulfillment", json={"stage": "printing"}).status_code == 200


@pytest.mark.parametrize("status", ["pending_payment", "cancelled", "shipping", "completed", "refunded"])
def test_only_unreviewed_paid_orders_can_be_reviewed(client, db, context, status):
    context["order"].status = status
    db.commit()
    assert review(client, decision="approve").status_code == 409
    assert review(client, decision="reject", reason="no permission").status_code == 409
    context["post"].assert_not_called()


def test_rejection_requires_reason_refunds_full_order_once_and_notifies(client, db, context):
    assert review(client, decision="reject", reason=" \n ").status_code == 422
    result = review(client, decision="reject", reason="Source permission does not cover this order")
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "refunded"
    assert result.json()["figure_reviewed_by"] == context["admin"].id
    assert result.json()["stripe_refund_id"] == "re_test_1"
    kwargs = context["post"].call_args.kwargs
    assert kwargs["payment_intent_id"] == "pi_test_fig_1" and kwargs["amount_cents"] == 6000
    assert review(client, decision="reject", reason="different repeated reason").status_code == 200
    assert client.post("/api/figure/orders/figure-order/refund/sync").status_code == 200
    assert context["post"].call_count == 1
    db.refresh(context["cfg"])
    assert context["cfg"].stock == 300
    assert db.query(models.ForumNotification).filter_by(type="figure_rejected").count() == 1
    assert db.query(models.ForumNotification).filter_by(type="figure_refunded").count() == 1
    assert review(client, decision="approve").status_code == 409
    assert client.post("/api/figure/orders/figure-order/fulfillment", json={"stage": "printing"}).status_code == 409
    mailbox = client.get("/api/forum/notifications").json()
    assert mailbox["unread_count"] == 2
    assert all(n["orderId"] == "figure-order" and "permission" in n["message"] for n in mailbox["notifications"])
    app.dependency_overrides[auth.get_current_user] = lambda: context["admin"]
    assert client.get("/api/forum/notifications").json()["notifications"] == []


def test_timeout_keeps_rejection_and_retries_same_idempotency_key(client, db, context):
    context["post"].side_effect = TimeoutError()
    result = review(client, decision="reject", reason="Missing rights")
    assert result.status_code == 200 and result.json()["status"] == "refund_pending"
    assert result.json()["refund_error"]
    first_key = context["post"].call_args.kwargs["idempotency_key"]
    context["post"].side_effect = None
    assert client.post("/api/figure/orders/figure-order/refund/sync").json()["status"] == "refunded"
    assert context["post"].call_args.kwargs["idempotency_key"] == first_key
    assert db.query(models.ForumNotification).count() == 2


def test_pending_refund_is_polled_not_posted_again(client, context):
    context["refund"]["status"] = "pending"
    assert review(client, decision="reject", reason="Missing rights").json()["status"] == "refund_pending"
    context["refund"]["status"] = "succeeded"
    assert client.post("/api/figure/orders/figure-order/refund/sync").json()["status"] == "refunded"
    assert context["post"].call_count == 1 and context["read_refund"].call_count == 1


def test_lost_response_adopts_existing_refund(client, context):
    context["pi"]["latest_charge"]["refunds"]["data"] = [context["refund"]]
    assert review(client, decision="reject", reason="Missing rights").json()["status"] == "refunded"
    context["post"].assert_not_called()


@pytest.mark.parametrize("corrupt", ["binding", "pi_mismatch", "partial", "currency"])
def test_mismatched_payment_or_refund_is_never_reported_success(client, db, context, corrupt):
    if corrupt == "binding":
        context["pi"]["metadata"]["order_id"] = "other-order"
    if corrupt == "pi_mismatch":
        context["pi"]["id"] = "pi_other"
    if corrupt == "partial":
        context["refund"]["amount"] = 3000
    if corrupt == "currency":
        context["refund"]["currency"] = "eur"
    result = review(client, decision="reject", reason="Missing rights").json()
    assert result["status"] == "refund_pending" and result["refund_status"] == "manual_review"
    assert db.query(models.ForumNotification).filter_by(type="figure_refunded").count() == 0
    db.refresh(context["cfg"])
    assert context["cfg"].stock == 298


def test_old_unknown_refund_is_sync_only(client, db, context):
    context["post"].side_effect = TimeoutError()
    review(client, decision="reject", reason="Missing rights")
    context["order"].refund_requested_at = datetime.now(timezone.utc) - timedelta(days=2)
    db.commit()
    result = client.post("/api/figure/orders/figure-order/refund/sync").json()
    assert result["refund_status"] == "manual_review"
    assert context["post"].call_count == 1


def test_failed_refund_does_not_produce_or_claim_completion(client, db, context):
    context["refund"]["status"] = "failed"
    result = review(client, decision="reject", reason="Missing rights").json()
    assert result["status"] == "refund_pending" and result["refund_status"] == "failed"
    assert db.query(models.ForumNotification).filter_by(type="figure_refund_delayed").count() == 1
    assert db.query(models.ForumNotification).filter_by(type="figure_refunded").count() == 0


def test_admin_list_is_scoped_and_contains_snapshot_not_internal_error_for_owner(client, db, context):
    db.add(models.Order(user_id=context["owner"].id, order_type="subscription", status="paid"))
    db.commit()
    result = client.get("/api/figure/orders").json()
    assert result["total"] == 1 and len(result["items"][0]["items"]) == 2
    assert result["items"][0]["items"][0]["source_snapshot"]["license"] == "cc-by-nc-4.0"
    assert client.get("/api/figure/orders?stage=invalid").status_code == 422
    assert client.get("/api/figure/orders?page=0").status_code == 422
    owner = client.get("/api/orders/figure-order").json()
    assert owner["figure_review_status"] == "pending"
    assert "refund_error" not in owner and "figure_reviewed_by" not in owner


def test_background_reconciliation_finishes_queued_refund(client, db, context, monkeypatch):
    from contextlib import contextmanager
    import database

    context["post"].side_effect = TimeoutError()
    review(client, decision="reject", reason="Missing rights")
    context["order"].refund_checked_at = datetime.now(timezone.utc) - timedelta(minutes=6)
    db.commit()
    context["post"].side_effect = None

    @contextmanager
    def session():
        yield db

    monkeypatch.setattr(database, "SessionLocal", session)
    figure_orders.reconcile_figure_refunds()
    db.refresh(context["order"])
    assert context["order"].status == "refunded"
    assert db.query(models.ForumNotification).filter_by(type="figure_refunded").count() == 1


def test_stripe_refund_transport_has_fixed_amount_idempotency_and_timeout(monkeypatch):
    import payment_utils

    api_cred = "_".join(["sk", "test", "refund"])
    monkeypatch.setattr(payment_utils.settings, "STRIPE_SECRET_KEY", api_cred)
    response = Mock()
    response.json.return_value = {"object": "refund", "id": "re_test_1"}
    post = Mock(return_value=response)
    monkeypatch.setattr(payment_utils.requests, "post", post)
    payment_utils.create_stripe_refund_api(
        payment_intent_id="pi_test_fig_1",
        amount_cents=6000,
        idempotency_key="stable-request-key",
    )
    assert post.call_args.args[0].endswith("/v1/refunds")
    args = post.call_args.kwargs
    encoded = dict(args["data"])
    assert encoded["payment_intent"] == "pi_test_fig_1"
    assert encoded["amount"] == "6000"
    assert args["headers"]["Idempotency-Key"] == "stable-request-key"
    assert args["timeout"] == payment_utils.STRIPE_TIMEOUT_SECONDS


@pytest.mark.parametrize("legacy_approval", [False, True])
def test_backorder_must_allocate_all_units_before_production(client, db, context, legacy_approval):
    order, cfg = context["order"], context["cfg"]
    order.inventory_consumed = False
    order.goods_status = "preparing" if legacy_approval else "awaiting_stock"
    order.figure_review_status = "approved" if legacy_approval else "pending"
    cfg.stock = 1  # Two units are needed.
    db.commit()
    path = "/api/figure/orders/figure-order/fulfillment"
    assert client.get("/api/figure/orders?stage=production").json()["items"] == []
    assert client.post(path, json={"stage": "printing"}).status_code == 409
    assert review(client, decision="approve").status_code == 409
    db.rollback()
    assert cfg.stock == 1 and not order.inventory_consumed
    cfg.stock = 2
    db.commit()
    for _ in range(2):
        assert review(client, decision="approve").status_code == 200
    db.expire_all()
    assert cfg.stock == 0 and order.inventory_consumed and not order.inventory_reserved
    assert client.post(path, json={"stage": "printing"}).status_code == 200


def test_backorder_refund_does_not_restock_unallocated_units(client, db, context):
    order, cfg = context["order"], context["cfg"]
    order.inventory_consumed = False
    order.goods_status = "awaiting_stock"
    cfg.stock = 0
    db.commit()
    assert review(client, decision="reject", reason="Unavailable").json()["status"] == "refunded"
    db.expire_all()
    assert cfg.stock == 0
    context["post"].assert_called_once()


def test_missing_address_allows_refund_without_restocking_unallocated_units(client, db, context):
    order, cfg = context["order"], context["cfg"]
    order.address_snapshot = None
    order.inventory_consumed = False
    order.goods_status = "awaiting_address"
    db.commit()
    assert review(client, decision="approve").status_code == 409
    assert review(client, decision="reject", reason="Missing shipping details").json()["status"] == "refunded"
    db.expire_all()
    assert cfg.stock == 298
    context["post"].assert_called_once()


@pytest.mark.parametrize("stage", ["printing", "shipping"])
def test_previous_approval_cannot_bypass_shipping_validation(client, db, context, stage):
    order = context["order"]
    order.figure_review_status = "approved"
    order.goods_status = "preparing" if stage == "printing" else "printing"
    order.address_snapshot = {**order.address_snapshot, "phone": ""}
    db.commit()
    payload = {"stage": stage, "tracking_number": "9400111899", "shipping_carrier": "USPS"}
    assert client.post(f"/api/figure/orders/{order.id}/fulfillment", json=payload).status_code == 409
    context["sync_shipping"].assert_not_called()
