"""Same-tab checkout uses mocked Stripe Checkout calls and the isolated test DB."""
from copy import deepcopy
from unittest.mock import Mock
import pytest

from auth import get_current_user
from main import app
from models import User, Order, OrderItem, ModelSalesLimit, ShippingAddress
import payment_utils
from routers import order as orders

RETURN_URL = "http://localhost:5173/skin/orders"
ADDRESS = {
    "recipient_name": "Snapshot Recipient",
    "id": "saved-address",
    "user_id": "checkout-user",
    "country": "US",
    "state": "CA",
    "city": "San Jose",
    "detail_address": "2211 N First Street\nBuilding 17",
    "zip_code": "95131",
    "phone": "+1 555 0100",
    "is_default": False,
}
STRIPE_SHIPPING = {
    "name": "Snapshot Recipient",
    "phone": "+1 555 0100",
    "address": {
        "country": "US",
        "state": "CA",
        "city": "San Jose",
        "line1": "2211 N First Street",
        "line2": "Building 17",
        "postal_code": "95131",
    },
}


@pytest.fixture
def checkout(db, monkeypatch):
    user = User(id="checkout-user", email="checkout@example.test", username="Checkout")
    db.add(user)
    product = ModelSalesLimit(model_type="Checkout Kit", order_type="print", stock=10, price=40)
    order = Order(
        id="checkout-order",
        user_id=user.id,
        order_type="print",
        status="pending_payment",
        price=80,
        shipping_fee=0,
        total_price=80,
        address_snapshot=deepcopy(ADDRESS),
    )
    db.add_all([product, order])
    db.flush()
    db.add_all([OrderItem(order_id=order.id, model_type=product.model_type, price=40) for _ in range(2)])
    db.commit()
    app.dependency_overrides[get_current_user] = lambda: user
    payload = {
        "id": "cs_test_checkout_1",
        "status": "open",
        "payment_status": "unpaid",
        "url": "https://checkout.stripe.com/c/pay/cs_test_checkout_1",
    }
    create = Mock(return_value=payload)
    get = Mock(return_value=payload)
    monkeypatch.setattr(orders, "create_stripe_checkout_session_api", create)
    monkeypatch.setattr(orders, "get_stripe_checkout_session_api", get)
    yield order, product, create, get
    app.dependency_overrides.pop(get_current_user, None)


def test_same_tab_checkout_returns_stripe_url_and_locks_server_amount_and_shipping(client, db, checkout):
    order, product, create, _ = checkout
    response = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": RETURN_URL, "amount": 1},
    )
    assert response.status_code == 200
    assert response.json()["checkout_url"] == "https://checkout.stripe.com/c/pay/cs_test_checkout_1"
    assert response.json()["id"] == "cs_test_checkout_1"
    kwargs = create.call_args.kwargs
    assert kwargs["client_reference_id"] == order.id
    assert sum(li["price_data"]["unit_amount"] for li in kwargs["line_items"]) == 8000
    assert kwargs["payment_intent_data"]["shipping"] == STRIPE_SHIPPING
    assert kwargs["payment_intent_data"]["statement_descriptor_suffix"] == "FIGURE"
    db.refresh(order)
    db.refresh(product)
    assert order.stripe_checkout_session_id == "cs_test_checkout_1"
    assert product.stock == 8 and order.inventory_reserved
    assert order.status == "pending_payment"


def test_empty_or_unavailable_store_closes_all_checkout_paths(client, db, checkout, monkeypatch):
    order, product, create, get = checkout
    redis = orders.backend_utils.redis_conn
    redis.delete("config:payment_enabled", "config:figure_orders_enabled")
    for unavailable in (False, True):
        if unavailable:
            monkeypatch.setattr(redis, "get", Mock(side_effect=ConnectionError()))
        response = client.get("/api/orders/payment/status")
        assert response.json() == {"payment_enabled": False, "figure_orders_enabled": False}
        assert response.headers["Cache-Control"] == "no-store"
        assert client.post("/api/orders", json={"order_type": "print"}).status_code == 503
        assert client.post("/api/orders", json={"order_type": "subscription"}).status_code == 422
        assert client.post("/api/credits/purchase", json={"amount": 5}).status_code == 503
        assert client.post("/api/orders/subscription/create", json={"tier": "pro_plus"}).status_code == 503
        assert client.post(f"/api/orders/{order.id}/create-checkout-session", json={"return_url": RETURN_URL}).status_code == 503
    create.assert_not_called()
    get.assert_not_called()
    assert product.stock == 10 and not order.inventory_reserved


def test_digital_checkout_never_reopens_print_orders_or_existing_carts(client, db, checkout):
    order, product, create, get = checkout
    orders.backend_utils.redis_conn.delete("config:figure_orders_enabled")
    assert client.get("/api/orders/payment/status").json() == {
        "payment_enabled": True, "figure_orders_enabled": False,
    }
    assert client.post("/api/orders", json={"order_type": "print"}).status_code == 503
    assert client.post("/api/orders", json={"order_type": "unknown"}).status_code == 422
    order.stripe_checkout_session_id = "cs_previous_checkout"
    db.commit()
    assert client.post(f"/api/orders/{order.id}/create-checkout-session", json={"return_url": RETURN_URL}).status_code == 503
    create.assert_not_called()
    get.assert_not_called()
    assert product.stock == 10 and not order.inventory_reserved


def test_example_uses_current_standard_price_without_exposing_private_catalog(client):
    from routers.generate import AVAILABLE_IMAGE_TO_SKIN_MODELS
    model = AVAILABLE_IMAGE_TO_SKIN_MODELS[0]
    redis = orders.backend_utils.redis_conn
    redis.set(f"config:model_free_price:{model}", "7")
    redis.set(f"config:model_price:{model}", "2")
    response = client.get("/api/credits/usage-example")
    assert response.json() == {"model": model, "credits": 7}
    assert response.headers["Cache-Control"] == "no-store"
    for flag in (f"config:model_pro:{model}", f"config:model_maintenance:{model}"):
        redis.set(flag, "1")
        assert client.get("/api/credits/usage-example").json()["model"] != model
        redis.delete(flag)
    redis.set("config:image_to_skin_enabled", "0")
    assert client.get("/api/credits/usage-example").json() == {"model": None, "credits": None}


def test_reopening_checkout_reuses_open_session_and_hold(client, db, checkout):
    order, product, create, get = checkout
    url = f"/api/orders/{order.id}/create-checkout-session"
    assert client.post(url, json={"return_url": RETURN_URL}).status_code == 200
    response = client.post(url, json={"return_url": RETURN_URL})
    assert response.status_code == 200
    assert response.json()["id"] == "cs_test_checkout_1"
    create.assert_called_once()
    get.assert_called_once_with("cs_test_checkout_1", expand=["payment_intent"])
    db.refresh(product)
    assert product.stock == 8


def test_expired_checkout_session_is_replaced_without_double_reserving_stock(client, db, checkout):
    order, product, create, get = checkout
    orders.reserve_inventory(db, order)
    order.stripe_checkout_session_id = "cs_test_expired"
    db.commit()
    get.return_value = {"id": "cs_test_expired", "status": "expired", "payment_status": "unpaid"}
    response = client.post(f"/api/orders/{order.id}/create-checkout-session", json={"return_url": RETURN_URL})
    assert response.status_code == 200
    assert response.json()["id"] == "cs_test_checkout_1"
    db.refresh(order)
    db.refresh(product)
    assert order.stripe_checkout_session_id == "cs_test_checkout_1"
    assert order.inventory_reserved and product.stock == 8


def test_existing_paid_session_returns_paid_status_for_confirmation(client, db, checkout):
    order, _, create, get = checkout
    order.stripe_checkout_session_id = "cs_test_paid"
    db.commit()
    get.return_value = {"id": "cs_test_paid", "status": "complete", "payment_status": "paid"}
    response = client.post(f"/api/orders/{order.id}/create-checkout-session", json={"return_url": RETURN_URL})
    assert response.status_code == 200
    assert response.json()["status"] == "PAID"
    create.assert_not_called()


def test_initialization_failure_rolls_back_hold(client, db, checkout):
    order, product, create, _ = checkout
    create.side_effect = RuntimeError("Stripe unavailable")
    db.connection().exec_driver_sql("BEGIN")
    response = client.post(f"/api/orders/{order.id}/create-checkout-session", json={"return_url": RETURN_URL})
    assert response.status_code == 500
    db.refresh(order)
    db.refresh(product)
    assert product.stock == 10
    assert not order.inventory_reserved
    assert order.stripe_checkout_session_id is None


def test_checkout_rejects_paid_or_foreign_orders_and_untrusted_return_url(client, db, checkout):
    order, _, create, _ = checkout
    assert client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "https://evil.example/steal"},
    ).status_code == 400
    assert client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "javascript:alert(1)"},
    ).status_code == 422
    order.status = "paid"
    db.commit()
    assert client.post(f"/api/orders/{order.id}/create-checkout-session", json={"return_url": RETURN_URL}).status_code == 400
    assert client.post("/api/orders/not-owned/create-checkout-session", json={"return_url": RETURN_URL}).status_code == 404
    create.assert_not_called()


def test_uncertain_capture_resumes_the_existing_session(client, db, checkout):
    order, product, create, get = checkout
    orders.reserve_inventory(db, order)
    order.capture_started = True
    order.stripe_checkout_session_id = "cs_test_pending"
    db.commit()
    response = client.post(f"/api/orders/{order.id}/create-checkout-session", json={"return_url": RETURN_URL})
    assert response.status_code == 200
    assert response.json() == {"id": "cs_test_pending", "status": "CAPTURE_PENDING"}
    create.assert_not_called()
    get.assert_not_called()
    db.refresh(product)
    assert product.stock == 8
    assert client.post(f"/api/orders/{order.id}/create-checkout-session").status_code == 409


def test_checkout_uses_order_snapshot_and_ignores_client_or_address_book_changes(client, db, checkout):
    order, _, create, _ = checkout
    saved = ShippingAddress(**{**ADDRESS, "recipient_name": "Different Recipient", "detail_address": "A different address"})
    db.add(saved)
    order.address_id = saved.id
    db.commit()
    response = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": RETURN_URL, "shipping_address": {"country": "CA"}, "shipping_name": "Client replacement"},
    )
    assert response.status_code == 200
    assert create.call_args.kwargs["payment_intent_data"]["shipping"] == STRIPE_SHIPPING
    db.refresh(order)
    assert order.address_snapshot == ADDRESS


@pytest.mark.parametrize(
    "address",
    [
        None,
        {**ADDRESS, "country": ""},
        {**ADDRESS, "country": "CA", "state": "ON", "zip_code": "K1A 0B1"},
        {**ADDRESS, "city": " "},
        {**ADDRESS, "detail_address": "x" * 601},
        {**ADDRESS, "recipient_name": ""},
    ],
)
def test_incomplete_or_non_us_shipping_never_opens_checkout(client, db, checkout, address):
    order, product, create, _ = checkout
    order.address_snapshot = address
    db.commit()
    db.connection().exec_driver_sql("BEGIN")
    response = client.post(f"/api/orders/{order.id}/create-checkout-session", json={"return_url": RETURN_URL})
    assert response.status_code == 409
    create.assert_not_called()
    db.refresh(order)
    db.refresh(product)
    assert order.stripe_checkout_session_id is None
    assert not order.inventory_reserved and product.stock == 10


def test_stripe_checkout_transport_encodes_nested_shipping_and_line_items(monkeypatch):
    api_cred = "_".join(["sk", "test", "unit"])
    monkeypatch.setattr(payment_utils.settings, "STRIPE_SECRET_KEY", api_cred)
    response = Mock()
    response.json.return_value = {"id": "cs_test_transport", "url": "https://checkout.stripe.com/c/pay/cs_test_transport"}
    post = Mock(return_value=response)
    monkeypatch.setattr(payment_utils.requests, "post", post)

    payment_utils.create_stripe_checkout_session_api(
        mode="payment",
        success_url=RETURN_URL,
        cancel_url=RETURN_URL,
        client_reference_id="checkout-order",
        line_items=[{"quantity": 1, "price_data": {"currency": "usd", "unit_amount": 8000, "product_data": {"name": "Kit"}}}],
        payment_intent_data={"statement_descriptor_suffix": "FIGURE", "shipping": STRIPE_SHIPPING},
        idempotency_key="idem-1",
    )
    encoded = dict(post.call_args.kwargs["data"])
    assert encoded["mode"] == "payment"
    assert encoded["line_items[0][price_data][unit_amount]"] == "8000"
    assert encoded["payment_intent_data[statement_descriptor_suffix]"] == "FIGURE"
    assert encoded["payment_intent_data[shipping][name]"] == "Snapshot Recipient"
    assert encoded["payment_intent_data[shipping][address][country]"] == "US"
    assert post.call_args.kwargs["headers"]["Idempotency-Key"] == "idem-1"
    response.raise_for_status.assert_called_once()
