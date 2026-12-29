"""Opaque Stripe references shared by HTTP, webhooks, reconciliation and storage."""
import re
from typing import TypeGuard

# Object identity comes from the authenticated API response and its relationships,
# never from a prefix. Only accept a single safe path segment, without normalizing it.
STRIPE_ID_LENGTH = 255
STRIPE_ID_PATTERN = rf"^[A-Za-z0-9_-]{{1,{STRIPE_ID_LENGTH}}}$"
_STRIPE_ID = re.compile(STRIPE_ID_PATTERN)


def valid_stripe_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _STRIPE_ID.fullmatch(value) is not None
