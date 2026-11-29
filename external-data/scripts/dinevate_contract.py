"""Identity, fulfillment and bulk-work contract for observed Dinevate menus."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import hashlib
import json
import math
import re

SCHEMA = 'dinevate_flight_ordering_v1'
PRICE_BASIS = 'ordering_adjusted'


class DinevateError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    allow_nan=False, separators=(',', ':')).encode()).hexdigest()


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise DinevateError('unsupported_identifier')
    return value


def canonical_url(value):
    try:
        p = urlsplit(value)
        m = re.fullmatch(r'/restaurants/([A-Za-z0-9_-]+)/online-order(?:/.*)?', p.path)
        if (p.scheme != 'https' or not p.hostname or p.username or p.password
                or p.port or not m or not re.fullmatch(r'[a-z0-9.-]+', p.hostname)):
            raise ValueError()
    except (TypeError, ValueError):
        raise DinevateError('unsupported_ordering_url') from None
    return 'https://' + p.hostname + '/restaurants/' + m[1] + '/online-order/'


def restaurant_id(url):
    return canonical_url(url).split('/restaurants/', 1)[1].split('/')[0]


def instant(value):
    try:
        result = datetime.fromisoformat(value)
        if result.utcoffset() is None:
            raise ValueError()
        return result
    except (TypeError, ValueError):
        raise DinevateError('invalid_timestamp') from None


def fresh(stamp, hours=24, clock=None):
    if type(hours) not in (int, float) or not math.isfinite(hours) or hours <= 0:
        raise DinevateError('invalid_freshness_policy')
    return timedelta(0) <= (clock or datetime.now(timezone.utc)) - instant(stamp) <= timedelta(hours=hours)


def cents(value):
    if isinstance(value, bool):
        raise DinevateError('unsupported_price')
    try:
        number = Decimal(str(value)) * 100
    except (ValueError, InvalidOperation):
        raise DinevateError('unsupported_price') from None
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        raise DinevateError('unsupported_price')
    return int(number)


def require_supported(mode='pickup', schema=SCHEMA, pickup_at=None):
    if mode != 'pickup':
        raise DinevateError('unsupported_order_mode')
    if schema != SCHEMA:
        raise DinevateError('unsupported_source_schema')
    if pickup_at not in (None, 'asap'):
        raise DinevateError('unsupported_scheduled_pickup')


def validate_context(c):
    if not isinstance(c, dict):
        raise DinevateError('invalid_context')
    require_supported(c.get('order_mode'), c.get('source_schema'), c.get('pickup_at'))
    if (c.get('source_url') != canonical_url(c.get('source_url'))
            or c.get('restaurant_id') != restaurant_id(c['source_url'])
            or c.get('currency') != 'USD' or c.get('price_basis') != PRICE_BASIS
            or c.get('schedule') != {'kind': 'asap'}):
        raise DinevateError('invalid_context')
    mids = c.get('menu_ids')
    if not isinstance(mids, list) or not mids or len(mids) != len(set(mids)):
        raise DinevateError('invalid_menu_scope')
    for mid in mids:
        identifier(mid)
    try:
        ZoneInfo(c['timezone'])
    except (KeyError, ValueError, ZoneInfoNotFoundError):
        raise DinevateError('unsupported_timezone') from None
    return c


def verify_fulfillment(context, before, after, *, started_at, finished_at):
    validate_context(context)
    if (instant(before['observed_at']) > instant(started_at)
            or instant(after['observed_at']) < instant(finished_at)):
        raise DinevateError('unbracketed_fulfillment')
    for proof in (before, after):
        if proof.get('context') != context or proof.get('accepted') is not True:
            raise DinevateError('fulfillment_unverified')
        native = proof.get('native')
        if not native_accepted(native, context) or native.get('observed_at') != proof['observed_at']:
            raise DinevateError('fulfillment_native_proof_unverified')
    return True


def hours_open(hours, stamp, zone):
    """Conservative current-time proof for the observed simple weekly hours."""
    if not isinstance(hours, dict) or hours.get('specialHours') not in (None, []):
        return False
    local = instant(stamp).astimezone(ZoneInfo(zone))
    day = hours.get(local.strftime('%A').lower())
    if not isinstance(day, dict) or day.get('isClosed') is not False:
        return False
    if day.get('is24Hours') is True:
        return True
    if day.get('is24Hours') is not False:
        return False
    opening, closing = day.get('open'), day.get('close')
    if any(not isinstance(v, str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', v) for v in (opening, closing)):
        return False
    # Overnight/date-special cases remain unsupported until observed.
    return opening <= local.strftime('%H:%M') < closing


def native_accepted(native, context):
    if not isinstance(native, dict):
        return False
    try:
        r = native['restaurant']
        pickup = r['ordering']['pickup']
        pickup_hours = pickup.get('availableHours')
        open_now = hours_open(r['hours'], native['observed_at'], context['timezone'])
        if pickup_hours is not None:
            open_now = open_now and hours_open(pickup_hours, native['observed_at'], context['timezone'])
        return bool(native['runtime_verified'] is True
                    and canonical_url(native['url']) == context['source_url']
                    and native['restaurant_id'] == native['prop_restaurant_id'] == context['restaurant_id']
                    and r['id'] == context['restaurant_id']
                    and r['timezone'] == context['timezone']
                    and native['fulfillment'] == {'type': 'PICKUP', 'timeType': 'ASAP', 'day': None, 'hour': None}
                    and native['mode_label'] == 'Pickup'
                    and r['ordering']['status']['enabled'] is True
                    and pickup['enabled'] is True and open_now
                    and native['dialogs'] == [] and native['cookie'] is False
                    and native['closed'] is False)
    except (ValueError, KeyError, TypeError):
        return False
