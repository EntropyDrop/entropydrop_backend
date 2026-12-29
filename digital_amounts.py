"""One USD price, no shipping or discounts. Keep quoted and captured amounts distinct."""
from dataclasses import dataclass
import re

from fastapi import HTTPException

from stripe_ids import valid_stripe_id


@dataclass(frozen=True)
class DigitalAmounts:
    quoted: int
    tax: int
    total: int
    behavior: str

    def order_fields(self):
        return {
            "price": self.quoted / 100,
            "total_price": self.total / 100,
            "stripe_tax_cents": self.tax,
            "stripe_tax_behavior": self.behavior,
        }


def _require(condition):
    if not condition:
        raise HTTPException(400, "Stripe payment amount or currency mismatch")


def _cents(value):
    _require(type(value) is int and value >= 0)
    return value


def digital_amounts(session, *, legacy_total=False) -> DigitalAmounts:
    """Use the immutable purchase metadata, never today's tax settings or price difference alone."""
    meta = session.get("metadata")
    _require(isinstance(meta, dict) and session.get("currency") == "usd")
    total = _cents(session.get("amount_total"))
    raw = meta.get("amount_cents")
    if legacy_total and raw is None and not meta.get("purchase_id"):
        raw = str(total)
    _require(isinstance(raw, str) and re.fullmatch(r"[1-9][0-9]{0,7}", raw))
    quoted = int(raw)
    behavior = meta.get("tax_behavior", "disabled")
    _require(behavior in ("disabled", "inclusive", "exclusive"))
    details = session.get("total_details")
    auto = session.get("automatic_tax")
    taxed = behavior != "disabled"
    if taxed:
        _require(meta.get("purchase_id") and isinstance(details, dict) and isinstance(auto, dict))
        _require(auto.get("enabled") is True and auto.get("status") == "complete")
    elif auto is not None:
        _require(isinstance(auto, dict) and auto.get("enabled") is False)
    if taxed or "amount_subtotal" in session:
        _require(_cents(session.get("amount_subtotal")) == quoted)
    tax = 0
    if details is not None:
        _require(isinstance(details, dict) and _cents(details.get("amount_discount")) == 0)
        shipping = details.get("amount_shipping")
        _require(shipping is None or _cents(shipping) == 0)
        tax = _cents(details.get("amount_tax"))
    _require(not session.get("shipping_cost") and (taxed or tax == 0))
    _require(total == quoted + (tax if behavior == "exclusive" else 0) and tax < total)
    return DigitalAmounts(quoted, tax, total, behavior)


def requested_invoice_id(session):
    """Only return an ID from this site's invoice-enabled digital Checkout."""
    metadata = session.get("metadata") or {}
    if not metadata.get("purchase_id") or metadata.get("invoice_requested") != "true":
        return None
    invoice = session.get("invoice")
    if isinstance(invoice, dict) and invoice.get("object") != "invoice":
        return None
    invoice_id = invoice.get("id") if isinstance(invoice, dict) else invoice
    if valid_stripe_id(invoice_id):
        return invoice_id
    return None


def verified_paid_invoice(session, amounts):
    """Only expose paid invoices expanded directly from the original Checkout Session."""
    invoice = session.get("invoice")
    if not isinstance(invoice, dict) or not requested_invoice_id(session):
        return None
    metadata, source = invoice.get("metadata"), session["metadata"]
    if (not isinstance(metadata, dict)
            or any(metadata.get(k) != source.get(k) for k in ("purchase_id", "kind"))
            or not session.get("customer") or invoice.get("customer") != session["customer"]
            or invoice.get("status") != "paid" or invoice.get("currency") != "usd"):
        return None
    for key, expected in (("amount_paid", amounts.total), ("total", amounts.total), ("amount_remaining", 0)):
        if type(invoice.get(key)) is not int or invoice[key] != expected:
            return None
    return invoice
