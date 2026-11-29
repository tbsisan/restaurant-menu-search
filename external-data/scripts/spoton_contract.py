"""SpotOn's capture boundary; no browser I/O, source parsing or receipt replay.

These guards consume source-validated, normalized facts. Descriptors and success
flags cannot authenticate raw evidence, native fulfillment or freshness.
"""
from __future__ import annotations

from datetime import date, datetime
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from menu_detail_queue import capture_progress, resume_batch

CAPTURE_SCHEMA_VERSION = 1
SOURCE_SCHEMA = 'spoton-order-menu-groups-items-v1'
SUPPORTED_MODES = ('pickup',)
IDENTITY_KEYS = ('source_url', 'merchant_id', 'location_id')
CONTEXT_FIELDS = set(IDENTITY_KEYS) | {
    'source_schema', 'order_mode', 'order_type_id', 'menu_key', 'currency',
    'timezone', 'capture_date', 'schedule', 'order_at'}
MERCHANT_ID = r'(?:BL-[A-F0-9]{4}-[A-F0-9]{4}-[A-F0-9]{4}|[a-f0-9]{24})'


class SpotOnContractError(ValueError):
    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(code + (': ' + detail if detail else ''))


def require_supported(*, order_mode='pickup', source_schema=SOURCE_SCHEMA,
                      schema_version=CAPTURE_SCHEMA_VERSION, currency='USD'):
    if type(schema_version) is not int or schema_version != CAPTURE_SCHEMA_VERSION:
        raise SpotOnContractError('unsupported_capture_schema')
    if source_schema != SOURCE_SCHEMA:
        raise SpotOnContractError('unsupported_source_schema')
    if order_mode not in SUPPORTED_MODES:
        raise SpotOnContractError('unsupported_order_mode')
    if currency != 'USD':
        raise SpotOnContractError('unsupported_currency')
    return {'schema_version': schema_version, 'source_schema': source_schema,
            'order_mode': order_mode, 'currency': currency}


def native_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise SpotOnContractError('invalid_id')
    return value


def _text(value, code):
    if not isinstance(value, str) or not value.strip():
        raise SpotOnContractError(code)
    return value


def _merchant(value):
    if not isinstance(value, str) or not re.fullmatch(MERCHANT_ID, value):
        raise SpotOnContractError('invalid_merchant_id')
    return value


def _ids(values, *, empty=True):
    if not isinstance(values, (list, tuple, set)):
        raise SpotOnContractError('invalid_id_list')
    result = [native_id(v) for v in values]
    if len(result) != len(set(result)) or not empty and not result:
        raise SpotOnContractError('invalid_id_list')
    return sorted(result)


def _hash(value):
    try:
        raw = json.dumps(value, sort_keys=True, separators=(',', ':'),
                         ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError):
        raise SpotOnContractError('invalid_signature') from None
    return hashlib.sha256(raw).hexdigest()


def _checksum(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{64}', value):
        raise SpotOnContractError('invalid_signature')
    return value


def canonical_url(value):
    """Normalize entry URLs to a merchant route, not proof of mode or aliases.

    Recognizing an opaque ID's URL syntax does not establish its source schema.
    A source-proven business alias is resolved separately by validate_identity.
    """
    if not isinstance(value, str) or value != value.strip() or any(c.isspace() for c in value):
        raise SpotOnContractError('unsupported_restaurant_url')
    try:
        p = urlsplit(value)
        parts = p.path.strip('/').split('/')
        valid = (p.scheme == 'https' and p.hostname in ('order.spoton.com', 'o.spoton.com')
                 and not p.username and not p.password and p.port in (None, 443)
                 and '//' not in p.path)
        if parts[-1:] == ['pickup']:
            parts = parts[:-1]
        valid = valid and (len(parts) == 1 or len(parts) == 3 and p.hostname == 'order.spoton.com'
                          and all(re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', s) for s in parts[:2]))
        token = parts[-1] if parts else ''
        valid = valid and bool(re.fullmatch(MERCHANT_ID, token))
    except ValueError:
        valid = False
    if not valid:
        raise SpotOnContractError('unsupported_restaurant_url')
    return 'https://order.spoton.com/' + token


def validate_identity(identity, requested_url, *, expected_identity=None):
    """Cross-check descriptors; the reader still proves their raw-source origin."""
    if not isinstance(identity, dict):
        raise SpotOnContractError('invalid_identity')
    merchant = _merchant(identity.get('merchant_id'))
    native_id(identity.get('location_id'))
    if identity.get('source_url') != 'https://order.spoton.com/' + merchant:
        raise SpotOnContractError('identity_mismatch')
    alias = identity.get('business_alias')
    if alias is not None:
        _merchant(alias)
    requested_token = canonical_url(requested_url).rsplit('/', 1)[-1]
    if requested_token not in (merchant, alias):
        raise SpotOnContractError('identity_mismatch')
    for key in ('name', 'street_address', 'city', 'state', 'postal_code'):
        _text(identity.get(key), 'invalid_identity')
    if identity.get('country_code') != 'US':
        raise SpotOnContractError('unsupported_country')
    if expected_identity is not None:
        if not isinstance(expected_identity, dict):
            raise SpotOnContractError('invalid_identity')
        validate_identity(expected_identity, expected_identity.get('source_url'))
        if any(identity.get(k) != expected_identity.get(k) for k in IDENTITY_KEYS):
            raise SpotOnContractError('identity_mismatch')
        if expected_identity.get('business_alias') is not None and alias != expected_identity['business_alias']:
            raise SpotOnContractError('identity_mismatch')
    return identity


def _instant(value, code='invalid_schedule'):
    try:
        result = datetime.fromisoformat(value)
        if result.utcoffset() is None:
            raise ValueError('Offset required')
        return result
    except (TypeError, ValueError):
        raise SpotOnContractError(code) from None


def validate_context(context):
    if not isinstance(context, dict) or set(context) != CONTEXT_FIELDS:
        raise SpotOnContractError('invalid_context')
    require_supported(order_mode=context['order_mode'], source_schema=context['source_schema'], currency=context['currency'])
    if context['source_url'] != 'https://order.spoton.com/' + _merchant(context['merchant_id']):
        raise SpotOnContractError('identity_mismatch')
    native_id(context['location_id']); native_id(context['order_type_id'])
    if context['menu_key'] != 'served_pickup_catalog':
        raise SpotOnContractError('unsupported_menu_scope')
    try:
        zone = ZoneInfo(context['timezone'])
        if date.fromisoformat(context['capture_date']).isoformat() != context['capture_date']:
            raise ValueError('Canonical local date required')
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise SpotOnContractError('invalid_context') from None
    when = _instant(context['order_at'])
    if (when.astimezone(zone).isoformat() != context['order_at']
            or when.astimezone(zone).date().isoformat() < context['capture_date']):
        raise SpotOnContractError('invalid_schedule')
    schedule = context['schedule']
    if schedule == {'kind': 'asap'}:
        return context
    if (not isinstance(schedule, dict) or set(schedule) != {'kind', 'requested_for'}
            or schedule['kind'] != 'scheduled' or schedule['requested_for'] != context['order_at']):
        raise SpotOnContractError('unsupported_schedule')
    return context


def context_key(context):
    return _hash(validate_context(context))


def verify_fulfillment(context, before, after, *, request_started_at, request_finished_at):
    """Require native/API observations around a read, not just a closed modal.

    ASAP needs a native ASAP observation. The API field asapOrderDateTime alone
    cannot supply schedule_kind, confirmed or a verified request bracket.
    """
    validate_context(context)
    moments = []
    for observation in (before, after):
        if (not isinstance(observation, dict) or observation.get('context') != context
                or observation.get('confirmed') is not True or observation.get('basis') != 'native_and_api'
                or observation.get('fulfillment_blocked') is not False
                or observation.get('selected_mode') != 'pickup'
                or observation.get('merchant_id') != context['merchant_id']
                or observation.get('location_id') != context['location_id']
                or observation.get('order_type_id') != context['order_type_id']
                or observation.get('native_schedule_kind') != context['schedule']['kind']
                or _instant(observation.get('accepted_order_at')) != _instant(context['order_at'])):
            raise SpotOnContractError('unverified_fulfillment')
        moments.append(_instant(observation.get('observed_at'), 'unverified_fulfillment'))
    start = _instant(request_started_at, 'invalid_capture_window')
    finish = _instant(request_finished_at, 'invalid_capture_window')
    if (not moments[0] <= start <= finish <= moments[1]
            or start.astimezone(ZoneInfo(context['timezone'])).date().isoformat() != context['capture_date']
            or _instant(context['order_at']) < moments[1]):
        raise SpotOnContractError('fulfillment_context_changed')
    return context


def catalog_task(context):
    value = {'kind': 'catalog', 'context_key': context_key(context),
             **{k: context[k] for k in ('merchant_id', 'location_id')}}
    return {**value, 'key': _hash(value)}


def detail_task(item, context):
    """One root item-location and its whole tree; independent of run/profile/proxy.

    A catalog fingerprint is not a modifier revision or permission to reuse old
    details. Parent-priced sub-items remain inside this task, not global prices.
    """
    base = catalog_task(context)
    if not isinstance(item, dict) or item.get('is_sub_item') is not False:
        raise SpotOnContractError('invalid_root_item')
    signature = {k: native_id(item.get(k)) for k in ('item_id', 'item_location_id')}
    signature['section_ids'] = _ids(item.get('section_ids'), empty=False)
    signature['name'] = _text(item.get('name'), 'invalid_item')
    if not isinstance(item.get('description'), str):
        raise SpotOnContractError('invalid_description')
    price = item.get('price_cents')
    if type(price) is not int or price < 0:
        raise SpotOnContractError('invalid_price')
    availability = item.get('source_availability')
    fields = {'in_stock', 'is_available', 'use_quantity_on_hand', 'quantity_on_hand'}
    if (not isinstance(availability, dict) or set(availability) != fields
            or any(type(availability[k]) is not bool for k in fields - {'quantity_on_hand'})
            or not isinstance(availability['quantity_on_hand'], str)
            or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', availability['quantity_on_hand'])):
        raise SpotOnContractError('invalid_availability')
    signature.update(description=item['description'], price_cents=price, source_availability=availability)
    value = {k: v for k, v in base.items() if k != 'key'}
    value.update(kind='item_detail', item_id=signature['item_id'], item_location_id=signature['item_location_id'],
                 section_ids=signature['section_ids'], item_fingerprint=_hash(signature))
    return {**value, 'key': _hash(value)}


def _checked_task(task, context):
    base = catalog_task(context)
    if not isinstance(task, dict):
        raise SpotOnContractError('invalid_task')
    if task.get('kind') == 'catalog':
        if task != base:
            raise SpotOnContractError('invalid_task')
        return task
    fields = set(base) | {'item_id', 'item_location_id', 'section_ids', 'item_fingerprint'}
    if (task.get('kind') != 'item_detail' or set(task) != fields
            or any(task[k] != base[k] for k in ('context_key', 'merchant_id', 'location_id'))):
        raise SpotOnContractError('invalid_task')
    native_id(task['item_id']); native_id(task['item_location_id']); _checksum(task['item_fingerprint'])
    if _ids(task['section_ids'], empty=False) != task['section_ids'] or task['key'] != _hash({k: v for k, v in task.items() if k != 'key'}):
        raise SpotOnContractError('invalid_task')
    return task


def validate_request(task, context, url):
    """Match the observed GET route, native pickup type and exact selected instant."""
    _checked_task(task, context)
    try:
        p = urlsplit(url); query = parse_qs(p.query, keep_blank_values=True)
        expected = {'orderTypeId', 'orderDateTime'}
        path = '/api/merchants/' + context['merchant_id']
        if task['kind'] == 'catalog':
            path += '/menu-groups'; expected.add('includeMenuItems')
        else:
            path += '/menu-items/' + task['item_location_id']
        valid = (p.scheme == 'https' and p.hostname == 'order.spoton.com'
                 and not p.username and not p.password and not p.fragment and p.port in (None, 443)
                 and p.path == path and set(query) == expected and all(len(v) == 1 for v in query.values())
                 and query['orderTypeId'] == [context['order_type_id']]
                 and _instant(query['orderDateTime'][0]) == _instant(context['order_at'])
                 and (task['kind'] != 'catalog' or query['includeMenuItems'] == ['true']))
    except (TypeError, ValueError, AttributeError):
        valid = False
    if not valid:
        raise SpotOnContractError('request_context_mismatch')
    return url


def validate_receipt_descriptor(receipt, task, context):
    """Check structural scope; later readers authenticate body/tree/proofs/age."""
    _checked_task(task, context)
    if not isinstance(receipt, dict):
        raise SpotOnContractError('invalid_receipt')
    require_supported(schema_version=receipt.get('schema_version'), source_schema=receipt.get('source_schema'))
    if receipt.get('task_key') != task['key'] or receipt.get('context_key') != context_key(context):
        raise SpotOnContractError('receipt_scope_mismatch')
    for key in ('run_id', 'attempt_id'):
        _text(receipt.get(key), 'invalid_receipt')
    content_type = receipt.get('content_type')
    if (receipt.get('method') != 'GET' or type(receipt.get('status')) is not int or receipt['status'] != 200
            or not isinstance(content_type, str) or content_type.split(';')[0].strip().lower() != 'application/json'):
        raise SpotOnContractError('rejected_response')
    validate_request(task, context, receipt.get('request_url'))
    if receipt.get('response_url') != receipt['request_url']:
        raise SpotOnContractError('request_context_mismatch')
    start = _instant(receipt.get('request_started_at'), 'invalid_capture_window')
    finish = _instant(receipt.get('request_finished_at'), 'invalid_capture_window')
    if (start > finish or start.astimezone(ZoneInfo(context['timezone'])).date().isoformat() != context['capture_date']
            or _instant(context['order_at']) < finish):
        raise SpotOnContractError('invalid_capture_window')
    body = receipt.get('body')
    if not isinstance(body, dict):
        raise SpotOnContractError('invalid_artifact_reference')
    _text(body.get('path'), 'invalid_artifact_reference'); _checksum(body.get('sha256'))
    coverage = receipt.get('coverage')
    if not isinstance(coverage, dict):
        raise SpotOnContractError('invalid_coverage')
    if task['kind'] == 'catalog':
        categories = _ids(coverage.get('section_ids'), empty=False)
        rows = coverage.get('items')
        if not isinstance(rows, list) or not rows or coverage.get('inventory_complete') is not True:
            raise SpotOnContractError('incomplete_catalog_coverage')
        locations = []
        for row in rows:
            if not isinstance(row, dict):
                raise SpotOnContractError('invalid_coverage')
            native_id(row.get('item_id')); locations.append(native_id(row.get('item_location_id')))
            if not set(_ids(row.get('section_ids'), empty=False)) <= set(categories):
                raise SpotOnContractError('invalid_category_membership')
        _ids(locations, empty=False)
    elif (coverage.get('item_id') != task['item_id'] or coverage.get('item_location_id') != task['item_location_id']
          or any(coverage.get(k) is not True for k in ('tree_complete', 'pricing_validated', 'rules_validated'))):
        raise SpotOnContractError('incomplete_detail_coverage')
    return receipt


def completion_summary(inventory_keys, selected_keys, successful_keys, deferred_keys=(), *,
                       inventory_validated, context_verified, latest_attempt_valid):
    """Summarize already validated/fresh tree receipts using shared queue rules.

    A new failure suppresses completion, not retained progress. There is no
    restaurant-wide completion claim from a single requested pickup context.
    """
    for values in (inventory_keys, selected_keys, successful_keys, deferred_keys):
        _ids(values)
    if (any(type(v) is not bool for v in (inventory_validated, context_verified, latest_attempt_valid))
            or not set(deferred_keys) <= set(selected_keys)):
        raise SpotOnContractError('invalid_completion_input')
    successes = successful_keys if context_verified else []
    menu = capture_progress(inventory_keys, successes)
    batch = resume_batch(selected_keys, inventory_keys, successes, deferred_keys)
    usable = inventory_validated and context_verified and latest_attempt_valid
    complete = usable and menu['complete']
    return {'scope': 'served_pickup_catalog', 'inventory_validated': inventory_validated,
            'context_verified': context_verified, 'latest_attempt_valid': latest_attempt_valid,
            'inventory_tasks': len(inventory_keys), 'successful_tasks': menu['successful'], 'pending_tasks': menu['pending'],
            'selected_tasks': len(selected_keys), 'deferred_tasks': batch['deferred_items'],
            'batch_complete': usable and bool(batch['active_batch_items']) and not batch['pending_keys'],
            'menu_complete': complete, 'restaurant_complete': False, 'complete': complete}
