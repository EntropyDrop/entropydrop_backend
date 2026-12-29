"""Shipping address validation and Stripe shipping formatting.

No customer address is sent to an external validation service. Physical figure
fulfillment is scoped to countries listed in settings.SUPPORTED_SHIPPING_COUNTRIES
(United States DDP at launch).
"""
import json
import re
import unicodedata
from pathlib import Path

from config import settings

RULES = json.loads((Path(__file__).parent / 'data/shipping-address-rules.json').read_text())
ADDRESS_FIELDS = ('recipient_name', 'country', 'state', 'city', 'zip_code', 'detail_address', 'phone')


class ShippingAddressError(ValueError):
    def __init__(self, fields):
        self.fields = fields
        super().__init__('Please correct the shipping address: ' + ', '.join(fields))

    @property
    def detail(self):
        return {'code': 'invalid_shipping_address', 'fields': self.fields}


def supported_shipping_countries() -> set[str]:
    configured = {
        code.strip().upper()
        for code in (settings.SUPPORTED_SHIPPING_COUNTRIES or 'US').split(',')
        if code.strip()
    }
    return configured or {'US'}


def normalize_address(data):
    result = {key: str(data.get(key) or '').strip() for key in ADDRESS_FIELDS}
    country = result['country'].upper()
    result['country'] = {'C2': 'CN', 'UK': 'GB'}.get(country, country)
    result['zip_code'] = unicodedata.normalize('NFKC', result['zip_code']).upper()
    rule = RULES['countries'].get(result['country'], {})
    for code, name in rule.get('states', {}).items():
        if result['state'].casefold() in (code.casefold(), name.casefold()):
            result['state'] = code
            break
    return result


def street_lines(street):
    lines = [line.strip() for line in street.replace('\r\n', '\n').replace('\r', '\n').split('\n') if line.strip()]
    if not lines:
        return '', ''
    first, rest = lines[0], ' '.join(lines[1:])
    if len(first) > 300:
        split = first.rfind(' ', 0, 301)
        if split <= 0 or len(' '.join(filter(None, [first[split:].strip(), rest]))) > 300:
            split = 300
        first, rest = first[:split], ' '.join(filter(None, [first[split:].strip(), rest]))
    return first, rest


def validate_address(data):
    if not isinstance(data, dict):
        raise ShippingAddressError({'address': 'required'})
    invalid = {key: 'invalid' for key in ADDRESS_FIELDS
               if data.get(key) is not None and not isinstance(data[key], str)}
    if invalid:
        raise ShippingAddressError(invalid)
    result = normalize_address(data)
    errors = {}
    rule = RULES['countries'].get(result['country'])
    required_fields = ('recipient_name', 'country', 'detail_address', 'phone')
    for field in required_fields:
        if not result[field]:
            errors[field] = 'required'
    if result['country'] and not rule:
        errors['country'] = 'country_invalid'
    elif result['country'] and result['country'] not in supported_shipping_countries():
        errors['country'] = 'country_unsupported'
    for field, limit in RULES['limits'].items():
        if len(result[field]) > limit:
            errors[field] = 'too_long'
    if rule and errors.get('country') is None:
        for field, required in (('state', rule['state_required']), ('city', rule['city_required']), ('zip_code', rule['postal_required'])):
            if required and not result[field]:
                errors[field] = 'required'
        if result['state'] and rule.get('states') and result['state'] not in rule['states']:
            errors['state'] = 'state_invalid'
        postal = result['zip_code']
        if postal and not rule['postal_visible']:
            errors['zip_code'] = 'postal_unused'
        elif postal and rule['postal_pattern'] and not re.fullmatch(rule['postal_pattern'], postal, re.ASCII | re.IGNORECASE):
            errors['zip_code'] = 'postal_format'
    first, second = street_lines(result['detail_address'])
    if len(first) > 300 or len(second) > 300 or len(result['detail_address']) > 600:
        errors['detail_address'] = 'street_length'
    if errors:
        raise ShippingAddressError(errors)
    return result


def checkout_address(session):
    """Map verified Checkout shipping fields to an order. Never ship to a billing address."""
    collected = session.get('collected_information')
    if collected is not None and not isinstance(collected, dict):
        raise ShippingAddressError({'shipping_details': 'invalid'})
    # Stripe moved shipping_details under collected_information in 2025-03-31.basil.
    shipping = (collected or {}).get('shipping_details', session.get('shipping_details'))
    customer = session.get('customer_details')
    if not isinstance(shipping, dict) or not isinstance(customer, dict):
        raise ShippingAddressError({'shipping_details': 'required'})
    address = shipping.get('address')
    if not isinstance(address, dict):
        raise ShippingAddressError({'address': 'required'})
    line1, line2 = address.get('line1'), address.get('line2')
    if not isinstance(line1, str) or not line1.strip() or (line2 is not None and not isinstance(line2, str)):
        raise ShippingAddressError({'detail_address': 'invalid'})
    return validate_address({
        'recipient_name': shipping.get('name'),
        'country': address.get('country'),
        'state': address.get('state'),
        'city': address.get('city'),
        'zip_code': address.get('postal_code'),
        'detail_address': '\n'.join(line.strip() for line in (line1, line2) if line and line.strip()),
        'phone': customer.get('phone'),
    })


def stripe_shipping_address(snapshot):
    data = validate_address(snapshot or {})
    first, second = street_lines(data['detail_address'])
    address = {
        'country': data['country'],
        'line1': first,
    }
    if second:
        address['line2'] = second
    if data['city']:
        address['city'] = data['city']
    if data['state']:
        address['state'] = data['state']
    if data['zip_code']:
        address['postal_code'] = data['zip_code']
    shipping = {
        'name': data['recipient_name'],
        'address': address,
    }
    if data['phone']:
        shipping['phone'] = data['phone']
    return shipping
