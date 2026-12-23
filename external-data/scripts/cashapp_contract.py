"""Cash App Local public graph contract; URL filters do not prove fulfillment."""
from __future__ import annotations
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit, parse_qs, urlencode
from zoneinfo import ZoneInfo
import hashlib
import json
import re

SOURCE_SCHEMA = 'cashapp-local-catalog-v1'
VERTICAL = 'LOCAL_ORDERING_VERTICAL_TYPE_FOOD_ORDERING'
PICKUP = 'LOCAL_FULFILLMENT_TYPE_PICKUP'


class CashAppError(ValueError):
    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(code + (': ' + detail if detail else ''))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def instant(value):
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.utcoffset() is None: raise ValueError()
        return result.astimezone(timezone.utc)
    except (AttributeError, TypeError, ValueError):
        raise CashAppError('invalid_timestamp') from None


def token(value, prefix):
    if not isinstance(value, str) or not re.fullmatch(prefix + r'[A-Za-z0-9_-]+', value):
        raise CashAppError('invalid_identity')
    return value


def canonical_url(value):
    try:
        p = urlsplit(value)
        if (p.scheme != 'https' or p.hostname != 'cash.app' or p.username or p.password
                or p.port not in (None, 443) or p.fragment): raise ValueError()
        match = re.fullmatch(r'/\$([A-Za-z0-9_]+)/?(?:l/(CALL_[A-Za-z0-9_-]+)/pickup/?)?', p.path)
        if not match: raise ValueError()
        if set(parse_qs(p.query, keep_blank_values=True)) - {'a'}: raise ValueError()
        return urlunsplit(('https', 'cash.app', '/$' + match[1].lower(), '', ''))
    except (AttributeError, TypeError, ValueError):
        raise CashAppError('unsupported_restaurant_url') from None


def require_supported(mode='pickup', requested_time=None, currency='USD'):
    if mode != 'pickup': raise CashAppError('unsupported_order_mode')
    if requested_time is not None: raise CashAppError('unsupported_schedule')
    if currency != 'USD': raise CashAppError('unsupported_currency')


def identity(source_url, brand_token, location, *, expected_location=None):
    source_url = canonical_url(source_url)
    token(brand_token, 'CALB_'); token(location.get('token'), 'CALL_')
    if expected_location and location['token'] != expected_location:
        raise CashAppError('identity_mismatch')
    try: ZoneInfo(location['time_zone'])
    except (KeyError, ValueError): raise CashAppError('invalid_timezone') from None
    if not location.get('name') or not location.get('address', {}).get('address_line_1'):
        raise CashAppError('invalid_identity')
    return {'source_url': source_url, 'cashtag': urlsplit(source_url).path[1:],
        'brand_token': brand_token, 'location_token': location['token'],
        'name': location['name'], 'address': location['address'],
        'timezone': location['time_zone'], 'currency': 'USD', 'source_schema': SOURCE_SCHEMA}


def context(identity, mode='pickup', requested_time=None):
    require_supported(mode, requested_time, identity['currency'])
    return {'source_schema': SOURCE_SCHEMA, 'source_url': identity['source_url'],
        'brand_token': identity['brand_token'], 'location_token': identity['location_token'],
        'timezone': identity['timezone'], 'currency': identity['currency'],
        'order_mode': mode, 'requested_time': requested_time, 'filters': {
            'vertical': VERTICAL, 'fulfillment_types': PICKUP,
            'location_token': identity['location_token']}}


def request_url(ctx, kind='catalog', page_size=100):
    require_supported(ctx['order_mode'], ctx['requested_time'], ctx['currency'])
    if type(page_size) is not int or page_size < 1: raise CashAppError('invalid_page_size')
    if kind not in ('catalog', 'locations', 'catalog/filters'): raise CashAppError('unsupported_bulk_kind')
    params = {'vertical': VERTICAL, 'fulfillment_types': PICKUP}
    if kind != 'locations': params['location_token'] = ctx['location_token']
    if kind in ('catalog', 'locations'): params['page_size'] = page_size
    return 'https://cash.app/cash-app/local/profiles/' + ctx['brand_token'] + '/' + kind + '?' + urlencode(params)


def validate_request(url, ctx, kind='catalog', page_size=100):
    expected = urlsplit(request_url(ctx, kind, page_size)); actual = urlsplit(url)
    if (actual.scheme, actual.netloc, actual.path, actual.fragment) != (expected.scheme, expected.netloc, expected.path, '') or parse_qs(actual.query) != parse_qs(expected.query):
        raise CashAppError('request_context_mismatch')


def fulfillment(location, native, *, observed_at):
    """Verified ASAP needs an actual selected pickup control and open hours.

    Closed friendly estimates and pickup in URL remain preview. Native evidence
    is produced by provider browser selectors, never inferred from generic text.
    """
    now_ms = instant(observed_at).timestamp() * 1000
    hours = next((x['hours_and_status'] for x in location.get('fulfillment_hours', [])
        if x.get('fulfillment_type') == PICKUP), {})
    ranges = [r for day in hours.get('open_hours', {}).get('hours_for_days', []) for r in day.get('ranges', [])]
    open_now = any(r.get('opening_time', float('inf')) <= now_ms < r.get('closing_time', 0) for r in ranges)
    wait=location.get('estimated_pickup_wait_time') or {}
    current_asap=(native.get('asap_basis') in ('explicit_asap_control','confirmed_native_prepared_now') or
        native.get('asap_basis')=='confirmed_native_relative_eta'
        and location.get('pickup_fulfillment_scheduling_enabled') is False
        and type(wait.get('earliest')) is int and wait['earliest']>0
        and wait.get('earliest_within_hours')==wait['earliest'])
    pickup_confirmed=(native.get('pickup_basis')=='native_pressed_control' or
        native.get('pickup_basis')=='confirmed_native_single_mode' and location.get('available_fulfillment_types')==[PICKUP])
    native_language=native.get('after',{}).get('language')
    native_language_supported=not native_language or native_language.lower().startswith('en')
    accepted = bool(open_now and location.get('ordering_mode') == 'ORDERING_MODE_AVAILABLE'
        and PICKUP in location.get('available_fulfillment_types', [])
        and native.get('pickup_selected') is True and native.get('asap_selected') is True
        and native.get('location_token') == location['token']
        and pickup_confirmed
        and native_language_supported
        and current_asap
        and native.get('settings_open') is False and native.get('closed') is False)
    return {'status': 'verified_pickup' if accepted else 'preview', 'accepted': accepted,
        'location_token': location['token'], 'order_mode': 'pickup', 'time_kind': 'asap',
        'requested_time': None, 'accepted_time': 'asap' if accepted else None,
        'observed_at': observed_at, 'native': native, 'open_at_observation': open_now,
        'native_language':native_language,'native_language_supported':native_language_supported,
        'location_hours': location.get('open_hours'), 'fulfillment_hours': location.get('fulfillment_hours'),
        'scheduling_enabled': location.get('pickup_fulfillment_scheduling_enabled'),
        'estimated_pickup_wait_time': location.get('estimated_pickup_wait_time')}


def completion(*, terminal, graph_valid, nonempty, fulfillment_verified, latest_attempt_valid, warnings=()):
    complete = bool(terminal and graph_valid and nonempty and fulfillment_verified and latest_attempt_valid and not warnings)
    return {'complete': complete, 'scope': 'served_pickup_asap_catalog',
        'restaurant_complete': False, 'absence_supported': complete,
        'terminal_page': terminal, 'graph_valid': graph_valid,
        'fulfillment_verified': fulfillment_verified, 'latest_attempt_valid': latest_attempt_valid,
        'warnings': list(warnings)}
