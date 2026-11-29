"""Identity, fulfillment and receipt boundary for one served Owner.com menu."""
from __future__ import annotations

from datetime import datetime
import re
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from menu_target_identity import normalized_address

SCHEMA_VERSION = 1
SOURCE_SCHEMA = 'owner-astro-menu-island-v1'


class OwnerError(ValueError):
    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(f'{code}: {detail}' if detail else code)


def required_text(value, code='unsupported_source_schema'):
    if not isinstance(value, str) or not value.strip():
        raise OwnerError(code)
    return value


def native_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise OwnerError('unsupported_source_schema', 'invalid source ID')
    return value


def storefront_url(value):
    """Normalize public HTTPS transport and strip transient query/fragment data."""
    try:
        url = urlsplit(required_text(value, 'invalid_storefront'))
        host = url.hostname or ''
        valid = (
            url.scheme == 'https' and not url.username and not url.password
            and url.port in (None, 443) and not re.search(r'\s', value)
            and re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*', host)
            and not host.endswith(('.localhost', '.local')) and host not in ('owner.com', 'www.owner.com')
        )
    except ValueError:
        valid = False
    if not valid:
        raise OwnerError('invalid_storefront')
    return urlunsplit(('https', host, url.path or '/', '', ''))


def host_key(value):
    return urlsplit(storefront_url(value)).hostname.removeprefix('www.')


def instant(value, code='unverified_pickup'):
    try:
        parsed = datetime.fromisoformat(required_text(value, code))
        if parsed.utcoffset() is not None:
            return parsed
    except ValueError:
        pass
    raise OwnerError(code, 'expected an offset-aware timestamp')


def verify_fulfillment(observed, identity, requested_at=None):
    mode = observed.get('mode')
    if mode != 'pickup':
        raise OwnerError('unsupported_order_mode' if mode else 'unverified_pickup')
    address = required_text(observed.get('street_address'), 'unverified_pickup')
    if normalized_address(address) != normalized_address(identity['street_address']):
        raise OwnerError('identity_mismatch', 'pickup address')
    if observed.get('location_id') != identity['location_id']:
        raise OwnerError('identity_mismatch', 'pickup location')
    kind, accepted_at = observed.get('kind'), observed.get('accepted_at')
    if kind == 'scheduled':
        accepted = instant(accepted_at)
        try:
            local = accepted.astimezone(ZoneInfo(identity['timezone']))
        except (KeyError, ZoneInfoNotFoundError):
            raise OwnerError('unsupported_source_schema', 'unknown source timezone') from None
        if local.utcoffset() != accepted.utcoffset():
            raise OwnerError('unverified_pickup', 'scheduled offset differs from the source timezone')
        if requested_at is not None and instant(requested_at) != accepted:
            raise OwnerError('pickup_time_mismatch')
        accepted_at = local.isoformat()
    elif kind == 'asap' and observed.get('currently_available') is True and accepted_at is None:
        if requested_at is not None:
            raise OwnerError('pickup_time_mismatch')
    else:
        raise OwnerError('unverified_pickup', 'pickup time was not accepted')
    return {
        'mode': 'pickup', 'kind': kind, 'accepted_at': accepted_at,
        'currently_available': True if kind == 'asap' else None,
        'location_id': identity['location_id'], 'street_address': identity['street_address'],
        'catalog_time_binding': 'location_document_with_verified_native_context',
        'time_specific_inventory_verified': False,
    }


def bulk_receipt(*, identity, fulfillment, source, acquired_at):
    instant(acquired_at, 'invalid_receipt')
    artifact_path, digest = source.get('path'), source.get('sha256')
    if not isinstance(artifact_path, str) or not artifact_path or not re.fullmatch(r'[a-f0-9]{64}', str(digest)):
        raise OwnerError('invalid_receipt')
    fields = ('storefront', 'merchant_id', 'location_id', 'menu_id', 'timezone', 'currency')
    return {
        'schema_version': SCHEMA_VERSION, 'source_schema': SOURCE_SCHEMA, 'kind': 'location_document',
        'identity': {key: identity[key] for key in fields}, 'fulfillment': fulfillment,
        'source': {'path': artifact_path, 'sha256': digest}, 'acquired_at': acquired_at,
    }
