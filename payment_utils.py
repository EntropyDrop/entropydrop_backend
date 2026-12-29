"""Stripe REST API v1 client and webhook signature verification."""

import time
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests
import stripe
from fastapi import HTTPException

from config import allowed_web_origins, settings
from stripe_ids import valid_stripe_id

STRIPE_TIMEOUT_SECONDS = 15
STRIPE_WEBHOOK_TOLERANCE_SECONDS = 300
STRIPE_API_VERSION = "2026-12-16.endive"


class StripeNotConfiguredError(RuntimeError):
    """Raised when Stripe API credentials have not been configured."""


def validate_return_url(url: str | None, *, default_path: str = "/credits") -> str:
    allowed = allowed_web_origins()
    if not url or not str(url).strip():
        base_origin = allowed[0] if allowed else "https://entropydrop.com"
        return f"{base_origin}{default_path}"

    candidate = str(url).strip()
    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Invalid return URL")

    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin not in set(allowed):
        raise HTTPException(status_code=400, detail="Untrusted return URL origin")
    return candidate


def append_checkout_return_params(
    base_url: str | None,
    *,
    default_path: str = "/credits",
    include_session_id: bool = True,
    **extra: str,
) -> str:
    validated = validate_return_url(base_url, default_path=default_path)
    parsed = urlparse(validated)
    reserved_keys = {"session_id", "checkout_cancelled"} | set(extra.keys())
    existing_pairs = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k not in reserved_keys
    ]
    for key, val in extra.items():
        if val is not None:
            existing_pairs.append((key, str(val)))

    encoded_query = urlencode(existing_pairs)
    if include_session_id:
        session_tpl = "session_id={CHECKOUT_SESSION_ID}"
        encoded_query = f"{encoded_query}&{session_tpl}" if encoded_query else session_tpl

    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, encoded_query, parsed.fragment))


def _stripe_api_base() -> str:
    return (settings.STRIPE_API_BASE or "https://api.stripe.com").rstrip("/")


def _stripe_headers(idempotency_key: str | None = None) -> dict[str, str]:
    api_key = settings.STRIPE_SECRET_KEY.strip()
    if not api_key:
        raise StripeNotConfiguredError("Stripe API key is not configured")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Stripe-Version": STRIPE_API_VERSION,
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def _require_reference(value: str) -> None:
    if not valid_stripe_id(value):
        raise HTTPException(400, "Invalid Stripe reference")


def _provider_object(response, kind: str, reference: str | None = None) -> dict[str, Any]:
    """Bind an authenticated response to the exact resource requested, including mode."""
    response.raise_for_status()
    data = response.json()
    key = settings.STRIPE_SECRET_KEY.strip()
    # Stripe Refund objects have no livemode attribute.
    check_mode = kind != "refund" or (isinstance(data, dict) and "livemode" in data)
    if (not isinstance(data, dict) or data.get("object") != kind or not valid_stripe_id(data.get("id"))
            or (reference is not None and data["id"] != reference)
            or (check_mode and key.startswith(("sk_test_", "rk_test_")) and data.get("livemode") is not False)
            or (check_mode and key.startswith(("sk_live_", "rk_live_")) and data.get("livemode") is not True)):
        raise HTTPException(503, "Stripe resource could not be verified")
    return data


def _encode_stripe_form(data: dict[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for key, value in data.items():
        if value is None:
            continue
        full_key = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, dict):
            pairs.extend(_encode_stripe_form(value, full_key))
        elif isinstance(value, (list, tuple)):
            for idx, item in enumerate(value):
                item_key = f"{full_key}[{idx}]"
                if isinstance(item, dict):
                    pairs.extend(_encode_stripe_form(item, item_key))
                elif item is not None:
                    pairs.append((item_key, _scalar_to_stripe_str(item)))
        else:
            pairs.append((full_key, _scalar_to_stripe_str(value)))
    return pairs


def _scalar_to_stripe_str(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def create_stripe_checkout_session_api(
    *,
    mode: str,
    success_url: str,
    cancel_url: str,
    client_reference_id: str,
    line_items: list[dict[str, Any]],
    metadata: dict[str, str] | None = None,
    customer: str | None = None,
    customer_email: str | None = None,
    payment_intent_data: dict[str, Any] | None = None,
    billing_address_collection: str | None = "required",
    shipping_address_collection: dict[str, Any] | None = None,
    phone_number_collection: dict[str, Any] | None = None,
    consent_collection: dict[str, Any] | None = None,
    automatic_tax: dict[str, Any] | None = None,
    invoice_creation: dict[str, Any] | None = None,
    origin_context: str | None = None,
    integration_identifier: str | None = None,
    adaptive_pricing: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "mode": mode,
        "success_url": success_url,
        "cancel_url": cancel_url,
        "client_reference_id": client_reference_id,
        "line_items": line_items,
    }
    if metadata:
        payload["metadata"] = metadata
    if customer:
        payload["customer"] = customer
    elif customer_email:
        payload["customer_email"] = customer_email
    if billing_address_collection:
        payload["billing_address_collection"] = billing_address_collection
    if shipping_address_collection:
        payload["shipping_address_collection"] = shipping_address_collection
    if phone_number_collection:
        payload["phone_number_collection"] = phone_number_collection
    effective_consent = consent_collection
    if effective_consent is None and settings.STRIPE_REQUIRE_TOS_CONSENT:
        effective_consent = {"terms_of_service": "required"}
    if effective_consent:
        payload["consent_collection"] = effective_consent
    if payment_intent_data:
        payload["payment_intent_data"] = payment_intent_data
    for key, option in (
        ("automatic_tax", automatic_tax), ("invoice_creation", invoice_creation),
        ("origin_context", origin_context), ("integration_identifier", integration_identifier),
        ("adaptive_pricing", adaptive_pricing),
    ):
        if option is not None:
            payload[key] = option

    response = requests.post(
        f"{_stripe_api_base()}/v1/checkout/sessions",
        headers=_stripe_headers(idempotency_key),
        data=_encode_stripe_form(payload),
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    return _provider_object(response, "checkout.session")


def get_stripe_checkout_session_api(
    session_id: str,
    *,
    expand: list[str] | None = None,
) -> dict[str, Any]:
    params = _encode_stripe_form({"expand": expand}) if expand else None
    _require_reference(session_id)
    response = requests.get(
        f"{_stripe_api_base()}/v1/checkout/sessions/{session_id}",
        headers=_stripe_headers(),
        params=params,
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    return _provider_object(response, "checkout.session", session_id)


def expire_stripe_checkout_session_api(session_id: str) -> dict[str, Any]:
    _require_reference(session_id)
    response = requests.post(
        f"{_stripe_api_base()}/v1/checkout/sessions/{session_id}/expire",
        headers=_stripe_headers(),
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    return _provider_object(response, "checkout.session", session_id)


def get_stripe_payment_intent_api(
    payment_intent_id: str,
    *,
    expand: list[str] | None = None,
) -> dict[str, Any]:
    params = _encode_stripe_form({"expand": expand}) if expand else None
    _require_reference(payment_intent_id)
    response = requests.get(
        f"{_stripe_api_base()}/v1/payment_intents/{payment_intent_id}",
        headers=_stripe_headers(),
        params=params,
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    return _provider_object(response, "payment_intent", payment_intent_id)


def update_stripe_payment_intent_shipping_api(
    payment_intent_id: str,
    *,
    shipping: dict[str, Any],
    metadata: dict[str, str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"shipping": shipping}
    if metadata:
        payload["metadata"] = metadata
    _require_reference(payment_intent_id)
    response = requests.post(
        f"{_stripe_api_base()}/v1/payment_intents/{payment_intent_id}",
        headers=_stripe_headers(),
        data=_encode_stripe_form(payload),
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    return _provider_object(response, "payment_intent", payment_intent_id)


def get_stripe_charge_items_api(
    charge_id: str, resource: Literal["refunds", "disputes"]
) -> dict[str, Any]:
    """Read one payment's refund or dispute records without initiating an action."""
    if resource not in ("refunds", "disputes"):
        raise ValueError("Unsupported charge resource")
    _require_reference(charge_id)
    response = requests.get(
        f"{_stripe_api_base()}/v1/{resource}",
        headers=_stripe_headers(),
        params={"charge": charge_id, "limit": 100},
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def create_stripe_refund_api(
    *,
    payment_intent_id: str,
    amount_cents: int,
    idempotency_key: str,
    reason: str = "requested_by_customer",
    metadata: dict[str, str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "payment_intent": payment_intent_id,
        "amount": int(amount_cents),
        "reason": reason,
    }
    if metadata:
        payload["metadata"] = metadata
    _require_reference(payment_intent_id)
    response = requests.post(
        f"{_stripe_api_base()}/v1/refunds",
        headers=_stripe_headers(idempotency_key),
        data=_encode_stripe_form(payload),
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    return _provider_object(response, "refund")


def get_stripe_refund_api(refund_id: str) -> dict[str, Any]:
    _require_reference(refund_id)
    response = requests.get(
        f"{_stripe_api_base()}/v1/refunds/{refund_id}",
        headers=_stripe_headers(),
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    return _provider_object(response, "refund", refund_id)


def verify_stripe_webhook_signature(
    headers: dict[str, Any],
    body: bytes,
    webhook_secret: str,
    *,
    tolerance_seconds: int = STRIPE_WEBHOOK_TOLERANCE_SECONDS,
) -> bool:
    if not webhook_secret:
        return False

    normalized = {str(k).lower(): str(v) for k, v in headers.items()}
    sig_header = normalized.get("stripe-signature", "")
    if not sig_header:
        return False

    try:
        # The SDK enforces the lower timestamp bound. Reject future timestamps too.
        fields = [item.strip() for item in sig_header.split(",")]
        timestamp, = [int(item[2:]) for item in fields if item.startswith("t=")]
        if tolerance_seconds > 0 and timestamp > int(time.time()) + tolerance_seconds:
            return False
        return stripe.WebhookSignature.verify_header(
            body, ",".join(fields), webhook_secret, tolerance=tolerance_seconds,
        )
    except (stripe.SignatureVerificationError, ValueError, TypeError):
        return False
