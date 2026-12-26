from unittest.mock import Mock

import pytest
from requests import RequestException

import models
from config import settings
from test_order import mock_auth, quantity_order

pytestmark = pytest.mark.usefixtures("mock_auth")


@pytest.fixture
def cart(client, db, monkeypatch, quantity_order):
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "test_order@example.com")
    db.add(models.FigureDiscount(id=1, discount_bps=5000, version=1))
    db.commit()
    result = client.post("/api/orders", json={**quantity_order, "quantity": 2})
    assert result.status_code == 200, result.text
    return result.json()


def prices(cart):
    first, second = cart["items"]
    return {"items": [
        {"id": first["id"], "expected_price": 30, "price": 19.99},
        {"id": second["id"], "expected_price": 30, "price": 30},
    ]}


def endpoint(cart):
    return f"/api/figure/orders/{cart['id']}/item-prices"


def test_queue_and_edit_permissions(client, db, cart, monkeypatch):
    others = [
        models.Order(user_id="buyer", order_type="subscription"),
        models.Order(user_id="buyer", checkout_mode="buy_now"),
        models.Order(user_id="buyer", status="paid"),
        models.Order(user_id="buyer", status="cancelled"),
        models.Order(user_id="buyer", payment_method="credits"),
        models.Order(user_id="buyer", capture_started=True),
    ]
    db.add_all(others)
    db.commit()
    queue = "/api/figure/orders?stage=cart"
    rows = client.get(queue).json()["items"]
    assert {row["id"]: row["can_edit_cart_prices"] for row in rows} == {
        cart["id"]: True, others[-2].id: False, others[-1].id: False,
    }
    for value in (cart["id"], cart["user_id"]):
        filtered = client.get("/api/figure/orders", params={"stage": "cart", "cart_lookup": value})
        assert [row["id"] for row in filtered.json()["items"]] == [cart["id"]]
    for order in others:
        assert client.patch(endpoint({"id": order.id}), json=prices(cart)).status_code in (404, 409)
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "")
    assert client.get(queue).status_code == 403
    assert client.patch(endpoint(cart), json=prices(cart)).status_code == 403


def test_item_prices_follow_this_cart_through_merge_removal_and_checkout(client, db, cart, quantity_order, monkeypatch):
    kit = db.query(models.ModelSalesLimit).filter_by(model_type="Cute DIY Kit").one()
    kit.price = 40
    db.commit()
    checkout = Mock(side_effect=[{"id": "cs_old", "status": "open"}, {"id": "cs_new", "status": "open"}])
    monkeypatch.setattr("routers.order.create_stripe_checkout_session_api", checkout)
    expire = Mock(return_value={"id": "cs_old", "status": "expired", "payment_status": "unpaid"})
    monkeypatch.setattr("order_inventory.expire_stripe_checkout_session_api", expire)
    checkout_path = f"/api/orders/{cart['id']}/create-checkout-session"
    assert client.post(checkout_path).json() == {"id": "cs_old"}
    updated = client.patch(endpoint(cart), json=prices(cart))
    assert updated.status_code == 200, updated.text
    assert (updated.json()["price"], updated.json()["discount_amount"], updated.json()["total_price"]) == (49.99, 25, 34.99)
    expire.assert_called_once_with("cs_old")
    assert client.patch(endpoint(cart), json=prices(cart)).status_code == 409
    assert client.post(f"/api/orders/{cart['id']}/pay", json={"session_id": "cs_old"}).status_code == 400

    merged = client.post("/api/orders", json=quantity_order).json()
    assert merged["id"] == cart["id"]
    assert sorted(item["price"] for item in merged["items"]) == [19.99, 30, 40]
    assert merged["total_price"] == 54.99
    removed_item_id = cart["items"][1]["id"]
    monkeypatch.setattr("routers.order.s3_client.delete_object", Mock())
    assert client.delete(f"/api/orders/items/{removed_item_id}").status_code == 200
    assert client.get(f"/api/orders/{cart['id']}").json()["total_price"] == 39.99
    assert client.post(checkout_path).json() == {"id": "cs_new"}
    assert [line["price_data"]["unit_amount"] for line in checkout.call_args.kwargs["line_items"]] == [2999, 1000]
    monkeypatch.setattr("routers.order.get_stripe_checkout_session_api", Mock(return_value={
        "id": "cs_new", "mode": "payment", "client_reference_id": cart["id"], "currency": "usd",
        "amount_total": 3999, "payment_status": "paid",
        "payment_intent": {
            "id": "pi_cart_new",
            "status": "succeeded",
            "latest_charge": {
                "id": "ch_cart_new",
                "payment_intent": "pi_cart_new",
                "status": "succeeded",
                "currency": "usd",
                "amount_captured": 3999,
                "amount_refunded": 0,
                "refunded": False,
                "disputed": False,
            },
        },
    }))
    paid = client.post(f"/api/orders/{cart['id']}/pay", json={"session_id": "cs_new"})
    assert paid.status_code == 200 and paid.json()["status"] == "paid"
    assert client.get("/api/figure/orders?stage=cart").json()["items"] == []
    assert kit.price == 40


def test_wrong_items_stale_price_and_invalid_amounts_leave_cart_intact(client, db, cart):
    first, second = prices(cart)["items"]
    other = models.Order(user_id="another-buyer", price=30, total_price=30)
    db.add(other)
    db.flush()
    foreign_item = models.OrderItem(order_id=other.id, model_type="Cute DIY Kit", price=30)
    db.add(foreign_item)
    db.commit()
    for rows, status in [
        ([first], 409), ([first, first], 422), ([first, {**second, "id": foreign_item.id}], 409),
        ([first, {**second, "expected_price": 10}], 409),
        *[([first, {**second, "price": value}], 422) for value in (0, -1, 1.001, 1000000, True, "NaN")],
    ]:
        assert client.patch(endpoint(cart), json={"items": rows}).status_code == status
    assert client.get(f"/api/orders/{cart['id']}").json()["total_price"] == 40
    assert client.patch(endpoint(cart), json=prices(cart)).status_code == 200
    db.refresh(foreign_item)
    db.refresh(other)
    assert foreign_item.price == other.total_price == 30


@pytest.mark.parametrize(("remote", "status"), [
    ({"id": "cs_old", "status": "complete", "payment_status": "paid"}, 409),
    ({"id": "cs_old", "status": "complete", "payment_status": "unpaid"}, 409),
    ({"id": "cs_old", "status": "complete", "payment_status": "unpaid", "payment_intent": {"status": "processing"}}, 409),
    ({"id": "cs_old", "status": "complete", "payment_status": "unpaid", "payment_intent": {"status": "requires_payment_method"}}, 200),
    (RequestException(), 503),
    ({"id": "cs_old", "status": "expired", "payment_status": "unpaid"}, 200),
])
def test_requires_confirmed_checkout_expiration(client, db, cart, monkeypatch, remote, status):
    order = db.get(models.Order, cart["id"])
    order.stripe_checkout_session_id = "cs_old"
    db.commit()
    monkeypatch.setattr("order_inventory.expire_stripe_checkout_session_api", Mock(side_effect=RequestException()))
    read = Mock(side_effect=remote) if isinstance(remote, Exception) else Mock(return_value=remote)
    monkeypatch.setattr("order_inventory.get_stripe_checkout_session_api", read)
    assert client.patch(endpoint(cart), json=prices(cart)).status_code == status
    db.refresh(order)
    assert order.total_price == (34.99 if status == 200 else 40)
    assert order.stripe_checkout_session_id == (None if status == 200 else "cs_old")
