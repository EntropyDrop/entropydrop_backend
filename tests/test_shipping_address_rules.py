"""US DDP shipping address validation and Stripe shipping payload checks."""
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from auth import get_current_user
from main import app
from models import User, ShippingAddress, Order, ModelSalesLimit
from routers import order as orders
from shipping_address_rules import RULES, ShippingAddressError, validate_address, stripe_shipping_address

VALID = {
    "recipient_name": "Test Recipient",
    "country": "US",
    "state": "CA",
    "city": "San Jose",
    "zip_code": "95131",
    "detail_address": "2211 N First Street\nBuilding 17",
    "phone": "+1 555 0100",
    "is_default": False,
}


@pytest.fixture
def buyer(db):
    user = User(id="address-buyer", email="address@example.test", username="Buyer")
    db.add(user)
    db.commit()
    app.dependency_overrides[get_current_user] = lambda: user
    yield user
    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("recipient_name", " ", "required"),
        ("country", "China", "too_long"),
        ("country", "ZZ", "country_invalid"),
        ("country", "CU", "country_invalid"),
        ("country", "IR", "country_invalid"),
        ("country", "KP", "country_invalid"),
        ("country", "SY", "country_invalid"),
        ("country", "CA", "country_unsupported"),
        ("country", "CN", "country_unsupported"),
        ("country", "GB", "country_unsupported"),
        ("country", "JP", "country_unsupported"),
        ("country", "AE", "country_unsupported"),
        ("country", "", "required"),
        ("state", " ", "required"),
        ("state", "Not a state", "state_invalid"),
        ("city", "", "required"),
        ("zip_code", "", "required"),
        ("zip_code", "abc", "postal_format"),
        ("detail_address", "", "required"),
        ("detail_address", "a" * 601, "street_length"),
        ("phone", " ", "required"),
    ],
)
def test_invalid_or_non_us_create_is_rejected_without_changing_defaults(client, db, buyer, field, value, error):
    default = ShippingAddress(user_id=buyer.id, **{**VALID, "is_default": True})
    db.add(default)
    db.commit()
    payload = {**VALID, field: value, "is_default": True}
    response = client.post("/api/addresses", json=payload)
    assert response.status_code == 422
    assert response.json()["detail"]["fields"][field] == error
    assert db.query(ShippingAddress).filter_by(user_id=buyer.id).count() == 1
    db.refresh(default)
    assert default.is_default


@pytest.mark.parametrize(
    "state_input,expected_state,zip_input,expected_zip",
    [
        ("CA", "CA", "95131", "95131"),
        ("California", "CA", "95131-1234", "95131-1234"),
        ("wyoming", "WY", "82801", "82801"),
        ("New York", "NY", "１０００１", "10001"),
    ],
)
def test_valid_us_addresses_normalize_state_and_zip(client, buyer, state_input, expected_state, zip_input, expected_zip):
    payload = {**VALID, "state": state_input, "zip_code": zip_input}
    response = client.post("/api/addresses", json=payload)
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["country"] == "US"
    assert saved["state"] == expected_state
    assert saved["zip_code"] == expected_zip


def test_legacy_non_us_address_can_be_upgraded_to_valid_us_address_atomically(client, db, buyer):
    address = ShippingAddress(user_id=buyer.id, **{**VALID, "country": "AE", "state": "", "city": "Dubai", "zip_code": ""})
    db.add(address)
    db.commit()
    response = client.put(f"/api/addresses/{address.id}", json={"country": "US", "is_default": True})
    assert response.status_code == 422
    assert response.json()["detail"]["fields"] == {"state": "required", "zip_code": "required"}
    db.refresh(address)
    assert address.country == "AE" and not address.is_default
    response = client.put(
        f"/api/addresses/{address.id}",
        json={"country": "US", "state": "California", "city": "San Jose", "zip_code": "95131"},
    )
    assert response.status_code == 200
    assert response.json()["state"] == "CA"


@pytest.mark.parametrize("field", ["recipient_name", "country", "state", "zip_code", "phone"])
def test_explicit_null_cannot_bypass_required_fields_on_update(client, db, buyer, field):
    address = ShippingAddress(user_id=buyer.id, **VALID)
    db.add(address)
    db.commit()
    response = client.put(f"/api/addresses/{address.id}", json={field: None})
    assert response.status_code == 422
    db.refresh(address)
    assert getattr(address, field) == VALID[field]


@pytest.mark.parametrize(
    "legacy_override",
    [
        {"state": "", "zip_code": ""},
        {"country": "CA", "state": "ON", "zip_code": "K1A 0B1"},
    ],
)
def test_legacy_incomplete_or_non_us_address_is_readable_but_must_be_corrected_before_reuse(
    client, db, buyer, monkeypatch, legacy_override
):
    bad_fields = {**VALID, **legacy_override}
    address = ShippingAddress(user_id=buyer.id, **bad_fields)
    order = Order(
        user_id=buyer.id,
        order_type="print",
        status="pending_payment",
        price=40,
        total_price=40,
        address_snapshot=deepcopy(bad_fields),
    )
    product = ModelSalesLimit(model_type="Address Test", order_type="print", stock=10, price=40)
    db.add_all([address, order, product])
    db.commit()
    create = Mock()
    monkeypatch.setattr(orders, "create_stripe_checkout_session_api", create)
    assert client.get("/api/addresses").status_code == 200
    before = deepcopy(order.address_snapshot)
    response = client.post("/api/orders", json={"order_type": "print", "model_type": product.model_type, "address_id": address.id})
    assert response.status_code == 409
    response = client.post(
        f"/api/orders/{order.id}/create-checkout-session",
        json={"return_url": "http://localhost:5173/credits?payment_redirect=1"},
    )
    assert response.status_code == 409
    create.assert_not_called()
    db.refresh(order)
    assert order.address_snapshot == before


def test_stripe_shipping_payload_splits_lines_and_enforces_us_ddp():
    payload = stripe_shipping_address({**VALID, "state": "california", "zip_code": "９５１３１"})
    assert payload == {
        "name": "Test Recipient",
        "phone": "+1 555 0100",
        "address": {
            "country": "US",
            "state": "CA",
            "city": "San Jose",
            "postal_code": "95131",
            "line1": "2211 N First Street",
            "line2": "Building 17",
        },
    }
    with pytest.raises(ShippingAddressError) as err:
        stripe_shipping_address({**VALID, "country": "CA", "state": "ON", "zip_code": "K1A 0B1"})
    assert err.value.fields["country"] == "country_unsupported"


def test_all_documented_postal_examples_and_shared_frontend_snapshot():
    for country, rule in RULES["countries"].items():
        if rule["postal_pattern"] and rule["postal_example"]:
            import re

            assert re.fullmatch(rule["postal_pattern"], rule["postal_example"], re.ASCII | re.IGNORECASE), country
    frontend = Path(__file__).resolve().parents[2] / "entropydrop_frontend/src/constants/shipping-address-rules.json"
    if frontend.exists():
        assert json.loads(frontend.read_text()) == RULES


def test_recipient_limits_and_unicode(client, db, buyer):
    for recipient in ("", "   ", "名" * 301):
        response = client.post("/api/addresses", json={**VALID, "recipient_name": recipient})
        assert response.status_code == 422
    missing = {key: value for key, value in VALID.items() if key != "recipient_name"}
    assert client.post("/api/addresses", json=missing).status_code == 422
    assert db.query(ShippingAddress).filter_by(user_id=buyer.id).count() == 0
    for recipient in ("王小明 José O’Neil", "名" * 300):
        response = client.post(
            "/api/addresses",
            json={**VALID, "recipient_name": "  " + recipient if len(recipient) < 300 else recipient},
        )
        assert response.status_code == 200, response.text
        assert response.json()["recipient_name"] == recipient


def test_missing_recipient_is_readable_but_requires_explicit_correction(client, db, buyer):
    address = ShippingAddress(user_id=buyer.id, **{**VALID, "recipient_name": ""})
    db.add(address)
    db.commit()
    assert client.get("/api/addresses").json()[0]["recipient_name"] == ""
    assert client.put(f"/api/addresses/{address.id}", json={"city": "San Jose"}).status_code == 422
    response = client.put(f"/api/addresses/{address.id}", json={"recipient_name": "Correct Recipient"})
    assert response.status_code == 200
    db.refresh(address)
    assert address.recipient_name == "Correct Recipient"


def test_sanctioned_destinations_are_not_shippable():
    unsupported = {"CU", "IR", "KP", "SY"}
    assert set(RULES["unsupported_countries"]) == unsupported
    assert unsupported.isdisjoint(RULES["countries"])
    for code in unsupported:
        with pytest.raises(ShippingAddressError) as error:
            validate_address({**VALID, "country": code, "state": "", "zip_code": ""})
        assert error.value.detail["fields"]["country"] == "country_invalid"
