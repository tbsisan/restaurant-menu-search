"""Capture identity and verified-context rules for the observed ChowNow API."""
from __future__ import annotations

from datetime import datetime
import re
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from menu_target_identity import normalized_address

PROVIDER = 'chownow'
SCHEMA_VERSION = 1
SOURCE_SCHEMA = 'chownow-web-bulk-v3'
ACCEPT = 'application/json version=3.0;'
API = 'https://api.chownow.com'
HOSTS = {'chownow.com', 'www.chownow.com', 'direct.chownow.com', 'order.chownow.com'}
APP = re.compile(r'(Marketplace-Web|Direct-Web)/\d+(?:\.\d+)+')


class ChowNowError(ValueError):
    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(f'{code}: {detail}' if detail else code)


def storefront(value):
    try:
        url = urlsplit(value)
        match = re.fullmatch(r'/order/(\d+)/locations/(\d+)/?', url.path)
        valid = (url.scheme == 'https' and url.hostname in HOSTS and not url.username
                 and not url.password and url.port in (None, 443) and match)
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ChowNowError('unsupported_storefront')
    query = parse_qs(url.query, keep_blank_values=True)
    if 'cn_platform' in query:
        raise ChowNowError('unsupported_channel', 'unverified explicit platform override')
    channel, *extra = query.get('cn_channel', [''])
    if extra or (channel and channel != 'google_cn_marketplace'):
        raise ChowNowError('unsupported_channel')
    company, location = match.groups()
    suffix = '?' + urlencode({'cn_channel': channel}) if channel else ''
    return {'company_id': company, 'location_id': location, 'channel': channel,
            'url': f'https://{url.hostname}/order/{company}/locations/{location}{suffix}'}


def app_name(scope):
    # The public frontend selects the Marketplace app identity from the host,
    # independently of the channel query parameter.
    return 'Marketplace-Web' if urlsplit(scope['url']).hostname == 'www.chownow.com' else 'Direct-Web'


def target_key(scope):
    route = scope['channel'] or app_name(scope).split('-')[0].lower()
    return '/'.join((scope['company_id'], scope['location_id'], route))


def api_url(scope, *, menu=False, token=None):
    base = f"{API}/api/restaurant/{scope['location_id']}"
    if menu:
        base += '/menu'
    if token is not None:
        if not menu or not re.fullmatch(r'\d{12}', token):
            raise ChowNowError('pickup_time_mismatch')
        base += '/' + token
    channel = scope['channel']
    return base + ('?' + urlencode({'cn_channel': channel}) if channel else '')


def verify_restaurant(scope, source, *, street, city, timezone):
    try:
        address = source['address']
        if (str(source['id']) != scope['location_id'] or str(source['company_id']) != scope['company_id']
                or normalized_address(address['street_address1']) != normalized_address(street)
                or normalized_address(address['city']) != normalized_address(city)):
            raise ChowNowError('identity_mismatch')
        ZoneInfo(timezone)
        pickup = source['fulfillment']['pickup']
    except (KeyError, TypeError, AttributeError, ZoneInfoNotFoundError) as exc:
        raise ChowNowError('unsupported_restaurant_schema') from exc
    if not isinstance(pickup, dict):
        raise ChowNowError('pickup_unavailable')
    return {**scope, 'name': source['name'], 'street': address['street_address1'],
            'city': address['city'], 'state': address['state'], 'timezone': timezone}


def aware(value):
    try:
        result = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ChowNowError('pickup_time_mismatch') from None
    if result.utcoffset() is None:
        raise ChowNowError('pickup_time_mismatch')
    return result


def local_time(token, timezone):
    if not isinstance(token, str) or not re.fullmatch(r'\d{12}', token):
        raise ChowNowError('pickup_time_mismatch')
    try:
        plain = datetime.strptime(token, '%Y%m%d%H%M')
        zone = ZoneInfo(timezone)
    except (ValueError, ZoneInfoNotFoundError):
        raise ChowNowError('pickup_time_mismatch') from None
    result = plain.replace(tzinfo=zone)
    if result.utcoffset() != result.replace(fold=1).utcoffset():
        raise ChowNowError('ambiguous_pickup_time')
    return result


def validate_request(identity, request, token):
    headers = request.get('headers') or {}
    app = headers.get('X-CN-App-Info')
    expected_app = app_name(identity)
    if (headers.get('Accept') != ACCEPT or not isinstance(app, str)
            or not APP.fullmatch(app) or not app.startswith(expected_app + '/')):
        raise ChowNowError('wrong_api_version_or_channel')
    if request.get('url') != api_url(identity, menu=True, token=token):
        raise ChowNowError('request_context_mismatch')
