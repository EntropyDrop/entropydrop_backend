"""Regression coverage for the September frontend/backend review."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

import auth
import backend_utils
import models
import skin_withdrawal
from main import app
from order_inventory import lock_order, reserve_inventory, expire_inventory_holds
from routers import order as orders


@pytest.fixture
def account(db):
    user = models.User(id="review-owner", email="review@example.test", pro_level="pro-plus",
                       pro_expires_at=datetime.now(timezone.utc) + timedelta(days=30), credits=0)
    db.add(user)
    db.commit()
    app.dependency_overrides[auth.get_current_user] = lambda: user
    yield user
    app.dependency_overrides.pop(auth.get_current_user, None)


def paid_pro_pass(user, session_id="cs_review_pass", when=None, payment_status="paid"):
    when = when or datetime.now(timezone.utc) - timedelta(days=4)
    paid_ts = int(when.timestamp())
    return {
        "id": session_id,
        "mode": "payment",
        "status": "complete" if payment_status == "paid" else "open",
        "payment_status": payment_status,
        "currency": "usd",
        "amount_total": 800,
        "created": paid_ts,
        "customer": "cus_review",
        "metadata": {
            "kind": "pro_pass",
            "user_id": user.id,
            "tier": "pro_plus",
            "pro_level": "pro-plus",
            "duration_days": "31",
            "cycles": "1",
            "amount_cents": "800",
        },
        "payment_intent": {
            "id": f"pi_{session_id}",
            "created": paid_ts,
            "status": "succeeded",
            "latest_charge": {
                "id": f"ch_{session_id}", "payment_intent": f"pi_{session_id}",
                "status": "succeeded", "currency": "usd", "amount_captured": 800,
                "amount_refunded": 0, "disputed": False,
            },
        },
    }


def test_subscription_repeated_activation_and_webhook_share_cycle(client, db, account, monkeypatch):
    account.pro_level = "free"
    account.pro_expires_at = None
    db.commit()
    sig_material = "_".join(["whsec", "rev"])
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", sig_material)
    payload = paid_pro_pass(account, session_id="cs_rev_1")
    monkeypatch.setattr(orders, "get_stripe_checkout_session_api", lambda *a, **kw: payload)
    monkeypatch.setattr("payment_utils.get_stripe_checkout_session_api", lambda *a, **kw: payload)
    monkeypatch.setattr("payment_utils.verify_stripe_webhook_signature", lambda *args: True)
    for _ in range(2):
        assert client.post("/skin/api/orders/subscription/activate", json={"session_id": "cs_rev_1"}).status_code == 200
    event = {
        "id": "evt_rev_1",
        "type": "checkout.session.completed",
        "data": {"object": payload},
    }
    for _ in range(2):
        assert client.post("/skin/api/webhooks/stripe", json=event).status_code == 200
    db.refresh(account)
    assert account.credits == 100
    assert db.query(models.CreditLog).filter_by(action="subscription_grant").count() == 1


def test_activation_requires_payment_before_granting_credits(client, db, account, monkeypatch):
    account.pro_level = "free"
    account.pro_expires_at = None
    db.commit()
    unpaid = paid_pro_pass(account, session_id="cs_rev_unpaid", payment_status="unpaid")
    monkeypatch.setattr(orders, "get_stripe_checkout_session_api", lambda *a, **kw: unpaid)
    assert client.post("/skin/api/orders/subscription/activate", json={"session_id": "cs_rev_unpaid"}).status_code == 400
    db.refresh(account)
    assert account.credits == 0
    assert account.pro_expires_at is None
    paid = paid_pro_pass(account, session_id="cs_rev_unpaid", payment_status="paid")
    monkeypatch.setattr(orders, "get_stripe_checkout_session_api", lambda *a, **kw: paid)
    for _ in range(3):
        assert client.post("/skin/api/orders/subscription/activate", json={"session_id": "cs_rev_unpaid"}).status_code == 200
    db.refresh(account)
    assert account.credits == 100
    assert account.pro_level == "pro-plus"


def test_credit_log_idempotency_key_is_unique(db, account):
    paid_at = datetime.now(timezone.utc) - timedelta(days=10)
    backend_utils.award_subscription_credits(db, account, "pro-plus", "cs_dup", False, paid_at=paid_at)
    db.commit()
    assert account.credits == 100
    first_log = db.query(models.CreditLog).filter_by(user_id=account.id, action="subscription_grant").one()
    assert first_log.idempotency_key
    db.add(models.CreditLog(user_id=account.id, amount=100, action="subscription_grant", idempotency_key=first_log.idempotency_key))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def skin(db, owner, **kwargs):
    is_public = kwargs.pop("is_public", True)
    log = models.GenerationLog(user_id=owner, mode="human_upload", status="success", is_public=is_public,
                               result="generations/review.png", source="uploads/review.png", **kwargs)
    db.add(log)
    db.commit()
    return log


def test_stale_likes_and_private_collection_cannot_sign_foreign_skin(client, db, account, monkeypatch):
    log = skin(db, "other-owner")
    col = models.Collection(user_id=account.id, name="private", is_public=False)
    db.add(col)
    db.flush()
    db.add_all([models.UserLike(user_id=account.id, log_id=log.id), models.CollectionItem(collection_id=col.id, log_id=log.id, type="image", data={"preview": "orders/foreign/item.png"})])
    log.is_public = False
    db.commit()
    signer = MagicMock(return_value="signed")
    monkeypatch.setattr("s3_utils.generate_presigned_url_get", signer)
    for cid in (col.id, "liked"):
        result = client.get("/skin/api/collections/items", params={"collection_id": cid, "user_id": account.id})
        assert result.status_code == 200 and result.json()["total"] == 0
    result = client.get("/skin/api/collections").json()
    assert all(c["item_count"] == 0 and not c["previews"] for c in result["items"])
    liked = next(c for c in result["original_items"] if c["id"] == "liked")
    assert liked["item_count"] == 0 and not liked["previews"]
    signer.assert_not_called()


def test_unbound_collection_data_never_signs_or_echoes_urls(client, db, account, monkeypatch):
    col = models.Collection(user_id=account.id, name="private", is_public=False)
    db.add(col)
    db.commit()
    data = {"result": "orders/foreign/item.png", "preview": "https://foreign.example/secret"}
    response = client.post("/skin/api/collections/items", json={"collection_id": col.id, "name": "forged", "type": "image", "data": data})
    assert response.status_code == 400
    db.add(models.CollectionItem(collection_id=col.id, type="image", data=data))
    db.commit()
    signer = MagicMock()
    monkeypatch.setattr("s3_utils.generate_presigned_url_get", signer)
    response = client.get("/skin/api/collections/items", params={"collection_id": col.id, "user_id": account.id})
    assert response.json()["items"] == []
    signer.assert_not_called()


@pytest.mark.parametrize("is_public", [True, False])
@pytest.mark.parametrize("endpoint", ["make_private", "make_public"])
def test_skin_visibility_conversion_routes_are_absent(client, db, account, withdrawal_storage, is_public, endpoint):
    storage, cdn = withdrawal_storage
    log = skin(db, account.id, is_public=is_public)
    assert client.post(f"/skin/api/logs/{log.id}/{endpoint}").status_code == 404
    db.refresh(log)
    assert log.is_public == is_public
    assert not log.is_deleted and log.withdrawal is None
    assert log.result == "generations/review.png"
    assert storage.mock_calls == [] and cdn.mock_calls == []
    assert all(not path.endswith(f"/{endpoint}") for path in app.openapi()["paths"])


@pytest.mark.parametrize("is_public", [True, False])
def test_skin_rename_cannot_change_visibility(client, db, account, is_public):
    log = skin(db, account.id, is_public=is_public)
    response = client.patch(f"/skin/api/logs/{log.id}/name", json={"name": "Renamed", "is_public": not is_public})
    assert response.status_code == 200
    db.refresh(log)
    assert log.name == "Renamed" and log.is_public == is_public


def test_withdrawal_rejects_legacy_conversion_without_touching_assets(db, account, withdrawal_storage):
    storage, cdn = withdrawal_storage
    log = skin(db, account.id)
    state = {"action": "private", "public": True, "keys": [log.result],
             "copied": [], "deleted": [], "invalidation": None}
    log.withdrawal = state
    db.commit()
    for operation in (skin_withdrawal.begin, skin_withdrawal.resume):
        with pytest.raises(HTTPException) as exc:
            operation(db, log)
        assert exc.value.status_code == 409
        db.refresh(log)
        assert log.is_public and not log.is_deleted and log.withdrawal == state
    assert storage.mock_calls == [] and cdn.mock_calls == []


def test_cdn_pending_and_delete_failures_preserve_manifest(client, db, account, withdrawal_storage):
    storage, cdn = withdrawal_storage
    log = skin(db, account.id)
    def request():
        return client.delete(f"/skin/api/logs/{log.id}")
    storage.delete_object.side_effect = [None, RuntimeError("delete failed")]
    assert request().status_code == 503
    db.refresh(log)
    assert len(log.withdrawal["deleted"]) == 1
    storage.delete_object.side_effect = None
    cdn.get_invalidation.return_value = {"Invalidation": {"Status": "InProgress"}}
    assert request().status_code == 503
    db.refresh(log)
    assert log.withdrawal["invalidation"] == "invalidation-test"
    cdn.get_invalidation.return_value = {"Invalidation": {"Status": "Completed"}}
    assert request().status_code == 200
    assert cdn.create_invalidation.call_count == 1  # Poll, do not recreate forever.
    db.refresh(log)
    assert log.withdrawal is None
    assert log.is_deleted and log.is_public
    storage.copy_object.assert_not_called()


def test_private_skin_deletion_uses_private_storage(client, db, account, withdrawal_storage):
    storage, cdn = withdrawal_storage
    log = skin(db, account.id, is_public=False)
    assert client.delete(f"/skin/api/logs/{log.id}").status_code == 200
    db.refresh(log)
    assert log.is_deleted and not log.is_public and log.withdrawal is None
    assert log.source is None and log.result is None
    assert storage.delete_object.call_count == 2
    assert all(call.kwargs["Bucket"] == skin_withdrawal.settings.AWS_PRIVATE_BUCKET_NAME
               for call in storage.delete_object.call_args_list)
    storage.copy_object.assert_not_called()
    assert cdn.mock_calls == []


def print_order(db, account, stock=1):
    cfg = models.ModelSalesLimit(model_type="review-print", order_type="print", stock=stock, price=20)
    address = models.ShippingAddress(
        recipient_name="Test Recipient",
        user_id=account.id,
        country="US",
        phone="+12345678",
        zip_code="12345",
        state="CA",
        city="City",
        detail_address="Original address",
        is_default=False,
    )
    db.add_all([cfg, address])
    db.flush()
    snapshot = {
        "id": address.id,
        "user_id": account.id,
        "recipient_name": "Test Recipient",
        "country": "US",
        "phone": "+12345678",
        "zip_code": "12345",
        "state": "CA",
        "city": "City",
        "detail_address": "Original address",
        "is_default": False,
    }
    order = models.Order(
        user_id=account.id,
        order_type="print",
        total_price=20,
        price=20,
        address_id=address.id,
        address_snapshot=snapshot,
        stripe_checkout_session_id="cs_test_rev_print",
    )
    db.add(order)
    db.flush()
    db.add(models.OrderItem(order_id=order.id, model_type=cfg.model_type, price=20))
    db.commit()
    return order, cfg, address


def stripe_session(order, payment_status="paid"):
    return {
        "id": order.stripe_checkout_session_id,
        "mode": "payment",
        "status": "complete" if payment_status == "paid" else "open",
        "payment_status": payment_status,
        "currency": "usd",
        "amount_total": 2000,
        "client_reference_id": order.id,
        "metadata": {"kind": "order", "order_id": order.id, "user_id": order.user_id},
        "payment_intent": {
            "id": "pi_rev",
            "status": "succeeded",
            "latest_charge": {
                "id": "ch_rev",
                "payment_intent": "pi_rev",
                "status": "succeeded",
                "currency": "usd",
                "amount_captured": 2000,
                "amount_refunded": 0,
                "disputed": False,
            },
        },
    }


def test_no_stock_never_creates_checkout_session(client, db, account, monkeypatch):
    order, cfg, _ = print_order(db, account, stock=0)
    order.stripe_checkout_session_id = None
    db.commit()
    create_sess = MagicMock()
    monkeypatch.setattr(orders, "create_stripe_checkout_session_api", create_sess)
    response = client.post(
        f"/skin/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/credits"},
    )
    assert response.status_code == 409
    create_sess.assert_not_called()
    db.refresh(cfg)
    assert cfg.stock == 0


def test_multi_model_hold_rolls_back_all_stock_when_one_model_sells_out(db, account):
    order, cfg, _ = print_order(db, account)
    missing = models.ModelSalesLimit(model_type="z-last-model", order_type="print", stock=0, price=20)
    db.add_all([missing, models.OrderItem(order_id=order.id, model_type=missing.model_type, price=20)])
    db.commit()
    with pytest.raises(HTTPException) as exc:
        reserve_inventory(db, lock_order(db, order.id))
    assert exc.value.status_code == 409
    db.commit()
    db.refresh(cfg)
    db.refresh(order)
    assert cfg.stock == 1 and not order.inventory_reserved


def test_paid_session_without_stock_enters_awaiting_stock_review(client, db, account, monkeypatch):
    order, cfg, _ = print_order(db, account, stock=0)
    monkeypatch.setattr(orders, "get_stripe_checkout_session_api", lambda *a, **kw: stripe_session(order, "paid"))
    result = client.post(f"/skin/api/orders/{order.id}/pay", json={"session_id": order.stripe_checkout_session_id})
    assert result.status_code == 200 and result.json()["goods_status"] == "awaiting_stock"
    db.refresh(cfg)
    assert cfg.stock == 0


def test_presigning_order_response_does_not_replace_stored_object_key(client, db, account, monkeypatch):
    order, _, _ = print_order(db, account)
    item = db.query(models.OrderItem).filter_by(order_id=order.id).one()
    item.skin_url = "orders/owned/item.png"
    db.commit()
    monkeypatch.setattr("s3_utils.generate_presigned_url_get", lambda *args, **kwargs: "https://signed.example.test/temporary")
    assert client.get(f"/skin/api/orders/{order.id}").json()["items"][0]["skin_url"].endswith("temporary")
    db.commit()
    db.refresh(item)
    assert item.skin_url == "orders/owned/item.png"


def test_timeout_then_background_repair_consumes_stock_once(client, db, account, monkeypatch):
    order, cfg, address = print_order(db, account)
    reserve_inventory(db, lock_order(db, order.id))
    order.capture_started = True
    db.commit()
    monkeypatch.setattr(orders, "get_stripe_checkout_session_api", MagicMock(side_effect=TimeoutError("response lost")))
    assert client.post(f"/skin/api/orders/{order.id}/pay", json={"session_id": order.stripe_checkout_session_id}).status_code == 503
    db.refresh(order)
    db.refresh(cfg)
    assert order.capture_started and order.inventory_reserved and cfg.stock == 0
    assert client.put(f"/skin/api/orders/{order.id}/cancel").status_code == 409
    db.rollback()
    monkeypatch.setattr(orders, "get_stripe_checkout_session_api", lambda *a, **kw: stripe_session(order, "paid"))
    asyncio.run(orders.repair_unhandled_orders(db))
    assert client.post(f"/skin/api/orders/{order.id}/pay", json={"session_id": order.stripe_checkout_session_id}).status_code == 200
    db.refresh(cfg)
    db.refresh(order)
    assert cfg.stock == 0 and order.status == "paid" and order.goods_status == "awaiting_review"
    address.detail_address = "Changed address"
    db.commit()
    assert client.get(f"/skin/api/orders/{order.id}").json()["address"]["detail_address"] == "Original address"
    db.delete(address)
    db.commit()
    assert client.get(f"/skin/api/orders/{order.id}").json()["address"]["detail_address"] == "Original address"


def test_uncaptured_holds_expire_but_uncertain_captures_do_not(db, account, monkeypatch):
    order, cfg, _ = print_order(db, account)
    expire = MagicMock(return_value={"id": order.stripe_checkout_session_id, "status": "expired", "payment_status": "unpaid"})
    monkeypatch.setattr("order_inventory.expire_stripe_checkout_session_api", expire)
    reserve_inventory(db, lock_order(db, order.id))
    order.inventory_reserved_until = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    expire_inventory_holds(db)
    db.refresh(cfg)
    assert cfg.stock == 1
    assert order.stripe_checkout_session_id is None
    expire.assert_called_once_with("cs_test_rev_print")
    reserve_inventory(db, lock_order(db, order.id))
    order.inventory_reserved_until = datetime.now(timezone.utc) - timedelta(minutes=1)
    order.capture_started = True
    db.commit()
    expire_inventory_holds(db)
    db.refresh(cfg)
    assert cfg.stock == 0 and order.inventory_reserved


def test_payment_winning_hold_expiry_on_an_old_cart_is_reconciled(db, account, monkeypatch):
    from requests import HTTPError
    order, cfg, _ = print_order(db, account)
    reserve_inventory(db, lock_order(db, order.id))
    order.created_at = datetime.now(timezone.utc) - timedelta(days=7)
    order.inventory_reserved_until = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    paid = stripe_session(order, "paid")
    monkeypatch.setattr("order_inventory.expire_stripe_checkout_session_api", MagicMock(side_effect=HTTPError()))
    monkeypatch.setattr("order_inventory.get_stripe_checkout_session_api", MagicMock(return_value=paid))
    monkeypatch.setattr(orders, "get_stripe_checkout_session_api", MagicMock(return_value=paid))
    asyncio.run(orders.repair_unhandled_orders(db))
    db.refresh(order)
    db.refresh(cfg)
    assert order.status == "paid" and order.inventory_consumed and cfg.stock == 0


def test_payment_network_wait_does_not_block_other_requests(client, account, monkeypatch):
    import httpx
    import threading
    started = threading.Event()
    release = threading.Event()
    def slow_stripe(*args, **kwargs):
        started.set()
        assert release.wait(3)
        return {"id": "cs_test_async", "url": "https://checkout.stripe.com/c/pay/cs_test_async"}
    monkeypatch.setattr("routers.credit.create_stripe_checkout_session_api", slow_stripe)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            slow = asyncio.create_task(client.post("/skin/api/credits/purchase", json={"amount": 5}))
            try:
                assert await asyncio.to_thread(started.wait, 1)
                fast = await asyncio.wait_for(client.get("/skin/api/orders/stripe/config"), timeout=0.5)
                assert fast.status_code == 200
            finally:
                release.set()
                assert (await slow).status_code == 200
    asyncio.run(run())


@pytest.mark.parametrize("outcome,code", [
    ("timeout", 503), ("processing", 409), ("mismatch", 409), ("expired", 200), ("paid", 409),
])
def test_cancel_reconciles_checkout_before_releasing_hold(client, db, account, monkeypatch, outcome, code):
    order, cfg, _ = print_order(db, account)
    reserve_inventory(db, lock_order(db, order.id))
    db.commit()
    sid = order.stripe_checkout_session_id
    expire = MagicMock(side_effect=TimeoutError())
    session = stripe_session(order, "paid" if outcome == "paid" else "unpaid")
    if outcome == "processing":
        session.update(status="complete", payment_intent={"status": "processing"})
    if outcome in ("expired", "mismatch"):
        session.update(status="expired", id=sid if outcome == "expired" else "cs_other")
    fetch = MagicMock(return_value=session, side_effect=TimeoutError() if outcome == "timeout" else None)
    monkeypatch.setattr("order_inventory.expire_stripe_checkout_session_api", expire)
    monkeypatch.setattr("order_inventory.get_stripe_checkout_session_api", fetch)
    url = f"/api/orders/{order.id}/cancel"
    assert client.put(url).status_code == code
    db.expire_all()
    if outcome == "expired":
        assert order.status == "cancelled" and not order.stripe_checkout_session_id
        assert not order.inventory_reserved and cfg.stock == 1
        assert client.put(url).status_code == 200
        assert cfg.stock == 1
    elif outcome == "paid":
        assert order.status == "paid" and order.inventory_consumed and cfg.stock == 0
        assert order.stripe_checkout_session_id == sid
    else:
        assert order.status == "pending_payment" and order.stripe_checkout_session_id == sid
        assert order.inventory_reserved and cfg.stock == 0
    expire.assert_called_once_with(sid)
    fetch.assert_called_once()


def test_address_conflict_is_not_treated_as_stock_shortage(db, account, monkeypatch):
    order, cfg, _ = print_order(db, account)
    order.address_snapshot = None
    order.address_id = "deleted"
    db.commit()
    monkeypatch.setattr(orders, "get_stripe_checkout_session_api", lambda *a, **kw: stripe_session(order))
    with pytest.raises(HTTPException, match="address") as exc:
        orders.complete_order_payment(db, lock_order(db, order.id), order.stripe_checkout_session_id)
    assert exc.value.status_code == 409
    db.rollback()
    assert order.status == "pending_payment" and not order.inventory_consumed and cfg.stock == 1
