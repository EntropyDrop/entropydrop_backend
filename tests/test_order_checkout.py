"""Same-tab checkout uses mocked Stripe Checkout calls and the isolated test DB."""
from unittest.mock import Mock
import pytest

from auth import get_current_user
from config import settings
from main import app
from models import User, Order, OrderItem, ModelSalesLimit
import payment_utils
from routers import order as orders
from shipping_address_rules import supported_shipping_countries

RETURN_URL = "http://localhost:5173/skin/orders"


@pytest.fixture
def checkout(db, monkeypatch):
    monkeypatch.setattr(settings, "SUPPORTED_SHIPPING_COUNTRIES", "*")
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
        "shipping_address_collection": {"allowed_countries": sorted(supported_shipping_countries(), reverse=True)},
        "phone_number_collection": {"enabled": True},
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
    assert kwargs["shipping_address_collection"] == {"allowed_countries": sorted(supported_shipping_countries())}
    assert len(kwargs["shipping_address_collection"]["allowed_countries"]) == 237
    assert kwargs["phone_number_collection"] == {"enabled": True}
    assert "shipping" not in kwargs["payment_intent_data"]
    assert kwargs["payment_intent_data"]["statement_descriptor_suffix"] == "FIGURE"
    db.refresh(order)
    db.refresh(product)
    assert order.stripe_checkout_session_id == "cs_test_checkout_1"
    assert product.stock == 8 and order.inventory_reserved
    assert order.status == "pending_payment"


@pytest.mark.parametrize("method,amounts", [("usd", [8000, 1290]), ("credits", [1290])])
def test_stripe_line_items_show_ddp_without_a_fixed_destination(db, checkout, method, amounts):
    order, _, _, _ = checkout
    # Older redeemed orders still have a shipping-only charge.
    order.payment_method = method
    order.shipping_fee = 12.90
    if method == "credits":
        order.credits_charged = 600
        order.price = 0
    order.total_price = order.price + order.shipping_fee
    lines = orders._build_order_stripe_line_items(db, order)
    assert [line["price_data"]["unit_amount"] for line in lines] == amounts
    assert all(line["quantity"] == 1 and line["price_data"]["currency"] == "usd" for line in lines)
    for line in lines:
        product = line["price_data"]["product_data"]
        copy = f"{product['name']} {product['description']}"
        assert "US DDP" not in copy and "United States" not in copy and "to US" not in copy
    shipping = lines[-1]["price_data"]["product_data"]
    assert "DDP" in shipping["name"] + shipping["description"]
    assert "per order" in shipping["description"].lower()
    assert "duties and taxes included" in shipping["description"].lower()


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


@pytest.mark.parametrize("configured,previous", [
    ("*", None),
    ("*", ["US"]),
    ("CA,GB", ["CA", "GB", "US"]),
])
def test_open_checkout_with_outdated_destinations_is_safely_replaced(client, db, checkout, monkeypatch, configured, previous):
    monkeypatch.setattr(settings, "SUPPORTED_SHIPPING_COUNTRIES", configured)
    order, product, create, get = checkout
    orders.reserve_inventory(db, order)
    order.stripe_checkout_session_id = "cs_old"
    order.address_snapshot = {"detail_address": "Old destination"}
    db.commit()
    get.return_value = {"id": "cs_old", "status": "open", "payment_status": "unpaid",
                        "url": "https://checkout.stripe.com/c/pay/cs_old"}
    if previous is not None:
        get.return_value.update(shipping_address_collection={"allowed_countries": previous},
                                phone_number_collection={"enabled": True})
    expire = Mock(return_value={"id": "cs_old", "status": "expired", "payment_status": "unpaid"})
    monkeypatch.setattr("order_inventory.expire_stripe_checkout_session_api", expire)
    response = client.post(f"/api/orders/{order.id}/create-checkout-session", json={"return_url": RETURN_URL})
    assert response.status_code == 200 and response.json()["id"] == "cs_test_checkout_1"
    expire.assert_called_once_with("cs_old")
    create.assert_called_once()
    assert create.call_args.kwargs["shipping_address_collection"]["allowed_countries"] == sorted(supported_shipping_countries())
    db.refresh(order)
    db.refresh(product)
    assert order.address_snapshot is None
    assert order.inventory_reserved and product.stock == 8


@pytest.mark.parametrize("payment_status", ["paid", "unpaid"])
def test_replacing_old_destinations_cannot_double_charge_an_unclosed_session(client, db, checkout, monkeypatch, payment_status):
    order, product, create, get = checkout
    orders.reserve_inventory(db, order)
    order.stripe_checkout_session_id = "cs_old"
    db.commit()
    get.return_value = {
        **get.return_value, "id": "cs_old", "shipping_address_collection": {"allowed_countries": ["US"]},
    }
    expire = Mock(return_value={"id": "cs_old", "status": "complete", "payment_status": payment_status})
    monkeypatch.setattr("order_inventory.expire_stripe_checkout_session_api", expire)
    response = client.post(f"/api/orders/{order.id}/create-checkout-session", json={"return_url": RETURN_URL})
    if payment_status == "paid":
        assert response.status_code == 200 and response.json()["status"] == "PAID"
    else:
        assert response.status_code == 409
    expire.assert_called_once_with("cs_old")
    create.assert_not_called()
    db.refresh(order)
    db.refresh(product)
    assert order.stripe_checkout_session_id == "cs_old"
    assert order.inventory_reserved and product.stock == 8


def test_bad_destination_configuration_does_not_reserve_inventory_or_open_checkout(client, db, checkout, monkeypatch):
    order, product, create, _ = checkout
    monkeypatch.setattr(settings, "SUPPORTED_SHIPPING_COUNTRIES", "US,ZZ")
    response = client.post(f"/api/orders/{order.id}/create-checkout-session", json={"return_url": RETURN_URL})
    assert response.status_code == 503, response.text
    create.assert_not_called()
    db.refresh(order)
    db.refresh(product)
    assert not order.inventory_reserved and product.stock == 10
    assert order.stripe_checkout_session_id is None and order.checkout_attempt_id is None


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


def test_checkout_ignores_client_shipping_and_country_overrides(client, db, checkout, monkeypatch):
    monkeypatch.setattr(settings, "SUPPORTED_SHIPPING_COUNTRIES", "JP,GB")
    order, _, create, _ = checkout
    response = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={
            "return_url": RETURN_URL,
            "shipping_address": {"country": "CA"}, "shipping_name": "Client replacement",
            "shipping_address_collection": {"allowed_countries": ["CA"]},
            "phone_number_collection": {"enabled": False},
        },
    )
    assert response.status_code == 200
    kwargs = create.call_args.kwargs
    assert kwargs["shipping_address_collection"] == {"allowed_countries": ["GB", "JP"]}
    assert kwargs["phone_number_collection"] == {"enabled": True}
    assert "shipping" not in kwargs["payment_intent_data"]
    db.refresh(order)
    assert order.address_snapshot is None


def test_stripe_checkout_transport_encodes_nested_shipping_and_line_items(monkeypatch):
    monkeypatch.setattr(settings, "SUPPORTED_SHIPPING_COUNTRIES", "*")
    countries = sorted(supported_shipping_countries())
    api_cred = "_".join(["sk", "test", "unit"])
    monkeypatch.setattr(payment_utils.settings, "STRIPE_SECRET_KEY", api_cred)
    response = Mock()
    response.json.return_value = {"object": "checkout.session", "livemode": False, "id": "cs_test_transport", "url": "https://checkout.stripe.com/c/pay/cs_test_transport"}
    post = Mock(return_value=response)
    monkeypatch.setattr(payment_utils.requests, "post", post)

    payment_utils.create_stripe_checkout_session_api(
        mode="payment",
        success_url=RETURN_URL,
        cancel_url=RETURN_URL,
        client_reference_id="checkout-order",
        line_items=[{"quantity": 1, "price_data": {"currency": "usd", "unit_amount": 8000, "product_data": {"name": "Kit"}}}],
        payment_intent_data={"statement_descriptor_suffix": "FIGURE"},
        shipping_address_collection={"allowed_countries": countries},
        phone_number_collection={"enabled": True},
        idempotency_key="idem-1",
    )
    encoded = dict(post.call_args.kwargs["data"])
    assert encoded["mode"] == "payment"
    assert encoded["line_items[0][price_data][unit_amount]"] == "8000"
    assert encoded["payment_intent_data[statement_descriptor_suffix]"] == "FIGURE"
    assert encoded["billing_address_collection"] == "required"
    assert [encoded[f"shipping_address_collection[allowed_countries][{i}]"] for i in range(237)] == countries
    assert encoded["phone_number_collection[enabled]"] == "true"
    assert not any(k.startswith("payment_intent_data[shipping]") for k in encoded)
    assert post.call_args.kwargs["headers"]["Idempotency-Key"] == "idem-1"
    response.raise_for_status.assert_called_once()
