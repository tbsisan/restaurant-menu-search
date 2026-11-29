"""Source identity and capture scope for the observed FOX Ordering storefront."""
from dataclasses import dataclass
from datetime import datetime
import re
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

from menu_target_identity import normalized_address

PROVIDER = 'fromtherestaurant'
SOURCE_SCHEMA = 'fox-location-html-v1'
HOST = 'fromtherestaurant.com'
LOCATION_PATH = re.compile(r'/([a-z0-9-]+)/(menu|item)/([a-zA-Z0-9-]+)/?')


class FoxError(ValueError):
    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(f'{code}: {detail}' if detail else code)


@dataclass(frozen=True)
class FoxTarget:
    url: str
    name: str
    street: str
    city: str
    postal_code: str

    def __post_init__(self):
        route(self.url, kind='menu')
        if not all(isinstance(value, str) and value.strip() for value in (self.name, self.city, self.street)):
            raise FoxError('missing_location_identity')
        if not isinstance(self.postal_code, str) or not re.fullmatch(r'[0-9]{5}', self.postal_code):
            raise FoxError('missing_location_identity')

    @property
    def key(self):
        merchant, location, _ = route(self.url, kind='menu')
        return f'{merchant}/{location.casefold()}'


def iid(value):
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]*', value):
        raise FoxError('invalid_item_id')
    return value


def route(value, *, kind):
    try:
        parts = urlsplit(value)
        match = LOCATION_PATH.fullmatch(parts.path)
        if (parts.scheme != 'https' or parts.hostname != HOST or parts.username or parts.password
                or parts.port not in (None, 443) or parts.fragment or not match or match[2] != kind):
            raise FoxError('unsupported_storefront')
        query = parse_qs(parts.query, keep_blank_values=True)
    except (TypeError, AttributeError, ValueError) as exc:
        if isinstance(exc, FoxError):
            raise
        raise FoxError('unsupported_storefront') from exc
    if kind == 'menu':
        if query:
            raise FoxError('unsupported_storefront_context')
        return match[1], match[3], None
    values = query.get('iid', [])
    if set(query) != {'iid'} or len(values) != 1:
        raise FoxError('invalid_item_id')
    return match[1], match[3], iid(values[0])


def detail_url(menu_url, action, item_id, method):
    if method.casefold() != 'get':
        raise FoxError('unsupported_item_action')
    parts = urlsplit(urljoin(menu_url, action))
    if parts.query or parts.fragment:
        raise FoxError('unsupported_item_action')
    result = urlunsplit(parts._replace(query=urlencode({'iid': iid(item_id)})))
    expected = route(menu_url, kind='menu')[:2]
    if route(result, kind='item') != (*expected, item_id):
        raise FoxError('detail_location_mismatch')
    return result


def verify_identity(target, final_url, document_identity, *, item_id=None):
    expected = route(target.url, kind='menu')[:2]
    kind = 'item' if item_id is not None else 'menu'
    if route(final_url, kind=kind) != (*expected, item_id):
        raise FoxError('document_scope_mismatch')
    for key in ('name', 'street', 'city', 'postal_code'):
        got = document_identity.get(key, '')
        if not isinstance(got, str) or normalized_address(got) != normalized_address(getattr(target, key)):
            raise FoxError('restaurant_identity_mismatch', key)


def pickup_context(*, mode, timing, accepted_at=None, evidence, requested=None):
    if mode != 'pickup':
        raise FoxError('unsupported_fulfillment')
    if timing not in ('asap', 'scheduled') or not isinstance(evidence, str) or not evidence:
        raise FoxError('pickup_unverified')
    if timing == 'scheduled':
        try:
            accepted = datetime.fromisoformat(accepted_at)
            requested_time = datetime.fromisoformat(requested) if requested is not None else accepted
        except (TypeError, ValueError) as exc:
            raise FoxError('pickup_time_unverified') from exc
        if accepted.utcoffset() is None or requested_time.utcoffset() is None or accepted != requested_time:
            raise FoxError('pickup_time_unverified')
    elif accepted_at is not None:
        raise FoxError('pickup_time_unverified')
    elif requested not in (None, 'asap'):
        raise FoxError('pickup_time_unverified')
    return {'mode': mode, 'timing': timing, 'accepted_at': accepted_at, 'evidence': evidence}
