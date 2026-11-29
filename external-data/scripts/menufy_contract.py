"""Menufy's capture boundary; no parsing, browser I/O or receipt authentication.

Helpers consume normalized, source-validated facts. A shaped context is not proof
of pickup, and completion counters cannot authenticate artifacts or freshness.
"""
from __future__ import annotations

from datetime import date, datetime
import hashlib
import ipaddress
import json
import re
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from menu_detail_queue import capture_progress, resume_batch

CAPTURE_SCHEMA_VERSION = 1
SOURCE_SCHEMA = 'menufy-categories-v1-websiteitem'
SUPPORTED_MODES = ('pickup',)
CONTEXT_FIELDS = {'source_schema', 'location_id', 'source_url', 'order_mode',
                  'menu_key', 'timezone', 'capture_date', 'schedule'}
ITEM_FLAGS = {'isActive', 'isDeleted', 'isItemCategoryOpen'}
SECTION_FLAGS = {'isActive', 'isDeleted', 'isUnavailable', 'isCarryoutAvailable',
                 'isDeliveryAvailable', 'isDineInAvailable'}


class MenufyContractError(ValueError):
    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(code + (': ' + detail if detail else ''))


def require_supported(*, order_mode='pickup', source_schema=SOURCE_SCHEMA,
                      schema_version=CAPTURE_SCHEMA_VERSION):
    """Reject unsupported requests before browser startup or publication."""
    if type(schema_version) is not int or schema_version != CAPTURE_SCHEMA_VERSION:
        raise MenufyContractError('unsupported_capture_schema')
    if source_schema != SOURCE_SCHEMA:
        raise MenufyContractError('unsupported_source_schema')
    if order_mode not in SUPPORTED_MODES:
        raise MenufyContractError('unsupported_order_mode')
    return {'schema_version': schema_version, 'source_schema': source_schema,
            'order_mode': order_mode}


def stable_id(value):
    """Native location/item/category IDs normalize to positive decimal strings."""
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]*', value):
        raise MenufyContractError('invalid_id')
    return value


def _text(value, code):
    if not isinstance(value, str) or not value.strip():
        raise MenufyContractError(code)
    return value


def canonical_url(value):
    """Normalize observed HTTPS root and /order storefront entries.

    This is URL normalization, not Menufy detection or restaurant verification.
    Keep www/subdomain distinctions; tracking flags never prove ordering context.
    """
    if not isinstance(value, str) or value != value.strip() or any(c.isspace() for c in value):
        raise MenufyContractError('unsupported_restaurant_url')
    try:
        parts = urlsplit(value)
        host = parts.hostname or ''
        valid = (parts.scheme == 'https' and not parts.username and not parts.password
                 and parts.port in (None, 443) and parts.path in ('', '/', '/order')
                 and re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+', host)
                 and host not in ('menufy.com', 'www.menufy.com', 'api.menufy.com'))
        try:
            ipaddress.ip_address(host)
            valid = False
        except ValueError:
            pass
    except ValueError:
        valid = False
    if not valid:
        raise MenufyContractError('unsupported_restaurant_url')
    return urlunsplit(('https', host, '/', '', ''))


def validate_identity(identity, requested_url, *, expected_location_id=None):
    """Check normalized identity; readers must also cross-check raw sources."""
    if not isinstance(identity, dict):
        raise MenufyContractError('invalid_identity')
    ident = stable_id(identity.get('location_id'))
    if (identity.get('source_url') != canonical_url(requested_url)
            or expected_location_id is not None and ident != stable_id(expected_location_id)):
        raise MenufyContractError('identity_mismatch')
    for key in ('name', 'street_address', 'city', 'state', 'postal_code'):
        _text(identity.get(key), 'invalid_identity')
    return identity


def _instant(value, code):
    try:
        instant = datetime.fromisoformat(value)
        if instant.utcoffset() is None:
            raise ValueError('offset required')
        return instant
    except (ValueError, TypeError):
        raise MenufyContractError(code) from None


def validate_context(context):
    """Validate a descriptor, not a live pickup or scheduling receipt.

    ASAP and exact scheduled-pickup descriptors are specified here; the later
    browser reader must prove which one the native/server state accepted.
    """
    if not isinstance(context, dict) or set(context) != CONTEXT_FIELDS:
        raise MenufyContractError('invalid_context')
    require_supported(order_mode=context['order_mode'], source_schema=context['source_schema'])
    stable_id(context['location_id'])
    if context['source_url'] != canonical_url(context['source_url']):
        raise MenufyContractError('invalid_context')
    if context['menu_key'] != 'catalog_all':
        raise MenufyContractError('unsupported_menu_scope')
    try:
        zone = ZoneInfo(context['timezone'])
        if date.fromisoformat(context['capture_date']).isoformat() != context['capture_date']:
            raise ValueError('canonical local date required')
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        raise MenufyContractError('invalid_context') from None
    schedule = context['schedule']
    if schedule == {'kind': 'asap'}:
        return context
    if not isinstance(schedule, dict) or set(schedule) != {'kind', 'requested_for'} or schedule['kind'] != 'scheduled':
        raise MenufyContractError('unsupported_schedule')
    when = _instant(schedule['requested_for'], 'invalid_schedule')
    local = when.astimezone(zone)
    if (schedule['requested_for'] != local.isoformat()
            or local.date().isoformat() < context['capture_date']):
        raise MenufyContractError('invalid_schedule')
    return context


def verify_fulfillment(context, before, after, *, request_started_at, request_finished_at):
    """Require committed non-dine-in CarryOut observations bracketing reads.

    A reader must authenticate the raw proofs behind these normalized records.
    Clicking Update or hiding the modal cannot establish confirmed=True alone.
    """
    validate_context(context)
    moments = []
    for observation in (before, after):
        if (not isinstance(observation, dict) or observation.get('confirmed') is not True
                or observation.get('committed') is not True
                or observation.get('selected_mode') != 'pickup'
                or observation.get('native_order_type') != 'CarryOut'
                or observation.get('dine_in') is not False
                or observation.get('context') != context):
            raise MenufyContractError('unverified_fulfillment')
        moments.append(_instant(observation.get('observed_at'), 'unverified_fulfillment'))
    start = _instant(request_started_at, 'invalid_capture_window')
    finish = _instant(request_finished_at, 'invalid_capture_window')
    if not moments[0] <= start <= finish <= moments[1]:
        raise MenufyContractError('fulfillment_context_changed')
    if start.astimezone(ZoneInfo(context['timezone'])).date().isoformat() != context['capture_date']:
        raise MenufyContractError('fulfillment_context_changed')
    if context['schedule']['kind'] == 'scheduled':
        if _instant(context['schedule']['requested_for'], 'invalid_schedule') < moments[1]:
            raise MenufyContractError('fulfillment_context_changed')
    return context


def _digest(value):
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(',', ':'),
                             ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, TypeError):
        raise MenufyContractError('invalid_signature') from None
    return hashlib.sha256(encoded).hexdigest()


def context_key(context):
    return _digest(validate_context(context))


def _flags(value, names):
    if not isinstance(value, dict) or set(value) != names or any(type(v) is not bool for v in value.values()):
        raise MenufyContractError('invalid_availability')
    return value


def detail_task(item, section, context):
    """One item/enclosing-category pair; no profile, proxy or run in its key.

    Catalog membership must be validated before this helper. Missing source
    flags are not coerced to false; hours remain declarations, not orderability.
    """
    scope_key = context_key(context)
    if not isinstance(item, dict) or not isinstance(section, dict):
        raise MenufyContractError('invalid_item')
    item_id, section_id = stable_id(item.get('item_id')), stable_id(section.get('section_id'))
    memberships = item.get('section_ids')
    if (not isinstance(memberships, list) or not memberships
            or len(memberships) != len(set(map(str, memberships)))
            or section_id not in memberships):
        raise MenufyContractError('invalid_category_membership')
    for value in memberships:
        stable_id(value)
    _text(item.get('name'), 'invalid_item')
    _text(section.get('name'), 'invalid_section')
    if (not isinstance(item.get('description'), str)
            or not isinstance(section.get('description'), str)):
        raise MenufyContractError('invalid_description')
    if type(item.get('price_cents')) is not int or item['price_cents'] < 0:
        raise MenufyContractError('invalid_price')
    if type(item.get('has_upgrades')) is not bool:
        raise MenufyContractError('invalid_item')
    _flags(item.get('source_availability'), ITEM_FLAGS)
    _flags(section.get('source_availability'), SECTION_FLAGS)
    quantity = item.get('quantity_available')
    if 'quantity_available' not in item or quantity is not None and (type(quantity) is not int or quantity < 0):
        raise MenufyContractError('invalid_availability')
    if not isinstance(section.get('declared_hours'), dict):
        raise MenufyContractError('invalid_declared_hours')
    signature = {k: item[k] for k in ('item_id', 'name', 'description', 'price_cents',
                                    'has_upgrades', 'source_availability', 'quantity_available')}
    signature['section'] = {k: section[k] for k in ('section_id', 'name', 'description',
                                                  'source_availability', 'declared_hours')}
    fingerprint = _digest(signature)
    return {'key': f"{context['location_id']}:{item_id}:{section_id}:{_digest([scope_key, fingerprint])}",
            'location_id': context['location_id'], 'item_id': item_id, 'section_id': section_id,
            'item_route': f'/WebsiteItem/{item_id}/{section_id}',
            'context_key': scope_key, 'item_fingerprint': fingerprint}


def require_task_coverage(task, *, location_id, item_id, section_id, item_route):
    """Validate receipt linkage; the parser still validates groups/prices/rules."""
    if not isinstance(task, dict):
        raise MenufyContractError('invalid_task')
    for key, value in (('location_id', location_id), ('item_id', item_id), ('section_id', section_id)):
        if stable_id(value) != task.get(key):
            raise MenufyContractError('identity_mismatch')
    expected = f'/WebsiteItem/{item_id}/{section_id}'
    if task.get('item_route') != expected or item_route != expected:
        raise MenufyContractError('item_route_mismatch')


def completion_summary(inventory_keys, selected_keys, successful_keys, deferred_keys=(), *, inventory_validated):
    """Use shared queue semantics on already validated, fresh receipt keys.

    The later reader must exclude successes invalidated by a newer failed attempt.
    Catalog completeness is scoped; schedules never prove restaurant coverage.
    """
    for values in (inventory_keys, selected_keys, successful_keys, deferred_keys):
        if (not isinstance(values, (list, tuple, set))
                or any(not isinstance(v, str) or not v for v in values)
                or len(values) != len(set(values))):
            raise MenufyContractError('invalid_task_keys')
    if type(inventory_validated) is not bool or not set(deferred_keys) <= set(selected_keys):
        raise MenufyContractError('invalid_completion_input')
    menu = capture_progress(inventory_keys, successful_keys)
    batch = resume_batch(selected_keys, inventory_keys, successful_keys, deferred_keys)
    active = set(batch['selected_keys']) - set(batch['deferred_keys'])
    complete = inventory_validated and menu['complete']
    return {'scope': 'served_catalog', 'inventory_validated': inventory_validated,
            'inventory_tasks': len(inventory_keys), 'successful_tasks': menu['successful'],
            'pending_tasks': menu['pending'], 'selected_tasks': len(selected_keys),
            'deferred_tasks': batch['deferred_items'],
            'batch_complete': inventory_validated and bool(active) and not batch['pending_keys'],
            'menu_complete': complete, 'restaurant_complete': False, 'complete': complete}
