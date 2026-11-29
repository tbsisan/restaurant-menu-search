"""Slice's capture boundary, not a parser, browser worker or receipt validator.

Completion helpers consume already validated task keys. They cannot establish
source completeness, fulfillment or freshness from counters/flags alone.
"""
from __future__ import annotations

from datetime import date, datetime
import hashlib
import json
import re
from urllib.parse import urlsplit, urlunsplit, parse_qsl
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from menu_detail_queue import capture_progress, resume_batch

CAPTURE_SCHEMA_VERSION = 1
SOURCE_SCHEMA = 'slice-core-v3-legacy'
SUPPORTED_MODES = ('pickup',)
CONTEXT_FIELDS = {'source_schema', 'shop_id', 'web_slug', 'order_mode', 'menu_key',
                  'timezone', 'capture_date', 'schedule'}
WEB_SLUG = r'[a-z]{2}/[a-z0-9]+(?:-[a-z0-9]+)*/[0-9]{5}/[a-z0-9]+(?:-[a-z0-9]+)*'


class SliceContractError(ValueError):
    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(code + (': ' + detail if detail else ''))


def require_supported(*, order_mode='pickup', source_schema=SOURCE_SCHEMA,
                      schema_version=CAPTURE_SCHEMA_VERSION):
    """Reject unsupported requests before starting a browser or publishing data."""
    if type(schema_version) is not int or schema_version != CAPTURE_SCHEMA_VERSION:
        raise SliceContractError('unsupported_capture_schema')
    if source_schema != SOURCE_SCHEMA:
        raise SliceContractError('unsupported_source_schema')
    if order_mode not in SUPPORTED_MODES:
        raise SliceContractError('unsupported_order_mode')
    return {'schema_version': schema_version, 'source_schema': source_schema,
            'order_mode': order_mode}


def _text(value, code):
    if not isinstance(value, str) or not value.strip():
        raise SliceContractError(code)
    return value


def stable_id(value):
    """Normalized IDs are strings; never accept bools, floats or empty IDs."""
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]*', value):
        raise SliceContractError('invalid_id')
    return value


def canonical_url(value):
    """Only the observed HTTPS restaurant route; query flags are not context."""
    if not isinstance(value, str) or value != value.strip() or any(c.isspace() for c in value):
        raise SliceContractError('unsupported_restaurant_url')
    try:
        parts = urlsplit(value)
        valid = (parts.scheme == 'https' and parts.hostname in ('slicelife.com', 'www.slicelife.com')
                 and not parts.username and not parts.password and parts.port in (None, 443)
                 and re.fullmatch('/restaurants/' + WEB_SLUG + '/menu/?', parts.path))
    except ValueError:
        valid = False
    if not valid:
        raise SliceContractError('unsupported_restaurant_url')
    if any(k == 'preview_v2' for k, _ in parse_qsl(parts.query, keep_blank_values=True)):
        raise SliceContractError('unsupported_source_schema', 'preview_v2')
    return urlunsplit(('https', 'slicelife.com', parts.path.rstrip('/'), '', ''))


def web_slug(value):
    return canonical_url(value).removeprefix('https://slicelife.com/restaurants/').removesuffix('/menu')


def validate_identity(identity, requested_url, *, expected_shop_id=None):
    """Validate a normalized identity; parsers must also cross-check raw sources."""
    if not isinstance(identity, dict):
        raise SliceContractError('invalid_identity')
    ident = stable_id(identity.get('shop_id'))
    if (identity.get('web_slug') != web_slug(requested_url)
            or canonical_url(identity.get('source_url')) != canonical_url(requested_url)
            or expected_shop_id is not None and ident != stable_id(expected_shop_id)):
        raise SliceContractError('identity_mismatch')
    for key in ('name', 'street_address', 'city', 'state', 'postal_code'):
        _text(identity.get(key), 'invalid_identity')
    state, _, postal_code, _ = identity['web_slug'].split('/')
    if identity['state'].casefold() != state or identity['postal_code'] != postal_code:
        raise SliceContractError('identity_mismatch')
    return identity


def validate_context(context):
    """Validate scope only. A valid descriptor is not verified fulfillment."""
    if not isinstance(context, dict) or set(context) != CONTEXT_FIELDS:
        raise SliceContractError('invalid_context')
    require_supported(order_mode=context['order_mode'], source_schema=context['source_schema'])
    stable_id(context['shop_id'])
    if not isinstance(context['web_slug'], str) or not re.fullmatch(WEB_SLUG, context['web_slug']):
        raise SliceContractError('invalid_context')
    # "active" is an adapter-local scope label, never an invented source menu ID.
    if context['menu_key'] != 'active':
        raise SliceContractError('unsupported_menu_scope')
    if context['schedule'] != {'kind': 'asap'}:
        raise SliceContractError('unsupported_schedule')
    try:
        ZoneInfo(context['timezone'])
        if date.fromisoformat(context['capture_date']).isoformat() != context['capture_date']:
            raise ValueError('non-canonical date')
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        raise SliceContractError('invalid_context') from None
    return context


def verify_fulfillment(context, before, after):
    """Check observations bracketing catalog/options; raw proofs are still required.

    Observation shape is a contract for the future native-context reader. The
    checked-in probe has no committed pickup observation and must fail here.
    """
    validate_context(context)
    moments = []
    for observation in (before, after):
        if (not isinstance(observation, dict) or observation.get('confirmed') is not True
                or observation.get('initial_state') is not False
                or observation.get('selected_mode') != 'pickup'
                or observation.get('context') != context):
            raise SliceContractError('unverified_fulfillment')
        try:
            instant = datetime.fromisoformat(observation['observed_at'])
            if instant.utcoffset() is None:
                raise ValueError('missing offset')
        except (ValueError, TypeError, KeyError):
            raise SliceContractError('unverified_fulfillment') from None
        if instant.astimezone(ZoneInfo(context['timezone'])).date().isoformat() != context['capture_date']:
            raise SliceContractError('fulfillment_context_changed')
        moments.append(instant)
    if moments[1] < moments[0]:
        raise SliceContractError('fulfillment_context_changed')
    return context


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def context_key(context):
    return _digest(validate_context(context))


def _priced_row(row, id_field):
    if not isinstance(row, dict):
        raise SliceContractError('invalid_product')
    stable_id(row.get(id_field))
    _text(row.get('name'), 'invalid_product')
    if type(row.get('price_cents')) is not int or row['price_cents'] < 0:
        raise SliceContractError('invalid_price')
    if row.get('stock_status') not in ('unknown', 'available', 'out_of_stock'):
        raise SliceContractError('invalid_product')
    return {k: row[k] for k in (id_field, 'name', 'price_cents', 'stock_status')}


def detail_task(product, context):
    """One product/all variants, independent of profile, proxy and run ID.

    A successful task requires exact requested variant coverage. The parser and
    receipt reader will enforce payload linkage, rules and price semantics.
    """
    scope_key = context_key(context)
    signature = _priced_row(product, 'item_id')
    if not isinstance(product.get('description'), str) or not isinstance(product.get('variants'), list) or not product['variants']:
        raise SliceContractError('invalid_product')
    variants = [_priced_row(v, 'variant_id') for v in product['variants']]
    ids = [v['variant_id'] for v in variants]
    if len(ids) != len(set(ids)):
        raise SliceContractError('duplicate_variant')
    signature.update(description=product['description'], variants=sorted(variants, key=lambda v: v['variant_id']))
    fingerprint = _digest(signature)
    return {'key': f"{context['shop_id']}:{product['item_id']}:{_digest([scope_key, fingerprint])}",
            'shop_id': context['shop_id'], 'product_id': product['item_id'], 'variant_ids': sorted(ids),
            'context_key': scope_key, 'product_fingerprint': fingerprint}


def require_task_coverage(task, *, shop_id, product_id, variant_ids):
    """An options receipt cannot succeed after returning only some sizes.

    This is the ID boundary only; option/price/schema validation is separate.
    """
    if stable_id(shop_id) != task['shop_id'] or stable_id(product_id) != task['product_id']:
        raise SliceContractError('identity_mismatch')
    if not isinstance(variant_ids, (list, tuple)):
        raise SliceContractError('incomplete_variant_coverage')
    returned = [stable_id(value) for value in variant_ids]
    if len(returned) != len(set(returned)) or set(returned) != set(task['variant_ids']):
        raise SliceContractError('incomplete_variant_coverage')


def completion_summary(inventory_keys, selected_keys, successful_keys, deferred_keys=(), *, inventory_validated):
    """Describe validated facts using shared queue semantics, not saved flags.

    Success keys must already have passed source/context/hash/age validation.
    Hidden products and promotional duplicates are excluded from active inventory.
    Restaurant-wide/all-daypart completion is not supported by this contract.
    """
    collections = (inventory_keys, selected_keys, successful_keys, deferred_keys)
    for values in collections:
        if (not isinstance(values, (list, tuple, set))
                or any(not isinstance(v, str) or not v for v in values)
                or len(values) != len(set(values))):
            raise SliceContractError('invalid_task_keys')
    if type(inventory_validated) is not bool or not set(deferred_keys) <= set(selected_keys):
        raise SliceContractError('invalid_completion_input')
    menu = capture_progress(inventory_keys, successful_keys)
    batch = resume_batch(selected_keys, inventory_keys, successful_keys, deferred_keys)
    active = set(batch['selected_keys']) - set(batch['deferred_keys'])
    menu_complete = inventory_validated and menu['complete']
    return {'scope': 'active_menu', 'inventory_validated': inventory_validated,
            'inventory_products': len(inventory_keys), 'successful_products': menu['successful'],
            'pending_products': menu['pending'], 'selected_products': len(selected_keys),
            'deferred_products': batch['deferred_items'],
            'batch_complete': inventory_validated and bool(active) and not batch['pending_keys'],
            'menu_complete': menu_complete, 'restaurant_complete': False,
            'complete': menu_complete}
