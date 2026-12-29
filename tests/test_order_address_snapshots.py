"""Stripe Checkout is the source of shipping data for physical orders."""
from unittest.mock import Mock

import pytest

import auth
import models
from main import app
from test_billing_review_fixes import _post_webhook
from test_order import mock_auth, quantity_order, stripe_order_session_payload

pytestmark = pytest.mark.usefixtures("mock_auth")

SHIPPING = {
    "recipient_name": "Test Recipient",
    "country": "US",
    "state": "CA",
    "city": "San Jose",
    "zip_code": "95131",
    "detail_address": "2211 N First Street\nBuilding 17",
    "phone": "+14085550100",
}


@pytest.fixture
def physical_checkout(client, db, quantity_order, monkeypatch):
    created = client.post("/api/orders", json=quantity_order)
    assert created.status_code == 200, created.text
    assert created.json()["address"] is None
    order = db.get(models.Order, created.json()["id"])
    product = db.query(models.ModelSalesLimit).filter_by(model_type=quantity_order["model_type"]).one()
    session_id = "cs_test_collect_shipping"
    create = Mock(return_value={"id": session_id, "status": "open", "url": f"https://checkout.stripe.com/c/pay/{session_id}"})
    monkeypatch.setattr("routers.order.create_stripe_checkout_session_api", create)
    opened = client.post(f"/api/orders/{order.id}/create-checkout-session")
    assert opened.status_code == 200, opened.text
    db.refresh(order)
    db.refresh(product)
    assert order.inventory_reserved and product.stock == 299
    assert order.address_snapshot is None
    session = stripe_order_session_payload(order)
    monkeypatch.setattr("routers.order.get_stripe_checkout_session_api", Mock(return_value=session))
    app.dependency_overrides[auth.get_current_admin] = lambda: db.get(models.User, "1")
    return order, product, session


def test_client_address_fields_cannot_set_or_split_a_cart(client, db, quantity_order):
    original = client.post("/api/orders", json={
        **quantity_order,
        "address_id": "other-address",
        "shipping_source": "address_book",
        "address": SHIPPING,
        "address_snapshot": SHIPPING,
    })
    assert original.status_code == 200, original.text
    data = original.json()
    assert data["address"] is None
    assert {"address_id", "shipping_source", "address_snapshot"}.isdisjoint(data)
    merged = client.post("/api/orders", json=quantity_order).json()
    assert merged["id"] == data["id"]
    assert merged["address"] is None and len(merged["items"]) == 2
    assert db.get(models.Order, data["id"]).address_snapshot is None


@pytest.mark.parametrize("legacy_api,delayed", [(False, False), (False, True), (True, False)])
def test_paid_webhook_stores_shipping_once_without_browser_return(client, db, physical_checkout, monkeypatch, legacy_api, delayed):
    order, product, session = physical_checkout
    if legacy_api:
        session["shipping_details"] = session.pop("collected_information")["shipping_details"]
    # The webhook identifies the payment. Only the re-fetched session supplies the destination.
    event = {
        "type": "checkout.session.completed",
        "data": {"object": {
            "id": session["id"], "mode": "payment", "metadata": session["metadata"], "payment_status": "unpaid",
            "collected_information": {"shipping_details": {"name": "Ignore webhook address"}},
        }},
    }
    if delayed:
        assert _post_webhook(client, monkeypatch, event).status_code == 200
        db.refresh(order)
        assert order.status == "pending_payment" and order.address_snapshot is None
        event["type"] = "checkout.session.async_payment_succeeded"
    event["data"]["object"]["payment_status"] = "paid"
    response = _post_webhook(client, monkeypatch, event)
    assert response.status_code == 200, response.text
    db.refresh(order)
    assert order.address_snapshot == SHIPPING
    assert order.status == "paid" and order.goods_status == "awaiting_review"
    assert order.inventory_consumed and not order.inventory_reserved

    # Neither a retry nor a subsequent return to the success page may change the shipping snapshot.
    session["customer_details"]["phone"] = "+14085550999"
    assert _post_webhook(client, monkeypatch, event).status_code == 200
    confirmed = client.post(f"/api/orders/{order.id}/pay", json={"session_id": session["id"]})
    assert confirmed.status_code == 200 and confirmed.json()["address"] == SHIPPING
    db.refresh(product)
    assert product.stock == 299
    assert client.get(f"/api/orders/{order.id}").json()["address"] == SHIPPING
    listing = client.get("/api/orders").json()["items"]
    assert next(row for row in listing if row["id"] == order.id)["address"] == SHIPPING
    admin = client.get("/api/figure/orders", params={"stage": "review", "order_id": order.id})
    assert admin.json()["items"][0]["address"] == SHIPPING


def test_paid_checkout_is_the_only_source_of_the_shipping_destination(client, db, physical_checkout):
    order, _, session = physical_checkout
    order.address_snapshot = {**SHIPPING, "recipient_name": "Former Recipient", "detail_address": "Old destination"}
    db.commit()
    response = client.post(f"/api/orders/{order.id}/pay", json={"session_id": session["id"]})
    assert response.status_code == 200, response.text
    assert response.json()["address"] == SHIPPING
    db.refresh(order)
    assert order.address_snapshot == SHIPPING


def test_late_cart_expiration_cannot_replace_settled_address_or_consume_again(client, db, physical_checkout):
    from routers.order import _record_order_payment, lock_order
    order, product, session = physical_checkout
    assert client.post(f"/api/orders/{order.id}/pay", json={"session_id": session["id"]}).status_code == 200
    session["customer_details"]["phone"] = "+14085550999"
    _record_order_payment(db, lock_order(db, order.id), session)
    db.refresh(order)
    db.refresh(product)
    assert order.address_snapshot == SHIPPING
    assert order.inventory_consumed and not order.inventory_reserved and product.stock == 299


@pytest.mark.parametrize("problem", ["no_address", "no_phone", "invalid_zip", "unsupported_country", "no_recipient"])
def test_invalid_paid_shipping_records_payment_but_releases_hold(client, db, physical_checkout, problem):
    order, product, session = physical_checkout
    details = session["collected_information"]["shipping_details"]
    if problem == "no_address":
        # Even if collection was not configured, a stored address cannot fill in for Stripe.
        order.address_snapshot = {**SHIPPING, "detail_address": "Old destination"}
        db.commit()
        session["collected_information"] = None
        session.pop("shipping_address_collection", None)
    elif problem == "no_phone":
        session["customer_details"]["phone"] = None
    elif problem == "invalid_zip":
        details["address"]["postal_code"] = "123"
    elif problem == "unsupported_country":
        details["address"]["country"] = "CA"
    elif problem == "no_recipient":
        details["name"] = ""
    path = f"/api/orders/{order.id}/pay"
    for _ in range(2):
        response = client.post(path, json={"session_id": session["id"]})
        assert response.status_code == 200, response.text
        db.refresh(order)
        db.refresh(product)
        assert order.status == "paid" and order.paid_at
        assert order.stripe_payment_intent_id == session["payment_intent"]["id"]
        assert order.stripe_charge_id == session["payment_intent"]["latest_charge"]["id"]
        assert order.goods_status == "awaiting_address" and order.figure_review_status == "pending"
        assert order.address_snapshot is None
        assert not order.inventory_reserved and not order.inventory_consumed and product.stock == 300
    assert client.post(f"/api/figure/orders/{order.id}/review", json={"decision": "approve"}).status_code == 409
    assert client.post(f"/api/figure/orders/{order.id}/fulfillment", json={"stage": "printing"}).status_code == 409
    assert client.get("/api/figure/orders?stage=production").json()["items"] == []


@pytest.mark.parametrize("status", ["paid", "shipping", "completed"])
def test_legacy_order_views_keep_shipping_without_address_book_metadata(client, db, quantity_order, status):
    created = client.post("/api/orders", json=quantity_order).json()
    order = db.get(models.Order, created["id"])
    order.address_snapshot = {**SHIPPING, "id": "old-address", "user_id": "1", "is_default": True}
    order.status = status
    db.commit()
    assert client.get(f"/api/orders/{order.id}").json()["address"] == SHIPPING
    app.dependency_overrides[auth.get_current_admin] = lambda: db.get(models.User, "1")
    admin = client.get("/api/figure/orders", params={"stage": "all", "order_id": order.id})
    assert admin.json()["items"][0]["address"] == SHIPPING
