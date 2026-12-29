"""Representative expanded Stripe objects for checkout contract tests."""


def paid_intent(intent_id, charge_id, amount, *, created=None, refunded=0):
    return {
        "object": "payment_intent", "id": intent_id, "status": "succeeded",
        "currency": "usd", "amount": amount, "amount_received": amount,
        **({"created": created} if created is not None else {}),
        "latest_charge": {
            "object": "charge", "id": charge_id, "payment_intent": intent_id,
            "status": "succeeded", "currency": "usd", "paid": True, "captured": True,
            "amount": amount, "amount_captured": amount, "amount_refunded": refunded,
            "refunded": refunded >= amount > 0, "disputed": False,
        },
    }
