"""EatStreet v2 capture boundary. Descriptors alone never prove fulfillment."""
from __future__ import annotations
from datetime import datetime,date
import hashlib
import json
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

SOURCE_SCHEMA = 'eatstreet-api-v2-marketplace'
SCHEMA_VERSION = 1
API_FAMILY = 'https://eatstreet.com/api/v2'


class EatStreetError(ValueError):
    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(code + (': ' + detail if detail else ''))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def native_id(value, *, negative=False):
    value = str(value) if type(value) is int else value
    if not isinstance(value, str) or not re.fullmatch(r'-?[1-9][0-9]*' if negative else r'[1-9][0-9]*', value):
        raise EatStreetError('invalid_id')
    return value


def canonical_url(value):
    try:
        if not isinstance(value,str) or value!=value.strip() or any(c.isspace() for c in value):raise ValueError()
        p = urlsplit(value)
        match = re.fullmatch(r'/([a-z0-9]+(?:-[a-z0-9]+)*)/restaurants/([a-z0-9]+(?:-[a-z0-9]+)*)(?:/)?', p.path)
        if p.scheme != 'https' or p.hostname != 'eatstreet.com' or p.port not in (None, 443) or p.username or p.password or not match:
            raise ValueError()
        return 'https://eatstreet.com' + p.path.rstrip('/')
    except (TypeError, ValueError):
        raise EatStreetError('unsupported_restaurant_url') from None


def require_supported(mode='pickup', schema=SOURCE_SCHEMA):
    if mode != 'pickup': raise EatStreetError('unsupported_order_mode')
    if schema != SOURCE_SCHEMA: raise EatStreetError('unsupported_source_schema')


def instant(value):
    try:
        x = datetime.fromisoformat(value)
        if x.utcoffset() is None: raise ValueError()
        return x
    except (ValueError, TypeError): raise EatStreetError('invalid_timestamp') from None


def requested_schedule(pickup_at=None):
    if pickup_at in (None,'asap'):return {'kind':'asap'}
    instant(pickup_at) # Offset-aware input only; preserve exact requested context.
    return {'kind':'scheduled','requested_for':pickup_at}


def validate_context(value):
    if not isinstance(value, dict): raise EatStreetError('invalid_context')
    require_supported(value.get('order_mode'), value.get('source_schema'))
    native_id(value.get('restaurant_id'))
    if canonical_url(value.get('source_url')) != value.get('source_url'): raise EatStreetError('invalid_context')
    if value.get('slug') != value['source_url'].rsplit('/', 1)[1] or value.get('query') != {'isWhiteLabelContext': False}:
        raise EatStreetError('invalid_query_context')
    if value.get('inventory_scope') != 'served_bulk_catalog': raise EatStreetError('unsupported_inventory_scope')
    try: zone = ZoneInfo(value['timezone'])
    except (KeyError, ValueError): raise EatStreetError('invalid_timezone') from None
    if 'capture_date' in value:
        try:
            if date.fromisoformat(value['capture_date']).isoformat()!=value['capture_date']:raise ValueError()
        except (TypeError,ValueError):raise EatStreetError('invalid_capture_date') from None
    schedule = value.get('schedule')
    if schedule != {'kind': 'asap'}:
        if not isinstance(schedule, dict) or set(schedule) != {'kind', 'requested_for'} or schedule['kind'] != 'scheduled':
            raise EatStreetError('unsupported_schedule')
        if instant(schedule['requested_for']).astimezone(zone).isoformat() != schedule['requested_for']:
            raise EatStreetError('invalid_schedule')
        if value.get('capture_date') and instant(schedule['requested_for']).astimezone(zone).date().isoformat()<value['capture_date']:
            raise EatStreetError('invalid_schedule')
    return value


def context_key(value): return digest(validate_context(value))


def endpoint(context, kind, product_id=None):
    validate_context(context)
    if kind == 'restaurant': return API_FAMILY + '/restaurants/' + context['slug'] + '?yelp_site='
    if kind == 'menu': return API_FAMILY + '/restaurants/' + context['slug'] + '/menu?isWhiteLabelContext=false'
    if kind == 'options': return API_FAMILY + '/products/' + native_id(product_id) + '/options'
    raise EatStreetError('unsupported_endpoint')


def response_body(wrapper, expected_url, kind):
    if not isinstance(wrapper, dict): raise EatStreetError('invalid_response')
    if wrapper.get('status') != 200: raise EatStreetError('source_http_error')
    if wrapper.get('url') != expected_url or wrapper.get('requested_url') != expected_url:
        raise EatStreetError('response_destination_mismatch')
    if str(wrapper.get('content_type', '')).split(';')[0].lower() != 'application/json': raise EatStreetError('source_content_type')
    instant(wrapper.get('started_at')); instant(wrapper.get('finished_at'))
    if instant(wrapper['finished_at']) < instant(wrapper['started_at']): raise EatStreetError('invalid_capture_window')
    try:
        def pairs(rows):
            out = {}
            for k, v in rows:
                if k in out: raise ValueError('duplicate key')
                out[k] = v
            return out
        body = json.loads(wrapper['body'], object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        json.dumps(body, allow_nan=False)
    except (KeyError, TypeError, ValueError): raise EatStreetError('malformed_source_json') from None
    if isinstance(body, dict) and any(k in body for k in ('error', 'errors', 'errorCode', 'exception')):
        raise EatStreetError('source_application_error')
    if kind == 'options': valid = isinstance(body, list)
    elif kind == 'menu': valid = isinstance(body, dict) and isinstance(body.get('products'), list) and isinstance(body.get('categories'), list)
    elif kind == 'restaurant': valid = isinstance(body, dict) and 'id' in body and 'vanityUrl' in body
    else: raise EatStreetError('unsupported_endpoint')
    if not valid: raise EatStreetError('unsupported_payload_shape')
    return body


def native_schedule(context,state):
    """Recognize observed guest checkout controls plus independent order state.

    Raw restaurant open/hour flags are retained as observations; they are not
    substitutes for the native fulfillment/time control's accepted value.
    """
    if not isinstance(state,dict) or state.get('url')!='https://eatstreet.com/checkout/order':return None
    order=state.get('order_state') or {}
    if str(order.get('restaurant_id'))!=context['restaurant_id'] or order.get('delivery_method')!='free':return None
    radios=[i for i in state.get('inputs',[]) if i.get('id')=='radio-pickup']
    if len(radios)!=1 or radios[0].get('checked') is not True:return None
    controls=[i for i in state.get('inputs',[]) if i.get('tag')=='SELECT' and 'timeSelection' in i.get('html','')]
    if len(controls)!=1 or controls[0].get('disabled'):return None
    selected=[o for o in controls[0].get('options',[]) if o.get('selected') and not o.get('disabled')]
    if len(selected)!=1 or not selected[0].get('value'):return None
    component=state.get('time_component')
    if not isinstance(component,dict) or component.get('time_valid') is not True:return None
    option=selected[0]
    if option['text']=='ASAP':
        # Observed setTimeCallback numeric branch sets Now/pickup minutes but
        # can retain inactive future fields after Future -> ASAP. Preserve them.
        if order.get('time_type')=='Now' and str(order.get('pickup_minutes'))==str(option['value']):return {'kind':'asap'}
        return None
    if (order.get('time_type')!='Future' or order.get('future_time')!=option['text'] or option['value']!=option['text']
            or order.get('pickup_minutes') is not None):return None
    try:
        local_date=datetime.strptime(order['future_date'],'%a %m/%d/%Y').date()
        if local_date.strftime('%a %m/%d/%Y')!=order['future_date']:return None
        local_time=datetime.strptime(order['future_time'],'%I:%M %p').time()
        zone=ZoneInfo(context['timezone']);when=datetime.combine(local_date,local_time,zone)
        if when.replace(fold=1).utcoffset()!=when.utcoffset():return None # Unverified DST ambiguity.
        return {'kind':'scheduled','requested_for':when.isoformat()}
    except (KeyError,TypeError,ValueError):return None


def verify_fulfillment(context, before, after, *, started_at, finished_at):
    validate_context(context)
    for o in (before, after):
        if (not isinstance(o, dict) or o.get('context') != context or o.get('accepted') is not True
                or o.get('selected_mode') != 'pickup' or o.get('blocked') is not False
                or o.get('basis') != 'native_accepted' or not o.get('evidence')
                or o.get('schedule') != context['schedule']):
            raise EatStreetError('unverified_fulfillment')
        if native_schedule(context,o.get('evidence',{}).get('native'))!=context['schedule']:
            raise EatStreetError('unverified_native_time_controls')
    if not instant(before['observed_at']) <= instant(started_at) <= instant(finished_at) <= instant(after['observed_at']):
        raise EatStreetError('context_not_bracketing_read')
    zone=ZoneInfo(context['timezone'])
    if (context.get('capture_date')!=instant(started_at).astimezone(zone).date().isoformat()
            or context.get('capture_date')!=instant(finished_at).astimezone(zone).date().isoformat()):
        raise EatStreetError('unverified_capture_date')
    return True
