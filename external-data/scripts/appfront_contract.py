"""Identity, scope and receipt guards for the observed AppFront Gatsby family."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import re
from urllib.parse import urlsplit, parse_qs
from zoneinfo import ZoneInfo

SCHEMA_VERSION = 1
SOURCE_SCHEMA = 'appfront-gatsby-order-v1'
SUPPORTED_MODES = ('pickup',)
SCOPES = ('explicit_items', 'ordinary_menu', 'ordinary_and_promotional')


class AppFrontError(ValueError):
    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(code + (': ' + detail if detail else ''))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def native_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise AppFrontError('invalid_native_id')
    return value


def instant(value):
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.utcoffset() is None:
            raise ValueError()
        return result
    except (AttributeError, TypeError, ValueError):
        raise AppFrontError('invalid_capture_window') from None


def require_supported(*, order_mode='pickup', source_schema=SOURCE_SCHEMA,
                      schema_version=SCHEMA_VERSION, scope='explicit_items'):
    if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
        raise AppFrontError('unsupported_capture_schema')
    if source_schema != SOURCE_SCHEMA:
        raise AppFrontError('unsupported_source_schema')
    if order_mode not in SUPPORTED_MODES:
        raise AppFrontError('unsupported_order_mode')
    if scope not in SCOPES:
        raise AppFrontError('unsupported_scope')


def origin(url):
    try:
        p = urlsplit(url)
        if p.scheme != 'https' or not p.hostname or p.username or p.password or p.port not in (None, 443):
            raise ValueError()
        return 'https://' + p.hostname
    except (TypeError, ValueError):
        raise AppFrontError('invalid_storefront_url') from None


def validate_context(context):
    require_supported(order_mode=context.get('order_mode'), source_schema=context.get('source_schema'),
                      scope=context.get('scope'))
    for key in ('business_id', 'branch_id', 'pos_inner_menu_id', 'serving_option_id'):
        native_id(context.get(key))
    if context.get('source_origin') != origin(context.get('source_origin')):
        raise AppFrontError('invalid_storefront_url')
    try:
        ZoneInfo(context['timezone'])
    except (KeyError, TypeError, ValueError):
        raise AppFrontError('invalid_timezone') from None
    schedule = context.get('schedule')
    if not isinstance(schedule, dict) or schedule.get('kind') not in ('preview', 'asap', 'scheduled'):
        raise AppFrontError('unsupported_schedule')
    if schedule['kind'] == 'scheduled':
        instant(schedule.get('requested_for'))
    return context


def context_key(context):
    return digest(validate_context(context))


def detail_task(item_id, context):
    value = {'kind': 'item_configuration', 'item_id': native_id(item_id), 'context_key': context_key(context),
             'business_id': context['business_id'], 'branch_id': context['branch_id'],
             'pos_inner_menu_id': context['pos_inner_menu_id'], 'serving_option_id': context['serving_option_id']}
    return {**value, 'key': digest(value)}


def validate_request(url, context, item_id=None):
    validate_context(context)
    p = urlsplit(url)
    expected = '/page-data/order/' + (f'items/{native_id(item_id)}/' if item_id else '') + 'page-data.json'
    q = parse_qs(p.query)
    if (origin(url) != context['source_origin'] or p.path != expected
            or q.get('branchId') != [context['branch_id']] or q.get('servingOptionType') != ['pickup']):
        raise AppFrontError('request_context_mismatch')


def verify_fulfillment(context, before, after, *, started_at, finished_at):
    """Native accepted mode/time must bracket acquisition; Gatsby query is no proof."""
    validate_context(context)
    if context['schedule']['kind'] == 'preview':
        raise AppFrontError('preview_context')
    for state in (before, after):
        if (state.get('branch_id') != context['branch_id'] or state.get('selected_mode') != 'pickup'
                or state.get('accepted') is not True or state.get('schedule_kind') != context['schedule']['kind']
                or not state.get('accepted_time') or 'Please Select' in state['accepted_time']):
            raise AppFrontError('unverified_fulfillment')
        if context['schedule']['kind'] == 'scheduled' and state.get('accepted_for') != context['schedule']['requested_for']:
            raise AppFrontError('requested_time_mismatch')
    if before['accepted_time'] != after['accepted_time']:
        raise AppFrontError('fulfillment_changed')
    if not instant(before['observed_at']) <= instant(started_at) <= instant(finished_at) <= instant(after['observed_at']):
        raise AppFrontError('invalid_capture_window')
    return True


def completion(*, ordinary_ids, promotional_ids, selected_ids, successful_ids,
               discovery_complete=False, promotional_inventory_complete=False,
               context_verified=False, latest_attempt_valid=False):
    selected, success = set(selected_ids), set(successful_ids)
    gate = discovery_complete and context_verified and latest_attempt_valid
    ordinary = gate and set(ordinary_ids) <= success
    promotional = gate and promotional_inventory_complete and set(promotional_ids) <= success
    return {'batch_complete': bool(selected) and selected <= success and context_verified and latest_attempt_valid,
            'ordinary_menu_complete': bool(ordinary_ids) and ordinary,
            'promotional_complete': promotional, 'restaurant_complete': False,
            'complete': bool(ordinary_ids) and ordinary, 'successful_items': len(success),
            'selected_items': len(selected), 'discovery_complete': bool(discovery_complete),
            'context_verified': bool(context_verified), 'latest_attempt_valid': bool(latest_attempt_valid)}
