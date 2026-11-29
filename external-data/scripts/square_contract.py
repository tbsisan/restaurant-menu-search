"""Square's capture boundary: normalized facts, not parsing or live proof.

Receipt descriptors bind bulk work to its requested source/context. The later
parser and storage reader must validate actual source bodies, hashes, identity,
fulfillment and freshness before supplying successes to completion_summary.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
import hashlib
import ipaddress
import json
import re
from urllib.parse import parse_qs, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CAPTURE_SCHEMA_VERSION = 1
SOURCE_SCHEMA = 'square-online-weebly-v28'
SUPPORTED_MODES = ('pickup',)
IDENTITY_KEYS = ('source_url', 'owner_id', 'storefront_site_id', 'catalog_site_id',
                 'merchant_id', 'location_id')
CONTEXT_FIELDS = set(IDENTITY_KEYS) | {'source_schema', 'order_mode', 'menu_key',
                                    'currency', 'timezone', 'capture_date', 'schedule'}
BULK_KINDS = ('catalog_page', 'categories', 'availability_batch')
REQUIRED_RELATIONS = ('categories', 'modifiers', 'options', 'skus')


class SquareContractError(ValueError):
    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(code + (': ' + detail if detail else ''))


def require_supported(*, order_mode='pickup', source_schema=SOURCE_SCHEMA,
                      schema_version=CAPTURE_SCHEMA_VERSION, currency='USD'):
    """Reject unimplemented requests before browser startup or publication."""
    if type(schema_version) is not int or schema_version != CAPTURE_SCHEMA_VERSION:
        raise SquareContractError('unsupported_capture_schema')
    if source_schema != SOURCE_SCHEMA:
        raise SquareContractError('unsupported_source_schema')
    if order_mode not in SUPPORTED_MODES:
        raise SquareContractError('unsupported_order_mode')
    if currency != 'USD':
        raise SquareContractError('unsupported_currency')
    return {'schema_version': schema_version, 'source_schema': source_schema,
            'order_mode': order_mode, 'currency': currency}


def _text(value, code):
    if not isinstance(value, str) or not value.strip():
        raise SquareContractError(code)
    return value


def native_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise SquareContractError('invalid_id')
    return value


def _decimal_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]*', value):
        raise SquareContractError('invalid_site_identity')
    return value


def _positive(value, code):
    if type(value) is not int or value < 1:
        raise SquareContractError(code)
    return value


def _ids(values, *, allow_empty=True):
    if not isinstance(values, (list, tuple)):
        raise SquareContractError('invalid_id_list')
    values = [native_id(v) for v in values]
    if len(values) != len(set(values)) or not allow_empty and not values:
        raise SquareContractError('invalid_id_list')
    return sorted(values)


def _digest(value):
    try:
        raw = json.dumps(value, sort_keys=True, separators=(',', ':'),
                         ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, TypeError):
        raise SquareContractError('invalid_signature') from None
    return hashlib.sha256(raw).hexdigest()


def canonical_url(value):
    """Storefront identity only; URL flags never prove pickup/location selection.

    Root and /s/order are entry surfaces of one storefront. Custom domains still
    require source detection and identity proof; this is not a provider detector.
    """
    if not isinstance(value, str) or value != value.strip() or any(c.isspace() for c in value):
        raise SquareContractError('unsupported_restaurant_url')
    try:
        p = urlsplit(value)
        host = p.hostname or ''
        valid = (p.scheme == 'https' and not p.username and not p.password
                 and p.port in (None, 443) and p.path in ('', '/', '/s/order', '/s/order/')
                 and re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+', host)
                 and host not in ('square.site', 'www.square.site', 'squareup.com',
                                  'www.squareup.com', 'api.squareup.com', 'cdn5.editmysite.com'))
        try:
            ipaddress.ip_address(host)
            valid = False
        except ValueError:
            pass
    except ValueError:
        valid = False
    if not valid:
        raise SquareContractError('unsupported_restaurant_url')
    return urlunsplit(('https', host, '/', '', ''))


def _identity_fields(value):
    if not isinstance(value, dict):
        raise SquareContractError('invalid_identity')
    if value.get('source_url') != canonical_url(value.get('source_url')):
        raise SquareContractError('invalid_identity')
    for key in ('owner_id', 'storefront_site_id', 'catalog_site_id'):
        _decimal_id(value.get(key))
    for key in ('merchant_id', 'location_id'):
        native_id(value.get(key))
    return {key: value[key] for key in IDENTITY_KEYS}


def validate_identity(identity, requested_url, *, expected_identity=None, location_aliases=None):
    """Check normalized binding; alias maps must come from validated source proof.

    A storefront and its catalog can have different site IDs (observed at Café
    de Casa). Both are bound to the merchant/location; equality is not required.
    Cross-domain redirects need separate verified alias support in a later reader.
    """
    fields = _identity_fields(identity)
    if canonical_url(requested_url) != fields['source_url']:
        raise SquareContractError('identity_mismatch')
    for key in ('name', 'street_address', 'city', 'state', 'postal_code'):
        _text(identity.get(key), 'invalid_identity')
    if location_aliases is None:
        location_aliases = {}
    if not isinstance(location_aliases, dict):
        raise SquareContractError('invalid_location_alias')
    for old, current in location_aliases.items():
        native_id(old)
        if native_id(current) != fields['location_id']:
            raise SquareContractError('identity_mismatch')
    hints = parse_qs(urlsplit(requested_url).query, keep_blank_values=True)
    for name in ('location', 'location_id'):
        for value in hints.get(name, []):
            if value != fields['location_id'] and location_aliases.get(value) != fields['location_id']:
                raise SquareContractError('unresolved_location_alias')
    if expected_identity is not None:
        expected = _identity_fields(expected_identity)
        if fields != expected:
            raise SquareContractError('identity_mismatch')
    return identity


def _instant(value, code):
    try:
        result = datetime.fromisoformat(value)
        if result.utcoffset() is None:
            raise ValueError('offset required')
        return result
    except (ValueError, TypeError):
        raise SquareContractError(code) from None


def validate_context(context):
    """ASAP/scheduled descriptors are scope, not accepted fulfillment proof."""
    if not isinstance(context, dict) or set(context) != CONTEXT_FIELDS:
        raise SquareContractError('invalid_context')
    _identity_fields(context)
    require_supported(order_mode=context['order_mode'], source_schema=context['source_schema'],
                      currency=context['currency'])
    if context['menu_key'] != 'pickup_catalog':
        raise SquareContractError('unsupported_menu_scope')
    try:
        zone = ZoneInfo(context['timezone'])
        if date.fromisoformat(context['capture_date']).isoformat() != context['capture_date']:
            raise ValueError('canonical local date required')
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        raise SquareContractError('invalid_context') from None
    schedule = context['schedule']
    if schedule == {'kind': 'asap'}:
        return context
    if (not isinstance(schedule, dict) or set(schedule) != {'kind', 'requested_for'}
            or schedule['kind'] != 'scheduled'):
        raise SquareContractError('unsupported_schedule')
    when = _instant(schedule['requested_for'], 'invalid_schedule')
    local = when.astimezone(zone)
    if (when.microsecond or schedule['requested_for'] != local.isoformat()
            or local.date().isoformat() < context['capture_date']):
        raise SquareContractError('invalid_schedule')
    return context


def context_key(context):
    return _digest(validate_context(context))


def _ready_at(context, value):
    _positive(value, 'invalid_ready_at')
    if (context['schedule']['kind'] == 'scheduled'
            and int(_instant(context['schedule']['requested_for'], 'invalid_schedule').timestamp()) != value):
        raise SquareContractError('schedule_mismatch')
    return value


def verify_fulfillment(context, before, after, *, request_started_at, request_finished_at):
    """Require native pickup plus matching API context bracketing source reads.

    The future browser reader must authenticate these observations and save their
    underlying evidence. No checkout/cart mutation is needed to verify menu scope.
    """
    validate_context(context)
    moments, ready_times = [], []
    for obs in (before, after):
        if (not isinstance(obs, dict) or obs.get('confirmed') is not True
                or obs.get('basis') != 'native_and_api' or obs.get('selected_mode') != 'pickup'
                or obs.get('schedule_kind') != context['schedule']['kind']
                or obs.get('location_id') != context['location_id'] or obs.get('context') != context):
            raise SquareContractError('unverified_fulfillment')
        moments.append(_instant(obs.get('observed_at'), 'unverified_fulfillment'))
        ready_times.append(_ready_at(context, obs.get('effective_ready_at')))
    start = _instant(request_started_at, 'invalid_capture_window')
    finish = _instant(request_finished_at, 'invalid_capture_window')
    if (not moments[0] <= start <= finish <= moments[1]
            or ready_times[0] != ready_times[1]
            or start.astimezone(ZoneInfo(context['timezone'])).date().isoformat() != context['capture_date']
            or ready_times[1] < moments[1].timestamp()):
        raise SquareContractError('fulfillment_context_changed')
    return context


def bulk_task(context, kind, *, effective_ready_at, page=None, per_page=None, product_ids=None):
    """Stable request identity; independent of browser, proxy and run.

    A task key is not a catalog revision and never authorizes cross-run reuse on
    its own. Storefront cache-version is not an inventory revision either.
    """
    context_key(context)
    _ready_at(context, effective_ready_at)
    if kind not in BULK_KINDS:
        raise SquareContractError('unsupported_bulk_kind')
    value = {'kind': kind, 'context': deepcopy(context), 'effective_ready_at': effective_ready_at}
    if kind == 'catalog_page':
        value.update(page=_positive(page, 'invalid_pagination'),
                     per_page=_positive(per_page, 'invalid_pagination'))
        if product_ids is not None:
            raise SquareContractError('invalid_bulk_scope')
    elif kind == 'availability_batch':
        value['product_ids'] = _ids(product_ids, allow_empty=False)
        if page is not None or per_page is not None:
            raise SquareContractError('invalid_bulk_scope')
    elif any(v is not None for v in (page, per_page, product_ids)):
        raise SquareContractError('invalid_bulk_scope')
    return {'key': _digest(value), **value}


def _checked_task(task):
    if not isinstance(task, dict):
        raise SquareContractError('invalid_bulk_task')
    expected = bulk_task(task.get('context'), task.get('kind'),
                         effective_ready_at=task.get('effective_ready_at'),
                         page=task.get('page'), per_page=task.get('per_page'),
                         product_ids=task.get('product_ids'))
    if expected != task:
        raise SquareContractError('invalid_bulk_task')
    return task


def validate_request(task, url):
    """Bind native pickup scope to the actual public API request parameters."""
    _checked_task(task)
    context, kind = task['context'], task['kind']
    try:
        p = urlsplit(url)
        valid = (p.scheme == 'https' and p.hostname == 'cdn5.editmysite.com'
                 and p.port in (None, 443) and not p.username and not p.password and not p.fragment)
        q = parse_qs(p.query, keep_blank_values=True)
    except (ValueError, TypeError, AttributeError):
        raise SquareContractError('request_context_mismatch') from None
    base = f"/app/store/api/v28/editor/users/{context['owner_id']}/sites/{context['storefront_site_id']}"
    location = context['location_id']
    if kind == 'catalog_page':
        path = f'{base}/store-locations/{location}/products'
        allowed = {'page', 'per_page', 'include', 'has_categories', 'fulfillments[]', 'cache-version'}
        valid = (valid and q.get('page') == [str(task['page'])]
                 and q.get('per_page') == [str(task['per_page'])] and q.get('has_categories') == ['1']
                 and q.get('fulfillments[]') == ['pickup'] and len(q.get('include', [])) == 1
                 and set(REQUIRED_RELATIONS) <= set(q.get('include', [''])[0].split(',')))
    elif kind == 'categories':
        path = f'{base}/store-locations/{location}/categories'
        allowed = {'max_depth', 'nested', 'product_counts_fulfillments[]', 'ready_at', 'cache-version'}
        depth = q.get('max_depth', [''])
        valid = (valid and q.get('product_counts_fulfillments[]') == ['pickup'] and q.get('nested') == ['1']
                 and q.get('ready_at') == [str(task['effective_ready_at'])]
                 and len(depth) == 1 and bool(re.fullmatch(r'[1-9][0-9]*', depth[0])))
    else:
        path = f'{base}/locations/{location}/item-availabilities'
        allowed = {'ids[]', 'ready_at', 'cache-version'}
        valid = (valid and q.get('ready_at') == [str(task['effective_ready_at'])]
                 and sorted(q.get('ids[]', [])) == task['product_ids'])
    if not valid or p.path != path or not set(q) <= allowed:
        raise SquareContractError('request_context_mismatch')
    return url


def validate_receipt_descriptor(receipt, task):
    """Validate structural linkage, not file contents, raw schemas or freshness.

    Preserve failed/rejected bodies separately. They cannot become successful
    receipts by supplying an empty coverage list or a success flag.
    """
    _checked_task(task)
    if not isinstance(receipt, dict):
        raise SquareContractError('invalid_receipt')
    require_supported(schema_version=receipt.get('schema_version'), source_schema=receipt.get('source_schema'))
    if (receipt.get('task_key') != task['key'] or receipt.get('context_key') != context_key(task['context'])
            or receipt.get('effective_ready_at') != task['effective_ready_at']):
        raise SquareContractError('receipt_scope_mismatch')
    _text(receipt.get('run_id'), 'invalid_receipt')
    _text(receipt.get('attempt_id'), 'invalid_receipt')
    start = _instant(receipt.get('request_started_at'), 'invalid_capture_window')
    finish = _instant(receipt.get('request_finished_at'), 'invalid_capture_window')
    if (finish < start or start.astimezone(ZoneInfo(task['context']['timezone'])).date().isoformat()
            != task['context']['capture_date'] or task['effective_ready_at'] < finish.timestamp()):
        raise SquareContractError('invalid_capture_window')
    body = receipt.get('body')
    if (not isinstance(body, dict) or not isinstance(body.get('path'), str) or not body['path']
            or not isinstance(body.get('sha256'), str) or not re.fullmatch(r'[0-9a-f]{64}', body['sha256'])):
        raise SquareContractError('invalid_artifact_reference')
    if type(receipt.get('status')) is not int or receipt['status'] != 200 or receipt.get('method') != 'GET':
        raise SquareContractError('rejected_response')
    validate_request(task, receipt.get('request_url'))
    coverage = receipt.get('coverage')
    if not isinstance(coverage, dict):
        raise SquareContractError('invalid_coverage')
    kind = task['kind']
    if kind == 'categories':
        _ids(coverage.get('category_ids'), allow_empty=False)
    elif kind == 'availability_batch':
        if _ids(coverage.get('product_ids'), allow_empty=False) != task['product_ids']:
            raise SquareContractError('incomplete_availability_coverage')
    else:
        rows = coverage.get('products')
        if not isinstance(rows, list) or not rows:
            raise SquareContractError('empty_catalog')
        ids = []
        for row in rows:
            if not isinstance(row, dict):
                raise SquareContractError('invalid_coverage')
            ids.append(native_id(row.get('item_id')))
            if row.get('catalog_site_id') != task['context']['catalog_site_id']:
                raise SquareContractError('identity_mismatch')
            _ids(row.get('sku_ids'), allow_empty=False)
            _ids(row.get('modifier_group_ids'))
            _ids(row.get('option_ids'))
            if _ids(row.get('complete_relations')) != sorted(REQUIRED_RELATIONS):
                raise SquareContractError('incomplete_relation_coverage')
        _ids(ids)
        pagination = coverage.get('pagination')
        if not isinstance(pagination, dict):
            raise SquareContractError('invalid_pagination')
        for key in ('current_page', 'per_page', 'count', 'total', 'total_pages'):
            _positive(pagination.get(key), 'invalid_pagination')
        total, per_page, page = pagination['total'], task['per_page'], task['page']
        if (pagination['current_page'] != page or pagination['per_page'] != per_page
                or pagination['total_pages'] != (total + per_page - 1) // per_page
                or page > pagination['total_pages'] or pagination['count'] != len(ids)
                or len(ids) != min(per_page, total - (page - 1) * per_page)):
            raise SquareContractError('incomplete_page_coverage')
    return receipt


def completion_summary(tasks, selected_keys, successful_keys, *, inventory_validated,
                       relations_validated, context_verified, latest_attempt_valid):
    """Describe already authenticated/current facts; never validate saved output.

    Expected tasks must include every catalog page and availability batch. Step 5
    supplies artifact/freshness/latest-attempt validation; these booleans are not
    substitutes for that reader. An old receipt's task key alone is insufficient.
    """
    if not isinstance(tasks, (list, tuple)):
        raise SquareContractError('invalid_bulk_tasks')
    expected = [_checked_task(t)['key'] for t in tasks]
    expected = _ids(expected)
    selected, successful = _ids(selected_keys), _ids(successful_keys)
    flags = (inventory_validated, relations_validated, context_verified, latest_attempt_valid)
    if any(type(v) is not bool for v in flags) or not set(selected) <= set(expected):
        raise SquareContractError('invalid_completion_input')
    if len({context_key(t['context']) for t in tasks}) > 1 or len({t['effective_ready_at'] for t in tasks}) > 1:
        raise SquareContractError('mixed_capture_contexts')
    current_success = set(successful) & set(expected)
    usable = context_verified and latest_attempt_valid
    # A newer failure blocks a successful publication, but does not erase other
    # authenticated units retained from an interrupted compatible capture.
    if not context_verified:
        current_success = set()
    complete = (usable and inventory_validated and relations_validated and bool(expected)
                and {t['kind'] for t in tasks} == set(BULK_KINDS)
                and set(expected) <= current_success)
    return {'scope': 'pickup_catalog', 'expected_units': len(expected),
            'successful_units': len(current_success), 'pending_units': len(expected) - len(current_success),
            'selected_units': len(selected), 'batch_complete': usable and bool(selected) and set(selected) <= current_success,
            'inventory_validated': inventory_validated, 'relations_validated': relations_validated,
            'context_verified': context_verified, 'latest_attempt_valid': latest_attempt_valid,
            'menu_complete': complete, 'restaurant_complete': False, 'complete': complete}
