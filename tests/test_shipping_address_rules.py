"""Destination and postal validation for Stripe Checkout and fulfillment."""
import re

import pytest

from config import Settings, settings
from shipping_address_rules import (
    RULES, ShippingAddressError, checkout_address, stripe_shipping_address,
    supported_shipping_countries, validate_address,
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


@pytest.mark.parametrize("configuration", [
    pytest.param(Settings.model_fields["SUPPORTED_SHIPPING_COUNTRIES"].default, id="default"),
    pytest.param("", id="empty"),
    pytest.param("*", id="all"),
])
def test_default_countries_intersect_stripe_and_local_address_rules(monkeypatch, configuration):
    monkeypatch.setattr(settings, "SUPPORTED_SHIPPING_COUNTRIES", configuration)
    # These postal territories have local rules but lack Checkout destinations.
    excluded = {"AS", "CC", "CX", "FM", "HM", "MH", "MP", "NF", "PW", "UM", "VI"}
    countries = supported_shipping_countries()
    assert countries == set(RULES["countries"]) - excluded
    assert len(countries) == 237
    assert {"US", "CA", "CN", "GB", "HK", "IE", "JP", "KR", "TW", "AU", "AE", "BR"} <= countries
    assert countries.isdisjoint({"CU", "IR", "KP", "SY", "ZZ"})


def test_configured_destinations_are_normalized_and_deduplicated(monkeypatch):
    monkeypatch.setattr(settings, "SUPPORTED_SHIPPING_COUNTRIES", " ca,GB , CA ")
    assert supported_shipping_countries() == {"CA", "GB"}


def test_all_offered_destinations_have_a_valid_shipping_round_trip(monkeypatch):
    monkeypatch.setattr(settings, "SUPPORTED_SHIPPING_COUNTRIES", "*")
    # Some rules have patterns but no recorded sample postcode.
    samples = {"CK": "1234", "HN": "12345", "IQ": "12345", "PF": "98701"}
    for country in sorted(supported_shipping_countries()):
        rule = RULES["countries"][country]
        address = {"country": country, "line1": "1 Main St"}
        if rule["city_required"]:
            address["city"] = "Test City"
        if rule["state_required"]:
            address["state"] = next(iter(rule.get("states", {})), "Test Region")
        if rule["postal_required"]:
            address["postal_code"] = rule["postal_example"] or samples[country]
        session = {
            "customer_details": {"phone": VALID["phone"]},
            "collected_information": {"shipping_details": {"name": "Test Recipient", "address": address}},
        }
        saved = checkout_address(session)
        assert stripe_shipping_address(saved)["address"]["country"] == country


@pytest.mark.parametrize("configuration", ["US,ZZ", "CA,AS", "US,IR", "JP,USA", "*,US", "bad"])
def test_unavailable_or_mixed_country_configuration_is_not_silently_accepted(monkeypatch, configuration):
    monkeypatch.setattr(settings, "SUPPORTED_SHIPPING_COUNTRIES", configuration)
    with pytest.raises(ValueError):
        supported_shipping_countries()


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
def test_invalid_shipping_is_rejected(field, value, error):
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


def test_stripe_shipping_payload_splits_lines_and_uses_the_actual_destination():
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
    with pytest.raises(ShippingAddressError):
        stripe_shipping_address({**VALID, "country": "AS", "state": "AS", "zip_code": "96799"})


@pytest.mark.parametrize("country,state,city,postal", [
    ("CA", "ON", "Ottawa", "K1A 0B1"),
    ("CN", "上海市", "上海市", "200000"),
    ("JP", "東京都", "千代田区", "100-0001"),
    ("KR", "서울특별시", "종로구", "03154"),
    ("TW", "臺北市", "中正區", "100006"),
    ("IE", None, "Dublin", "D02 X285"),
    ("GB", None, "London", "SW1A 1AA"),
    ("FR", None, "Paris", "75001"),
    ("AE", None, "Dubai", None),
    ("SG", None, None, "018956"),
    ("HK", "Hong Kong Island", None, None),
    ("MO", None, None, None),
    ("VN", None, "Hanoi", "11517"),
    ("TZ", None, "Msasani", "14111"),
    ("PY", None, "Asunción", "001218"),
    ("KH", None, "Phnom Penh", "120209"),
    ("KZ", None, "Astana", "Z00Y5M7"),
    ("KZ", None, "Astana", "010013"),
])
def test_international_checkout_roundtrip_uses_local_address_fields(country, state, city, postal):
    stripe_address = {"country": country, "state": state, "city": city, "postal_code": postal, "line1": "1 Main St"}
    session = {
        "customer_details": {"phone": "+35315550100"},
        "collected_information": {"shipping_details": {"name": "José 林", "address": stripe_address}},
    }
    snapshot = checkout_address(session)
    assert snapshot == {
        "recipient_name": "José 林", "country": country, "state": state or "", "city": city or "",
        "zip_code": postal or "", "detail_address": "1 Main St", "phone": "+35315550100",
    }
    outgoing = stripe_shipping_address(snapshot)
    assert outgoing["address"] == {k: v for k, v in stripe_address.items() if v is not None}


def test_country_specific_postal_and_state_validation_remains_enforced():
    for country, state, postal in [("CA", "ON", "95131"), ("AU", "ZZZ", "2000"), ("JP", "東京都", "")]:
        with pytest.raises(ShippingAddressError):
            validate_address({**VALID, "country": country, "state": state, "zip_code": postal})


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


@pytest.mark.parametrize("collection", [
    {"allowed_countries": ["FR"]}, {"allowed_countries": []}, {"allowed_countries": "US"}, {},
])
def test_checkout_honors_the_actual_session_destination_list(collection):
    session = {
        "customer_details": {"phone": VALID["phone"]},
        "collected_information": {"shipping_details": stripe_shipping_address(VALID)},
        "shipping_address_collection": collection,
    }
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
