"""Stripe REST API v1 client and webhook signature verification."""

import hashlib
import hmac
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests
from fastapi import HTTPException

from config import allowed_web_origins, settings

STRIPE_TIMEOUT_SECONDS = 15
STRIPE_WEBHOOK_TOLERANCE_SECONDS = 300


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
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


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
    subscription_data: dict[str, Any] | None = None,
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
    if payment_intent_data:
        payload["payment_intent_data"] = payment_intent_data
    if subscription_data:
        payload["subscription_data"] = subscription_data

    response = requests.post(
        f"{_stripe_api_base()}/v1/checkout/sessions",
        headers=_stripe_headers(idempotency_key),
        data=_encode_stripe_form(payload),
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def get_stripe_checkout_session_api(
    session_id: str,
    *,
    expand: list[str] | None = None,
) -> dict[str, Any]:
    params = _encode_stripe_form({"expand": expand}) if expand else None
    response = requests.get(
        f"{_stripe_api_base()}/v1/checkout/sessions/{session_id}",
        headers=_stripe_headers(),
        params=params,
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def expire_stripe_checkout_session_api(session_id: str) -> dict[str, Any]:
    response = requests.post(
        f"{_stripe_api_base()}/v1/checkout/sessions/{session_id}/expire",
        headers=_stripe_headers(),
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def get_stripe_payment_intent_api(
    payment_intent_id: str,
    *,
    expand: list[str] | None = None,
) -> dict[str, Any]:
    params = _encode_stripe_form({"expand": expand}) if expand else None
    response = requests.get(
        f"{_stripe_api_base()}/v1/payment_intents/{payment_intent_id}",
        headers=_stripe_headers(),
        params=params,
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def update_stripe_payment_intent_shipping_api(
    payment_intent_id: str,
    *,
    shipping: dict[str, Any],
    metadata: dict[str, str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"shipping": shipping}
    if metadata:
        payload["metadata"] = metadata
    response = requests.post(
        f"{_stripe_api_base()}/v1/payment_intents/{payment_intent_id}",
        headers=_stripe_headers(),
        data=_encode_stripe_form(payload),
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
    response = requests.post(
        f"{_stripe_api_base()}/v1/refunds",
        headers=_stripe_headers(idempotency_key),
        data=_encode_stripe_form(payload),
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def get_stripe_refund_api(refund_id: str) -> dict[str, Any]:
    response = requests.get(
        f"{_stripe_api_base()}/v1/refunds/{refund_id}",
        headers=_stripe_headers(),
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def get_stripe_subscription_api(
    subscription_id: str,
    *,
    expand: list[str] | None = None,
) -> dict[str, Any]:
    params = _encode_stripe_form({"expand": expand}) if expand else None
    response = requests.get(
        f"{_stripe_api_base()}/v1/subscriptions/{subscription_id}",
        headers=_stripe_headers(),
        params=params,
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def modify_stripe_subscription_api(
    subscription_id: str,
    *,
    price_id: str | None = None,
    subscription_item_id: str | None = None,
    cancel_at_period_end: bool | None = None,
    proration_behavior: str | None = None,
    payment_behavior: str | None = None,
    metadata: dict[str, str] | None = None,
    expand: list[str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if price_id:
        item_entry: dict[str, Any] = {"price": price_id}
        if subscription_item_id:
            item_entry["id"] = subscription_item_id
        payload["items"] = [item_entry]
    if cancel_at_period_end is not None:
        payload["cancel_at_period_end"] = cancel_at_period_end
    if proration_behavior:
        payload["proration_behavior"] = proration_behavior
    if payment_behavior:
        payload["payment_behavior"] = payment_behavior
    if metadata:
        payload["metadata"] = metadata
    if expand:
        payload["expand"] = expand

    response = requests.post(
        f"{_stripe_api_base()}/v1/subscriptions/{subscription_id}",
        headers=_stripe_headers(),
        data=_encode_stripe_form(payload),
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def cancel_stripe_subscription_api(subscription_id: str) -> dict[str, Any]:
    response = requests.delete(
        f"{_stripe_api_base()}/v1/subscriptions/{subscription_id}",
        headers=_stripe_headers(),
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def get_stripe_invoice_api(invoice_id: str) -> dict[str, Any]:
    response = requests.get(
        f"{_stripe_api_base()}/v1/invoices/{invoice_id}",
        headers=_stripe_headers(),
        timeout=STRIPE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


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

    timestamp_str = None
    v1_signatures: list[str] = []
    for item in sig_header.split(","):
        part = item.strip()
        if "=" not in part:
            continue
        key, val = part.split("=", 1)
        if key == "t":
            timestamp_str = val
        elif key == "v1" and val:
            v1_signatures.append(val)

    if not timestamp_str or not v1_signatures:
        return False

    try:
        timestamp = int(timestamp_str)
    except ValueError:
        return False

    if tolerance_seconds > 0 and abs(int(time.time()) - timestamp) > tolerance_seconds:
        return False

    signed_payload = f"{timestamp}.".encode("utf-8") + body
    expected_sig = hmac.new(
        webhook_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()
    return any(hmac.compare_digest(expected_sig, candidate) for candidate in v1_signatures)
