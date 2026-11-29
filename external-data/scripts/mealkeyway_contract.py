"""Identity, fulfillment and bulk source receipts for MealKeyway."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from menu_target_identity import normalized_address

PROVIDER = 'mealkeyway'
SOURCE_SCHEMA = 'mealkeyway-web-bulk-v1'
SCHEMA_VERSION = 1
HOST = 'order.mealkeyway.com'
STOREFRONT_PATH = '/customer/release/index'


class MealKeywayError(ValueError):
    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(f'{code}: {detail}' if detail else code)


def storefront(value):
    try:
        url = urlsplit(value)
        if (url.scheme != 'https' or url.netloc.lower() not in (HOST, HOST + ':443')
                or url.path.rstrip('/') != STOREFRONT_PATH):
            raise ValueError
        params = parse_qs(url.query, keep_blank_values=True)
        mid, = params.get('mid', [])
        integration, = params.get('integrate_type', ['formal'])
        if integration != 'formal' or not re.fullmatch(r'[0-9a-f]{48}', mid):
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise MealKeywayError('unsupported_storefront') from None
    query = urlencode({'mid': mid, 'integrate_type': integration})
    return {'merchant_id': mid, 'url': f'https://{HOST}{STOREFRONT_PATH}?{query}'}


def bind_location(scope, *, address, city, timezone, native_address):
    street = normalized_address(address)
    municipality = normalized_address(city)
    observed = normalized_address(native_address)
    if (not street or not municipality
            or not re.search(r'\b' + re.escape(street + ' ' + municipality) + r'\b', observed)):
        raise MealKeywayError('identity_mismatch')
    ZoneInfo(timezone)
    return {**scope, 'address': address, 'city': city, 'timezone': timezone}


def source_url(scope, resource='menu'):
    if resource not in ('menu', 'popularItem'):
        raise MealKeywayError('unsupported_source_route')
    return (f"https://{HOST}/merchant/{scope['merchant_id']}/{resource}"
            '?productLine=ONLINE_ORDER&posPlatform=POS')


def aware(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError
    except (TypeError, ValueError):
        raise MealKeywayError('invalid_capture_time') from None
    return parsed


def pickup_context(mode, requested, accepted, *, kind, verified):
    if mode != 'pickup':
        raise MealKeywayError('unsupported_fulfillment', mode)
    if not verified or kind not in ('asap', 'scheduled'):
        raise MealKeywayError('unverified_pickup')
    if kind == 'scheduled' and accepted is None:
        raise MealKeywayError('unverified_pickup')
    if accepted is not None:
        aware(accepted)
    if requested is not None and (kind != 'scheduled' or aware(requested) != aware(accepted)):
        raise MealKeywayError('requested_pickup_time_mismatch')
    return {'mode': mode, 'kind': kind, 'requested_at': requested, 'accepted_at': accepted,
            'verified': True}


def json_hash(body):
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def capture_receipt(identity, context, body, *, actual_url, status, acquired_at):
    if actual_url != source_url(identity):
        raise MealKeywayError('source_identity_mismatch')
    if status != 200:
        raise MealKeywayError('menu_http_error', str(status))
    aware(acquired_at)
    if context is not None:
        pickup_context(context['mode'], context['requested_at'], context['accepted_at'],
                       kind=context['kind'], verified=context['verified'])
    return {'provider': PROVIDER, 'schema_version': SCHEMA_VERSION, 'source_schema': SOURCE_SCHEMA,
            'identity': identity, 'context': context, 'acquired_at': acquired_at,
            'source_url': actual_url, 'source_sha256': json_hash(body),
            'scope': 'pickup_catalog' if context else 'browse_preview'}
