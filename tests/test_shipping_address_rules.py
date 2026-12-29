"""US DDP shipping validation for Stripe Checkout and fulfillment."""
import re

import pytest

from shipping_address_rules import (
    RULES, ShippingAddressError, checkout_address, stripe_shipping_address, validate_address,
)

VALID = {
    "recipient_name": "Test Recipient",
    "country": "US",
    "state": "CA",
    "city": "San Jose",
    "zip_code": "95131",
    "detail_address": "2211 N First Street\nBuilding 17",
    "phone": "+1 555 0100",
}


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
def test_invalid_or_non_us_shipping_is_rejected(field, value, error):
    with pytest.raises(ShippingAddressError) as exc:
        validate_address({**VALID, field: value})
    assert exc.value.fields[field] == error


@pytest.mark.parametrize(
    "state_input,expected_state,zip_input,expected_zip",
    [
        ("CA", "CA", "95131", "95131"),
        ("California", "CA", "95131-1234", "95131-1234"),
        ("wyoming", "WY", "82801", "82801"),
        ("New York", "NY", "１０００１", "10001"),
    ],
)
def test_valid_us_addresses_normalize_state_and_zip(state_input, expected_state, zip_input, expected_zip):
    saved = validate_address({**VALID, "state": state_input, "zip_code": zip_input})
    assert saved["country"] == "US"
    assert saved["state"] == expected_state
    assert saved["zip_code"] == expected_zip


@pytest.mark.parametrize("field", list(VALID))
def test_null_or_missing_cannot_bypass_required_fields(field):
    missing = {key: value for key, value in VALID.items() if key != field}
    for payload in (missing, {**VALID, field: None}):
        with pytest.raises(ShippingAddressError) as exc:
            validate_address(payload)
        assert exc.value.fields[field] == "required"


@pytest.mark.parametrize("field", list(VALID))
def test_address_length_limits(field):
    with pytest.raises(ShippingAddressError) as exc:
        validate_address({**VALID, field: "a" * (RULES["limits"][field] + 1)})
    assert field in exc.value.fields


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


def test_all_documented_postal_examples():
    for country, rule in RULES["countries"].items():
        if rule["postal_pattern"] and rule["postal_example"]:
            assert re.fullmatch(rule["postal_pattern"], rule["postal_example"], re.ASCII | re.IGNORECASE), country


def test_recipient_limits_and_unicode():
    for recipient in ("", "   ", "名" * 301):
        with pytest.raises(ShippingAddressError):
            validate_address({**VALID, "recipient_name": recipient})
    for recipient in ("王小明 José O’Neil", "名" * 300):
        data = validate_address({**VALID, "recipient_name": "  " + recipient})
        assert data["recipient_name"] == recipient


def test_sanctioned_destinations_are_not_shippable():
    unsupported = {"CU", "IR", "KP", "SY"}
    assert set(RULES["unsupported_countries"]) == unsupported
    assert unsupported.isdisjoint(RULES["countries"])
    for code in unsupported:
        with pytest.raises(ShippingAddressError) as error:
            validate_address({**VALID, "country": code, "state": "", "zip_code": ""})
        assert error.value.detail["fields"]["country"] == "country_invalid"


def test_checkout_address_requires_explicit_shipping_even_when_billing_is_complete():
    shipping = stripe_shipping_address(VALID)
    session = {"customer_details": shipping, "collected_information": {"shipping_details": None}}
    with pytest.raises(ShippingAddressError):
        checkout_address(session)
    session["shipping_address_collection"] = {"allowed_countries": ["US"]}
    with pytest.raises(ShippingAddressError):
        checkout_address(session)


def test_checkout_address_normalizes_stripe_fields_and_ignores_billing():
    session = {
        "customer_details": {"phone": VALID["phone"], "name": "Buyer", "address": {"country": "CA"}},
        "collected_information": {"shipping_details": {
            "name": "  Test Recipient ",
            "address": {
                "country": "US", "state": "California", "city": "San Jose", "postal_code": "９５１３１",
                "line1": "2211 N First Street", "line2": None,
            },
        }},
    }
    assert checkout_address(session) == {**VALID, "detail_address": "2211 N First Street"}


@pytest.mark.parametrize("shipping", [
    {"name": "Test Recipient", "address": None},
    {"name": "Test Recipient", "address": {"country": "CN"}},
    {"name": "Test Recipient", "address": {
        "country": "US", "state": "CA", "city": "San Jose", "postal_code": "95131",
        "line1": "", "line2": "Building 17",
    }},
])
def test_incomplete_shipping_details_block_fulfillment(shipping):
    session = {"customer_details": {"phone": VALID["phone"]}, "collected_information": {"shipping_details": shipping}}
    with pytest.raises(ShippingAddressError):
        checkout_address(session)
