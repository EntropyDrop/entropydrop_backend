import pytest
from unittest.mock import patch

from auth import get_current_user
from models import CreditLog, Order, User


@pytest.fixture(autouse=True)
def mock_auth(db):
    user = User(
        id="user123",
        email="test_credit@example.com",
        username="Credit User",
        credits=50,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    from main import app

    app.dependency_overrides[get_current_user] = lambda: user
    yield user
    app.dependency_overrides.clear()


def test_get_credit_packages(client):
    response = client.get("/skin/api/credits/packages")
    assert response.status_code == 200
    packages = response.json()
    assert packages[0] == {"dollars": 5, "credits": 50}


@pytest.mark.parametrize("bad_amount", [0, 1, 2, 4, 4.5, 5.25, 7, 15, 100, 200, 201, -5, True])
def test_purchase_credits_rejects_invalid_amounts(client, bad_amount):
    response = client.post("/skin/api/credits/purchase", json={"amount": bad_amount})
    assert response.status_code in (400, 422)


@patch("routers.credit.create_stripe_checkout_session_api")
def test_purchase_credits_creates_stripe_session(mock_create_session, client):
    mock_create_session.return_value = {
        "id": "cs_test_credit_111",
        "url": "https://checkout.stripe.com/c/pay/cs_test_credit_111",
    }
    response = client.post("/skin/api/credits/purchase", json={"amount": 5})
    assert response.status_code == 200
    data = response.json()
    assert data == {
        "session_id": "cs_test_credit_111",
        "checkout_url": "https://checkout.stripe.com/c/pay/cs_test_credit_111",
        "amount": 5,
        "credits": 50,
    }
    kwargs = mock_create_session.call_args.kwargs
    assert kwargs["payment_intent_data"]["statement_descriptor_suffix"] == "CREDITS"
    assert "shipping_address_collection" not in kwargs
    assert "phone_number_collection" not in kwargs
    product_data = kwargs["line_items"][0]["price_data"]["product_data"]
    assert product_data["name"] == "EntropyDrop Credit Pack (50 Credits)"
    assert "eligible EntropyDrop digital features" in product_data["description"]
    assert kwargs["metadata"]["kind"] == "credits"
    assert kwargs["metadata"]["credits"] == "50"
    assert "$1.00" not in product_data["description"]


def stripe_credit_session(
    session_id,
    *,
    payment_status="paid",
    user_id="user123",
    credits=100,
    amount_total=1000,
    amount_refunded=0,
):
    return {
        "id": session_id,
        "mode": "payment",
        "status": "complete",
        "payment_status": payment_status,
        "currency": "usd",
        "amount_total": amount_total,
        "created": 1736512496,
        "client_reference_id": f"credit:{user_id}:{credits}:abcd1234",
        "metadata": {
            "kind": "credits",
            "user_id": user_id,
            "credits": str(credits),
            "amount_cents": str(amount_total),
        },
        "payment_intent": {
            "id": "pi_credit_111",
            "status": "succeeded",
            "amount": amount_total,
            "amount_received": amount_total,
            "currency": "usd",
            "created": 1736512496,
            "latest_charge": {
                "id": "ch_credit_111",
                "amount": amount_total,
                "amount_refunded": amount_refunded,
                "refunded": amount_refunded >= amount_total and amount_total > 0,
            },
        },
    }


@patch("routers.credit.get_stripe_checkout_session_api")
def test_capture_credits_success_and_idempotency(mock_get_session, client, db):
    mock_get_session.return_value = stripe_credit_session("cs_test_credit_111")

    payload = {"session_id": "cs_test_credit_111"}
    response = client.post("/skin/api/credits/capture", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["credits_awarded"] == 100
    assert data["new_balance"] == 150

    log = db.query(CreditLog).filter(CreditLog.user_id == "user123").first()
    assert log is not None
    assert log.amount == 100
    assert log.action == "purchase"
    assert log.source == "Stripe: cs_test_credit_111"
    saved_order = db.query(Order).filter_by(id=log.id).one()
    assert saved_order.total_price == 10.0
    assert saved_order.stripe_payment_intent_id == "pi_credit_111"

    assert client.post("/api/credits/capture", json=payload).json()["duplicate"] is True
    assert db.query(Order).count() == 1
    records = client.get("/api/orders", params={"include_credit_purchases": True}).json()["items"]
    assert len(records) == 1
    assert records[0]["credits"] == 100
    assert records[0]["total_price"] == 10.0
    assert records[0]["stripe_payment_intent_id"] == "pi_credit_111"
    assert client.get("/api/orders").json()["items"] == []


@patch("routers.order.get_stripe_checkout_session_api")
def test_historical_purchase_orders_verify_stripe_on_download(mock_get_session, client, db):
    db.add_all(
        [
            CreditLog(id="old-credit", user_id="user123", amount=100, action="purchase", source="Stripe: cs_test_old_111"),
            CreditLog(id="reward", user_id="user123", amount=100, action="subscription_grant", source="Stripe: cs_test_old_222"),
            CreditLog(id="other", user_id="other-user", amount=100, action="purchase", source="Stripe: cs_test_old_333"),
        ]
    )
    db.flush()
    db.add(Order(id="membership", user_id="user123", order_type="subscription", status="paid"))
    db.commit()

    params = {"include_credit_purchases": True, "page_size": 1}
    latest = client.get("/api/orders", params=params).json()
    assert latest["total"] == latest["total_pages"] == 2
    assert latest["items"][0]["id"] == "membership"
    older = client.get("/api/orders", params={**params, "page": 2}).json()["items"][0]
    assert older["id"] == "credit:old-credit"
    assert older["credits"] == 100
    assert older["total_price"] is None
    assert client.get("/skin/api/orders/credit:old-credit").json() == older
    assert client.get("/api/orders/credit:other/credit-payment").status_code == 404
    assert client.get("/api/orders/credit:reward/credit-payment").status_code == 404
    mock_get_session.assert_not_called()

    url = "/api/orders/credit:old-credit/credit-payment"
    mock_get_session.return_value = stripe_credit_session("cs_test_old_111", user_id="other-user")
    assert client.get(url).status_code == 409
    mock_get_session.return_value = stripe_credit_session("cs_test_old_111", amount_refunded=400)
    paid = client.get(url).json()
    assert paid["total_price"] == 10.0
    assert paid["status"] == "partially_refunded"
    assert db.query(Order).count() == 1


@patch("routers.credit.get_stripe_checkout_session_api")
def test_capture_credits_invalid_metadata(mock_get_session, client):
    mock_get_session.return_value = {
        "id": "cs_test_wrong_kind",
        "mode": "payment",
        "payment_status": "paid",
        "currency": "usd",
        "amount_total": 1000,
        "metadata": {"kind": "order", "order_id": "ORD123"},
    }
    response = client.post("/skin/api/credits/capture", json={"session_id": "cs_test_wrong_kind"})
    assert response.status_code == 400


@patch("routers.credit.get_stripe_checkout_session_api")
def test_capture_credits_wrong_user(mock_get_session, client):
    mock_get_session.return_value = stripe_credit_session("cs_test_foreign", user_id="user456")
    response = client.post("/skin/api/credits/capture", json={"session_id": "cs_test_foreign"})
    assert response.status_code == 403
