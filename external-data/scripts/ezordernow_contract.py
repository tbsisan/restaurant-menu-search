"""Identity, acquisition and fulfillment contracts for EzOrderNow bulk graphs."""
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
import hashlib
import json
import math
import re

SCHEMA = 'ezordernow_restaurant_ajax_v1'
PARSER = 'ezordernow_bulk_v1'


class EzOrderNowError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        allow_nan=False, separators=(',', ':')).encode()).hexdigest()


def identifier(value):
    if isinstance(value, bool) or not re.fullmatch(r'[1-9][0-9]*', str(value)):
        raise EzOrderNowError('unsupported_identifier')
    return str(value)


def canonical_url(value):
    try:
        p = urlsplit(value)
        if p.scheme != 'https' or p.hostname not in ('www.ezordernow.com', 'ezordernow.com') or p.port or p.username or p.password:
            raise ValueError()
        if not re.fullmatch(r'/[a-z0-9][a-z0-9-]*[a-z0-9]/?', p.path):
            raise ValueError()
    except (TypeError, ValueError):
        raise EzOrderNowError('unsupported_restaurant_url') from None
    return 'https://www.ezordernow.com' + p.path.rstrip('/')


def instant(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.utcoffset() is None:
            raise ValueError()
        return stamp
    except (TypeError, ValueError):
        raise EzOrderNowError('invalid_timestamp') from None


def fresh(stamp, hours=24, clock=None):
    if type(hours) not in (int, float) or not math.isfinite(hours) or hours <= 0:
        raise EzOrderNowError('invalid_freshness_policy')
    return timedelta(0) <= (clock or datetime.now(timezone.utc)) - instant(stamp) <= timedelta(hours=hours)


def require_supported(mode='pickup', schema=SCHEMA, pickup_at=None):
    if mode != 'pickup':
        raise EzOrderNowError('unsupported_order_mode')
    if schema != SCHEMA:
        raise EzOrderNowError('unsupported_source_schema')
    if pickup_at not in (None, 'asap'):
        raise EzOrderNowError('unsupported_scheduled_pickup')


def validate_context(context):
    if not isinstance(context, dict):
        raise EzOrderNowError('invalid_context')
    require_supported(context.get('order_mode'), context.get('source_schema'), context.get('pickup_at'))
    if context.get('source_url') != canonical_url(context.get('source_url')) or context.get('currency') != 'USD' or context.get('schedule') != {'kind': 'asap'}:
        raise EzOrderNowError('invalid_context')
    identifier(context.get('restaurant_id'))
    identifier(context.get('merchant_id'))
    try:
        ZoneInfo(context['timezone'])
    except (KeyError, TypeError, ValueError):
        raise EzOrderNowError('unsupported_timezone') from None
    return context


def strict_json(text):
    def pairs(values):
        out = {}
        for key, value in values:
            if key in out:
                raise ValueError()
            out[key] = value
        return out
    try:
        return json.loads(text, object_pairs_hook=pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (TypeError, ValueError):
        raise EzOrderNowError('malformed_source_json') from None


def response_json(packet, restaurant_id):
    endpoint = 'https://www.ezordernow.com/restaurants/' + identifier(restaurant_id) + '/'
    try:
        requested = urlsplit(packet['requested_url'])
        resolved = urlsplit(packet['url'])
    except (KeyError, TypeError, ValueError):
        raise EzOrderNowError('response_destination_mismatch') from None
    if requested._replace(query='', fragment='').geturl() != endpoint or resolved != requested:
        raise EzOrderNowError('response_destination_mismatch')
    if packet.get('status') != 200:
        e = EzOrderNowError('source_http_error')
        e.http_status = packet.get('status')
        raise e
    if str(packet.get('content_type') or '').split(';')[0].lower() != 'application/json':
        raise EzOrderNowError('source_content_type')
    if instant(packet['finished_at']) < instant(packet['started_at']):
        raise EzOrderNowError('invalid_acquisition_window')
    value = strict_json(packet['body'])
    if not isinstance(value, dict) or value.get('errors') or str(value.get('id')) != str(restaurant_id):
        raise EzOrderNowError('source_application_or_identity_error')
    return value


def native_accepted(native, context):
    """Only the observed pickup-only, current-time storefront is supported."""
    if not isinstance(native, dict):
        return False
    r = native.get('restaurant') or {}
    try:
        return (canonical_url(native['url']) == context['source_url']
            and str(native['dataset']['restaurant_id']) == context['restaurant_id']
            and native['dataset']['url_name'] == context['source_url'].rsplit('/', 1)[1]
            and str(r.get('id')) == context['restaurant_id']
            and str(r.get('merchant_id')) == context['merchant_id']
            and r.get('timezone') == context['timezone']
            and native.get('runtime_verified') is True
            and type(r.get('type_of_service')) is int and r.get('type_of_service') == 1
            and r.get('is_open') == 1 and r.get('is_break') == 0
            and r.get('is_view_only') == 0 and r.get('enable_preorder') == 0
            and native.get('open_label') == 'Open'
            and native.get('cart_empty') is True
            and native.get('cart_when_for') in (None, 0)
            and native.get('dialogs') == []
            and native.get('recipe_ready') is True)
    except (KeyError, TypeError, ValueError):
        return False


def verify_fulfillment(context, before, after, *, started_at, finished_at):
    validate_context(context)
    if instant(before['observed_at']) > instant(started_at) or instant(after['observed_at']) < instant(finished_at):
        raise EzOrderNowError('unbracketed_fulfillment')
    for value in (before, after):
        native = value.get('native')
        if (value.get('context') != context or value.get('accepted') is not True
                or not native_accepted(native, context)
                or native.get('observed_at') != value['observed_at']):
            raise EzOrderNowError('fulfillment_native_proof_unverified')
    return True
