"""Offline Square Online v28 extraction. No network, browser or storage I/O.

Parsed source facts are not authenticated pickup captures or freshness proofs.
Readers must bind these bodies to actual requests and fulfillment observations.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bs4 import BeautifulSoup

from square_contract import (CAPTURE_SCHEMA_VERSION, SOURCE_SCHEMA, IDENTITY_KEYS,
                             REQUIRED_RELATIONS, SquareContractError, context_key,
                             native_id, require_supported, validate_context,
                             validate_identity, _ready_at)


CURRENT_PARSER_REVISION = 3


class SquareDataError(SquareContractError):
    """Stable error codes; never embed source bodies or credentials in errors."""


def _pairs(rows):
    value = {}
    for key, item in rows:
        if key in value:
            raise ValueError('duplicate JSON key')
        value[key] = item
    return value


def _constant(_):
    raise ValueError('non-finite JSON')


def decode_source(payload):
    try:
        value = (json.loads(payload, object_pairs_hook=_pairs, parse_constant=_constant)
                 if isinstance(payload, (str, bytes)) else deepcopy(payload))
        json.dumps(value, allow_nan=False)
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise SquareDataError('malformed_json') from None
    return value


def _fields(row, required, allowed=None):
    if not isinstance(row, dict) or not set(required) <= row.keys():
        raise SquareDataError('missing_source_fields')
    if allowed is not None and row.keys() - set(allowed):
        raise SquareDataError('unsupported_source_fields')


def _list(value):
    if not isinstance(value, list):
        raise SquareDataError('invalid_source_list')
    return value


def _text(value, *, empty=False):
    if not isinstance(value, str) or not empty and not value.strip():
        raise SquareDataError('invalid_source_text')
    return value


def _flag(value):
    if type(value) is not bool:
        raise SquareDataError('invalid_source_flag')
    return value


def _integer(value, *, minimum=0):
    if type(value) is not int or value < minimum:
        raise SquareDataError('invalid_source_integer')
    return value


def cents(value):
    """Convert source decimal dollars exactly; never silently round charges."""
    if type(value) not in (int, float):
        raise SquareDataError('invalid_price')
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise ValueError('invalid amount')
        numerator, denominator = amount.as_integer_ratio()
        result, remainder = divmod(numerator * 100, denominator)
        if remainder:
            raise ValueError('fractional cent')
        return result
    except (ValueError, InvalidOperation, OverflowError):
        raise SquareDataError('invalid_price') from None


def _index(rows, key='id'):
    result = {}
    for row in _list(rows):
        if not isinstance(row, dict):
            raise SquareDataError('invalid_source_row')
        ident = native_id(row.get(key))
        if ident in result:
            raise SquareDataError('duplicate_source_id')
        result[ident] = row
    return result


def _envelope(payload):
    source = decode_source(payload)
    _fields(source, {'data'}, {'data', 'meta'})
    _list(source['data'])
    return source


def _pagination(meta, count):
    _fields(meta, {'pagination'})
    value = meta['pagination']
    fields = {'total', 'count', 'per_page', 'current_page', 'total_pages'}
    _fields(value, fields, fields | {'links'})
    for key in fields:
        _integer(value[key], minimum=0 if key in ('total', 'count') else 1)
    total, per_page, page = value['total'], value['per_page'], value['current_page']
    pages = max(1, (total + per_page - 1) // per_page)
    expected = max(0, min(per_page, total - (page - 1) * per_page))
    if value['count'] != count or value['total_pages'] != pages or page > pages or count != expected:
        raise SquareDataError('inconsistent_pagination')
    return {key: value[key] for key in sorted(fields)}


def _relation(value):
    _fields(value, {'data'}, {'data', 'meta'})
    rows = _list(value['data'])
    if 'meta' in value:
        page = _pagination(value['meta'], len(rows))
        if page['current_page'] != 1 or page['total_pages'] != 1 or page['total'] != len(rows):
            raise SquareDataError('incomplete_relation')
    return rows


def _bound_context(context, ready_at):
    validate_context(context)
    _ready_at(context, ready_at)
    return {'context_key': context_key(context), 'effective_ready_at': ready_at}


_DAYS = {'SUN', 'MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT'}


def _clock(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d', value):
        raise SquareDataError('unsupported_schedule_clock')


def _hours(value):
    if not isinstance(value, dict) or set(value) != _DAYS:
        raise SquareDataError('unsupported_weekly_hours')
    for intervals in value.values():
        for interval in _list(intervals):
            _fields(interval, {'open', 'close'}, {'open', 'close'})
            _clock(interval['open'])
            _clock(interval['close'])
    return deepcopy(value)


def _next_period(value):
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() - _DAYS:
        raise SquareDataError('unsupported_next_period')
    for interval in value.values():
        _fields(interval, {'open', 'close', 'is_today'}, {'open', 'close', 'is_today'})
        _clock(interval['open'])
        _clock(interval['close'])
        _flag(interval['is_today'])
    return deepcopy(value)


def parse_location_settings(payload, identity, *, requested_url=None):
    """Validate the selected location and retain its declared fulfillment rules."""
    require_supported()
    source = _envelope(payload)
    locations = _index(source['data'])
    if 'meta' in source and source['meta']:
        _pagination(source['meta'], len(locations))
    selected = locations.get(identity.get('location_id'))
    if selected is None:
        raise SquareDataError('location_not_returned')
    _fields(selected, {'id', 'square_id', 'weebly_id', 'owner_id', 'site_id', 'display_name',
                       'address', 'pickup_timezone', 'pickup_enabled', 'delivery_enabled',
                       'pickup_hours', 'delivery_hours', 'square_business_hours', 'order_prep_time',
                       'schedule_pickup_enabled', 'schedule_pickup_max_days',
                       'schedule_delivery_enabled', 'schedule_delivery_max_days',
                       'pickup_settings', 'delivery_settings'})
    alias = native_id(selected['weebly_id'])
    validate_identity(identity, requested_url or identity['source_url'], location_aliases={alias: selected['id']})
    if (selected['square_id'] != identity['location_id'] or selected['owner_id'] != identity['owner_id']
            or selected['site_id'] != identity['catalog_site_id']):
        raise SquareDataError('identity_mismatch')
    address = selected['address']
    _fields(address, {'data'})
    _fields(address['data'], {'street', 'city', 'region_code', 'postal_code'})
    for source_key, target in [('street', 'street_address'), ('city', 'city'),
                               ('region_code', 'state'), ('postal_code', 'postal_code')]:
        if _text(address['data'][source_key]) != identity[target]:
            raise SquareDataError('address_mismatch')
    zone = _text(selected['pickup_timezone'])
    try:
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError):
        raise SquareDataError('invalid_timezone') from None
    business = decode_source(selected['square_business_hours'])
    if business==[]:business=None  # Observed absence; pickup hours remain a separate declaration.
    else:
        _fields(business, {'periods', 'timezone'}, {'periods', 'timezone'})
        try:
            ZoneInfo(_text(business['timezone']))
        except (ValueError, ZoneInfoNotFoundError):
            raise SquareDataError('invalid_timezone') from None
    for period in _list(business['periods']) if business is not None else []:
        _fields(period, {'day_of_week', 'start_local_time', 'end_local_time'},
                {'day_of_week', 'start_local_time', 'end_local_time'})
        if period['day_of_week'] not in _DAYS:
            raise SquareDataError('unsupported_weekly_hours')
        _clock(period['start_local_time'])
        _clock(period['end_local_time'])
    for key in ('pickup_settings', 'delivery_settings'):
        if not isinstance(selected[key], dict):
            raise SquareDataError('unsupported_location_settings')
    return {'location_id': selected['id'], 'location_aliases': {alias: selected['id']},
            'name': _text(selected['display_name']), 'timezone': zone,
            'pickup_enabled': _flag(selected['pickup_enabled']),
            'delivery_enabled': _flag(selected['delivery_enabled']),
            'declared_hours': {'pickup': _hours(selected['pickup_hours']),
                               'delivery': _hours(selected['delivery_hours']), 'business': business},
            'scheduling': {key: (_flag(selected[key]) if key.endswith('_enabled') else _integer(selected[key]))
                           for key in ('schedule_pickup_enabled', 'schedule_pickup_max_days',
                                       'schedule_delivery_enabled', 'schedule_delivery_max_days', 'order_prep_time')},
            'source_settings': {key: deepcopy(selected[key]) for key in ('pickup_settings', 'delivery_settings')},
            'order_mode_verified': False}


def parse_categories(payload, context, *, effective_ready_at):
    binding = _bound_context(context, effective_ready_at)
    source = _envelope(payload)
    if not source['data']:
        raise SquareDataError('empty_categories')
    sections, aliases, seen = [], {}, set()

    def visit(row, parent=None, inherited_hidden=False, depth=0, root_id=None):
        _fields(row, {'id', 'site_category_id', 'name', 'parent', 'depth', 'children',
                      'root_parent_category_id', 'published', 'unpublished_ancestor',
                      'hide_from_parent', 'category_type', 'preferred_order_product_ids', 'availability'})
        ident, alias = native_id(row['id']), native_id(row['site_category_id'])
        root_id = root_id or ident
        if ident in seen:
            raise SquareDataError('duplicate_category_id')
        seen.add(ident)
        if (row['parent'] != (parent or '') or type(row['depth']) is not int or row['depth'] != depth
                or row['root_parent_category_id'] != root_id):
            raise SquareDataError('broken_category_hierarchy')
        if row['category_type'] not in ('MENU_CATEGORY', 'REGULAR_CATEGORY'):
            raise SquareDataError('unsupported_category_type')
        ancestor = row['unpublished_ancestor']
        if ancestor is not None:
            _flag(ancestor)
        hidden = inherited_hidden or not _flag(row['published']) or ancestor is True
        for key in (ident, alias):
            if key in aliases and aliases[key] != ident:
                raise SquareDataError('ambiguous_category_alias')
            aliases[key] = ident
        _fields(row['availability'], {'pickup'})
        a = row['availability']['pickup']
        fields = {'hours', 'root_hours', 'should_display_now', 'is_custom_times', 'next_available_period'}
        _fields(a, fields, fields)
        direct, root = _hours(a['hours']), _hours(a['root_hours'])
        custom = _flag(a['is_custom_times'])
        effective = direct if any(direct.values()) else root if any(root.values()) else None
        basis = 'direct' if any(direct.values()) else 'root' if any(root.values()) else 'unspecified'
        preferred = list(_index([{'id': ident} for ident in _list(row['preferred_order_product_ids'])]))
        sections.append({'section_id': ident, 'source_section_id': alias, 'name': _text(row['name']),
                         'parent_id': parent, 'root_parent_id': native_id(row['root_parent_category_id']),
                         'category_type': row['category_type'], 'hidden': hidden,
                         'published': row['published'], 'unpublished_ancestor': ancestor,
                         'hide_from_parent': _flag(row['hide_from_parent']),
                         'declared_hours': {'direct': direct, 'root': root, 'is_custom_times': custom,
                                            'effective': effective, 'basis': basis},
                         'contextual_availability': {**binding, 'should_display_now': _flag(a['should_display_now']),
                                                     'next_available_period': _next_period(a['next_available_period'])},
                         'source_counts': {k: deepcopy(row[k]) for k in ('product_count', 'product_counts') if k in row},
                         'preferred_item_ids': preferred, 'item_ids': [], 'rendered_visibility': 'unknown'})
        for child in _list(row['children']):
            visit(child, ident, hidden, depth + 1, root_id)

    for row in source['data']:
        visit(row)
    return {**binding, 'context': deepcopy(context), 'sections': sections, 'aliases': aliases}


def _owner(row, identity):
    for source, expected in [('owner_id', 'owner_id'), ('site_id', 'catalog_site_id')]:
        if row.get(source) != identity[expected]:
            raise SquareDataError('identity_mismatch')


def _same_id(row):
    ident = native_id(row.get('id'))
    if row.get('square_id') != ident:
        raise SquareDataError('native_id_mismatch')
    return ident


def _methods(value):
    _fields(value, {'methods', 'methods_at_any_location'}, {'methods', 'methods_at_any_location'})
    modes = {'shipping', 'pickup', 'delivery', 'dine_in', 'manual', 'download'}
    for flags in value.values():
        _fields(flags, modes, modes)
        for flag in flags.values():
            _flag(flag)
    return deepcopy(value)


_SKU_KEYS = set('id owner_id merchant_id site_id channel_id site_product_id site_product_sku_id product_square_id square_id name sku product_type price fulfillment fulfillable display_order measurement_unit_abbreviation measurement_unit_precision has_buyer_controlled_price inventory_tracking_enabled sold_out inventory total_inventory option_choices image images stockable sellable created_date updated_date'.split())
_PRODUCT_KEYS = set('id owner_id merchant_id site_id channel_id site_product_id square_id visibility visibility_tl name short_description popularity_score cross_sell_product_ids variation_type product_type product_type_details taxable required_feature_to_sell min_prep_time min_prep_time_duration_iso8601 advanced_notice_duration measurement_unit_abbreviation measurement_unit_precision has_multiple_measurement_units is_alcoholic per_order_max allow_order_item_quantities badges only_subscribable fulfillable site_link absolute_site_link permalink seo_product_image_id seo_page_description seo_page_title og_title og_description avg_rating avg_rating_all inventory price on_sale combo_type_details updated_date created_date indexed_date preordering fulfillment_availability thumbnail placeholder_image categoryIds options images media_files modifiers skus category categories discounts subscriptions'.split())


def _sku(row, product, identity, definitions):
    required = {'id', 'square_id', 'owner_id', 'site_id', 'merchant_id', 'site_product_id',
                'site_product_sku_id', 'product_square_id', 'name', 'price', 'option_choices',
                'fulfillment', 'fulfillable', 'inventory_tracking_enabled', 'sold_out',
                'sellable', 'stockable', 'has_buyer_controlled_price', 'inventory', 'total_inventory'}
    _fields(row, required, _SKU_KEYS)
    ident = _same_id(row)
    _owner(row, identity)
    if (row['merchant_id'] != identity['merchant_id'] or row['product_square_id'] != product['id']
            or row['site_product_id'] != product['site_product_id'] or row['site_product_sku_id'] != ident):
        raise SquareDataError('sku_parent_mismatch')
    if _flag(row['has_buyer_controlled_price']):
        raise SquareDataError('unsupported_buyer_controlled_price')
    if row.get('measurement_unit_abbreviation') is not None or row.get('measurement_unit_precision') is not None:
        raise SquareDataError('unsupported_measurement_pricing')
    p = row['price']
    price_fields = {name + suffix for name in ('current', 'regular', 'sale', 'high')
                    for suffix in ('', '_formatted', '_subunits')}
    _fields(p, {'current', 'current_subunits'}, price_fields)
    amount = _integer(p['current_subunits'])
    if cents(p['current']) != amount:
        raise SquareDataError('price_unit_mismatch')
    for field in ('regular', 'sale', 'high'):
        if field in p and p[field] is not None:
            if cents(p[field]) != _integer(p.get(field + '_subunits')):
                raise SquareDataError('price_unit_mismatch')
    links = []
    used_options = set()
    for choice in _index(_relation(row['option_choices'])).values():
        choice_fields = set('id square_id option_set_id option_set_square_id choice name color ordinal created_at updated_at'.split())
        _fields(choice, choice_fields, choice_fields)
        option = native_id(choice.get('option_set_square_id'))
        if option not in definitions or choice.get('option_set_id') != option or option in used_options:
            raise SquareDataError('broken_variant_option_reference')
        used_options.add(option)
        definition = definitions[option]
        if choice.get('name') != definition['name'] or choice.get('choice') not in definition['choice_order']:
            raise SquareDataError('broken_variant_option_reference')
        links.append({'choice_id': _same_id(choice), 'option_id': option,
                      'name': _text(choice['choice']), 'ordinal': _integer(choice.get('ordinal')),
                      'color': _text(choice['color'], empty=True)})
    unresolved = sorted({key for key, d in definitions.items() if d['required']} - used_options)
    source_flags = {k: _flag(row[k]) for k in ('fulfillable', 'inventory_tracking_enabled', 'sold_out', 'sellable', 'stockable')}
    return {'variant_id': ident, 'name': _text(row['name'], empty=True), 'price_cents': amount,
            'price_basis': 'absolute_item_price', 'source_price': deepcopy(p), 'option_choices': links,
            'unresolved_option_ids': unresolved,
            'stock_status': 'out_of_stock' if source_flags['sold_out'] else 'available',
            'source_availability': {**source_flags, 'fulfillment': _methods(row['fulfillment']),
                                    'inventory': deepcopy(row['inventory']), 'total_inventory': row['total_inventory']}}


_GROUP_KEYS = set('id square_id owner_id site_id site_product_id site_product_modifier_id site_modifier_set_id modifier_set_id name type display_order modifier_set_available_at_all_locations visible_on_invoice choices allow_quantities max_quantity created_at updated_at min_selected max_selected min_selected_modifiers max_selected_modifiers is_conversational hidden_from_customer channel_integrations location_overrides'.split())
_CHOICE_KEYS = set('id square_id owner_id site_id site_product_id site_modifier_set_id site_modifier_set_choice_id site_product_modifier_choice_id modifier_set_choice_id name label price display_name display_order hidden selected_by_default created_at updated_at image sold_out'.split())


def _group(row, product, identity, parser_revision=CURRENT_PARSER_REVISION):
    _fields(row, _GROUP_KEYS, _GROUP_KEYS)
    ident = _same_id(row)
    _owner(row, identity)
    if (row['site_product_id'] != product['site_product_id'] or row['site_modifier_set_id'] != ident
            or row['modifier_set_id'] != ident or row['site_product_modifier_id'] != ident):
        raise SquareDataError('modifier_parent_mismatch')
    group_type = row['type']
    quantities = _flag(row['allow_quantities'])
    conversational = _flag(row['is_conversational'])
    if group_type == 'text':
        if parser_revision < 3:
            raise SquareDataError('unsupported_modifier_type')
        if quantities or row['max_quantity'] is not None or conversational or row['location_overrides'] != [] or _list(row['choices']):
            raise SquareDataError('unsupported_modifier_behavior')
        minimum, maximum = _integer(row['min_selected']), _integer(row['max_selected'])
        if maximum and minimum > maximum:
            raise SquareDataError('inconsistent_selection_rules')
        return {'group_key': f"product:{product['id']}/group:{ident}", 'platform_group_id': ident,
                'name': _text(row['name']), 'type': 'text', 'required': minimum > 0,
                'display_order': _integer(row['display_order']),
                'min_choices': 0, 'max_choices': 0, 'max_length': maximum or None,
                'maximum_semantics': 'text_character_limit' if maximum else 'source_zero_sentinel_unresolved',
                'source_rules': {k: _integer(row[k], minimum=-1) for k in ('min_selected', 'max_selected', 'min_selected_modifiers', 'max_selected_modifiers')},
                'hidden': _flag(row['hidden_from_customer']),
                'location_scope': {'available_at_all_locations': _flag(row['modifier_set_available_at_all_locations']),
                                   'overrides': deepcopy(row['location_overrides'])}, 'choices': []}
    if group_type != 'choice':
        raise SquareDataError('unsupported_modifier_type')
    if ((quantities and parser_revision < 2) or row['max_quantity'] is not None
            or (conversational and (parser_revision < 3 or quantities)) or row['location_overrides'] != []):
        raise SquareDataError('unsupported_modifier_behavior')
    minimum, maximum = _integer(row['min_selected']), _integer(row['max_selected'])
    if maximum and minimum > maximum:
        raise SquareDataError('inconsistent_selection_rules')
    if quantities and not maximum:raise SquareDataError('unsupported_modifier_quantity_rules')
    choices = []
    for choice in _index(row['choices']).values():
        _fields(choice, _CHOICE_KEYS, _CHOICE_KEYS)
        choice_id = _same_id(choice)
        _owner(choice, identity)
        if (choice['site_product_id'] != product['site_product_id'] or choice['site_modifier_set_id'] != ident
                or any(choice[k] != choice_id for k in ('site_modifier_set_choice_id', 'site_product_modifier_choice_id', 'modifier_set_choice_id'))):
            raise SquareDataError('modifier_choice_parent_mismatch')
        choices.append({'choice_key': f"product:{product['id']}/group:{ident}/choice:{choice_id}",
                        'platform_choice_id': choice_id, 'name': _text(choice['name']),
                        'label': _text(choice['label'], empty=True),
                        'display_name': _text(choice['display_name'], empty=True), 'price_cents': cents(choice['price']),
                        'price_basis': 'additive_charge', 'source_price_dollars': choice['price'],
                        'selected_by_default': _flag(choice['selected_by_default']),
                        'hidden': _flag(choice['hidden']), 'sold_out': _flag(choice['sold_out']),
                        'display_order': _integer(choice['display_order'])})
    if not choices:
        raise SquareDataError('empty_modifier_group')
    if quantities and any(c['price_cents'] for c in choices):raise SquareDataError('unsupported_paid_modifier_quantities')
    result={'group_key': f"product:{product['id']}/group:{ident}", 'platform_group_id': ident,
            'name': _text(row['name']), 'type': row['type'], 'required': minimum > 0,
            'display_order': _integer(row['display_order']),
            'min_choices': minimum, 'max_choices': maximum or None,
            'maximum_semantics': 'explicit_limit' if maximum else 'source_zero_sentinel_unresolved',
            'source_rules': {k: _integer(row[k], minimum=-1) for k in ('min_selected', 'max_selected', 'min_selected_modifiers', 'max_selected_modifiers')},
            'hidden': _flag(row['hidden_from_customer']),
            'location_scope': {'available_at_all_locations': _flag(row['modifier_set_available_at_all_locations']),
                               'overrides': deepcopy(row['location_overrides'])}, 'choices': choices}
    if conversational:
        result['source_conversational'] = True
    if quantities:
        result.update(min_choices=1 if minimum else 0,max_choices=min(maximum,len(choices)),
            quantity_rules={'model':'option_quantities','minimum_total':minimum,'maximum_total':maximum,
                'maximum_per_option':maximum,'pricing':'zero_charge_choices'})
    return result


def _definitions(payload):
    result = {}
    allowed = set('id square_id name renderer choice_order required max_length sort_order created_at updated_at'.split())
    for row in _index(_relation(payload)).values():
        _fields(row, allowed, allowed)
        ident = _same_id(row)
        if row['renderer'] != 'dropdown' or row['max_length'] is not None:
            raise SquareDataError('unsupported_variant_option')
        labels = [_text(x) for x in _list(row['choice_order'])]
        if not labels or len(labels) != len(set(labels)):
            raise SquareDataError('invalid_variant_option_choices')
        result[ident] = {'option_id': ident, 'name': _text(row['name']), 'renderer': row['renderer'],
                         'required': _flag(row['required']), 'choice_order': labels,
                         'sort_order': _integer(row['sort_order'])}
    return result


def _product(row, identity, categories, parser_revision=CURRENT_PARSER_REVISION):
    required = {'id', 'square_id', 'site_product_id', 'owner_id', 'site_id', 'merchant_id', 'name',
                'short_description', 'product_type', 'variation_type', 'price', 'inventory',
                'categoryIds', 'category', 'categories', 'skus', 'options', 'modifiers',
                'fulfillable', 'preordering', 'combo_type_details', 'fulfillment_availability',
                'subscriptions', 'only_subscribable', 'visibility'}
    _fields(row, required, _PRODUCT_KEYS)
    ident = _same_id(row)
    _owner(row, identity)
    native_id(row['site_product_id'])
    if row['merchant_id'] != identity['merchant_id']:
        raise SquareDataError('identity_mismatch')
    if row['product_type'] not in ('physical', 'food') or row['variation_type'] not in ('2', '3'):
        raise SquareDataError('unsupported_product_type')
    if (_flag(row.get('has_multiple_measurement_units'))
            or row.get('measurement_unit_abbreviation') is not None
            or row.get('measurement_unit_precision') is not None):
        raise SquareDataError('unsupported_measurement_pricing')
    subscriptions = row['subscriptions']
    _fields(subscriptions, {'data', 'meta'}, {'data', 'meta'})
    _fields(subscriptions['meta'], {'editable', 'only_subscribable'}, {'editable', 'only_subscribable'})
    _flag(subscriptions['meta']['editable'])
    if (row['only_subscribable'] is not False or _list(subscriptions['data'])
            or subscriptions['meta']['only_subscribable'] is not False
            or row['combo_type_details'] != {'slots': []}):
        raise SquareDataError('unsupported_product_pricing')
    preorder = row['preordering']
    if (not isinstance(preorder, dict) or 'pickup' not in preorder
            or preorder['pickup'] is not None and preorder['pickup'] is not False):
        raise SquareDataError('unsupported_preorder')
    if row['visibility'] not in ('visible', 'hidden', 'unavailable'):
        raise SquareDataError('unsupported_visibility')
    definitions = _definitions(row['options'])
    variants = [_sku(s, row, identity, definitions) for s in _index(_relation(row['skus'])).values()]
    if not variants:
        raise SquareDataError('missing_variants')
    groups = [_group(g, row, identity,parser_revision) for g in _index(_relation(row['modifiers'])).values()]
    choice_links = {}
    for variant in variants:
        for link in variant['option_choices']:
            old = choice_links.setdefault(link['choice_id'], (link['option_id'], link['name']))
            if old != (link['option_id'], link['name']):
                raise SquareDataError('conflicting_variant_option_choice')
    source_price = row['price']
    _fields(source_price, {'low', 'high', 'low_subunits', 'high_subunits'})
    low, high = _integer(source_price['low_subunits']), _integer(source_price['high_subunits'])
    if cents(source_price['low']) != low or cents(source_price['high']) != high:
        raise SquareDataError('price_unit_mismatch')
    prices = [s['price_cents'] for s in variants]
    if min(prices) != low or max(prices) != high:
        raise SquareDataError('incomplete_variant_price_range')
    memberships = list(_index([{'id': x} for x in _list(row['categoryIds'])]))
    known, unresolved = set(), set()
    for category_id in memberships:
        if category_id in categories['aliases']:
            known.add(categories['aliases'][category_id])
        else:
            unresolved.add(category_id)
    section_map = {s['section_id']: s for s in categories['sections']}
    references = _relation(row['categories'])
    for related in _index(references, 'site_category_id').values():
        alias = native_id(related.get('site_category_id'))
        if alias not in memberships:
            raise SquareDataError('broken_category_membership')
        resolved = categories['aliases'].get(alias)
        if resolved and related.get('name') != section_map[resolved]['name']:
            raise SquareDataError('category_name_mismatch')
    _fields(row['category'], {'data'}, {'data', 'meta'})
    primary = row['category']['data']
    if primary is not None:
        _fields(primary, {'id', 'site_category_id', 'name'})
        aliases = {primary['id'], primary['site_category_id']}
        if not aliases & set(memberships):
            raise SquareDataError('broken_primary_category')
        resolved = categories['aliases'].get(primary['id'])
        alias_resolved = categories['aliases'].get(primary['site_category_id'])
        if ((resolved is not None or alias_resolved is not None) and resolved != alias_resolved
                or resolved is not None and primary['name'] != section_map[resolved]['name']):
            raise SquareDataError('broken_primary_category')
    description = _text(row['short_description'], empty=True)
    inventory = row['inventory']
    _fields(inventory, {'enabled', 'all_variations_sold_out', 'some_variations_sold_out', 'total'})
    for flag in ('enabled', 'all_variations_sold_out', 'some_variations_sold_out'):
        _flag(inventory[flag])
    unresolved_options = [{'variant_id': v['variant_id'], 'option_ids': v['unresolved_option_ids']}
                          for v in variants if v['unresolved_option_ids']]
    ambiguities=[]
    if parser_revision>=2 and definitions:
        selections={}
        for variant in variants:
            if variant['unresolved_option_ids']:continue
            signature=tuple(sorted((c['option_id'],c['choice_id']) for c in variant['option_choices']))
            selections.setdefault(signature,[]).append(variant)
        for signature,matches in selections.items():
            if len(matches)>1:
                ambiguities.append({'option_selection':[{'option_id':o,'choice_id':c} for o,c in signature],
                    'variant_ids':sorted(v['variant_id'] for v in matches),'prices_cents':sorted({v['price_cents'] for v in matches})})
    result={'item_id': ident, 'source_product_id': row['site_product_id'], 'name': _text(row['name']),
            'description': BeautifulSoup(description, 'html.parser').get_text(' ', strip=True),
            'source_description': description, 'price_cents': low, 'price_range_cents': {'low': low, 'high': high},
            'price_basis': 'minimum_absolute_variant_price', 'section_ids': sorted(known),
            'sections': [{'id': key, 'name': section_map[key]['name']} for key in sorted(known)],
            'source_category_ids': memberships, 'unresolved_category_ids': sorted(unresolved),
            'source_category_references': [{k: deepcopy(r[k]) for k in ('site_category_id', 'name', 'ancestor_site_category_ids') if k in r} for r in references],
            'source_primary_category': ({k: deepcopy(primary[k]) for k in ('id', 'site_category_id', 'name')} if primary else None),
            'source_visibility': row['visibility'], 'rendered_visibility': 'unknown',
            'source_availability': {'fulfillable': _flag(row['fulfillable']), 'inventory': deepcopy(inventory),
                                    'preordering': deepcopy(preorder), 'fulfillment_availability': deepcopy(row['fulfillment_availability'])},
            'source_metadata': {k: deepcopy(row[k]) for k in ('product_type', 'product_type_details', 'variation_type',
                                'allow_order_item_quantities', 'per_order_max', 'cross_sell_product_ids', 'badges', 'discounts') if k in row},
            'variants': variants, 'variant_options': list(definitions.values()), 'option_groups': groups,
            'option_capture_status': ('partial' if unresolved_options or ambiguities else
                                      'success' if groups or definitions or len(variants) > 1 else 'confirmed_optionless'),
            'options_captured': not (unresolved_options or ambiguities), 'unresolved_variant_option_refs': unresolved_options,
            'contextual_availability': None,
            'relation_pagination': {key: 'validated_single_page' if 'meta' in row[key] else 'not_declared'
                                    for key in REQUIRED_RELATIONS}}
    if ambiguities:result['variant_selection_ambiguities']=ambiguities
    if parser_revision>=2:
        minutes=row.get('min_prep_time')
        if minutes is not None:_integer(minutes)
        for key in ('min_prep_time_duration_iso8601','advanced_notice_duration'):
            if row.get(key) is not None:_text(row[key],empty=True)
        if any(row.get(k) for k in ('min_prep_time','min_prep_time_duration_iso8601','advanced_notice_duration')):
            result['source_preparation']={'minimum_minutes':minutes,'duration_iso8601':row.get('min_prep_time_duration_iso8601'),
                'advanced_notice_duration':row.get('advanced_notice_duration')}
    return result


def parse_products(payload, identity, categories,*,parser_revision=CURRENT_PARSER_REVISION):
    """Parse one expanded page, including all returned SKU/modifier relations."""
    validate_identity(identity, identity['source_url'])
    if type(parser_revision) is not int or parser_revision not in (1,2,3):raise SquareDataError('unsupported_parser_revision')
    if any(identity[k] != categories['context'][k] for k in IDENTITY_KEYS):
        raise SquareDataError('identity_mismatch')
    source = _envelope(payload)
    pagination = _pagination(source.get('meta'), len(source['data']))
    if not source['data']:
        raise SquareDataError('empty_catalog')
    products = [_product(row, identity, categories,parser_revision) for row in _index(source['data']).values()]
    sku_ids = [v['variant_id'] for p in products for v in p['variants']]
    if len(sku_ids) != len(set(sku_ids)):
        raise SquareDataError('duplicate_sku_id')
    return {'pagination': pagination, 'result': products, 'context_key': categories['context_key'],
            'effective_ready_at': categories['effective_ready_at']}


def parse_item_availability(payload, context, *, effective_ready_at, product_ids):
    binding = _bound_context(context, effective_ready_at)
    expected = set(_index([{'id': key} for key in _list(product_ids)]))
    if not expected:
        raise SquareDataError('empty_availability_batch')
    source = _envelope(payload)
    rows = _index(source['data'], 'square_item_id')
    if set(rows) != expected:
        raise SquareDataError('incomplete_availability_coverage')
    result = {}
    for ident, row in rows.items():
        _fields(row, {'square_item_id', 'availability'}, {'square_item_id', 'availability'})
        _fields(row['availability'], {'pickup'})
        pickup = row['availability']['pickup']
        fields = {'available', 'reasons', 'is_time_based', 'next_available_period'}
        _fields(pickup, fields, fields)
        for reason in _list(pickup['reasons']):
            _fields(reason, {'code'})
            _text(reason['code'])
        result[ident] = {**binding, 'order_mode': 'pickup', 'available': _flag(pickup['available']),
                         'is_time_based': _flag(pickup['is_time_based']), 'reasons': deepcopy(pickup['reasons']),
                         'next_available_period': _next_period(pickup['next_available_period'])}
    return {**binding, 'items': result}


def assemble_catalog(pages, identity, categories, *, availability_batches=(), location_settings=None):
    """Combine parsed pages without inventing missing products or availability.

    Partial page sets remain useful partial inventories. Source consistency is
    separate from authenticated worker/fleet completion, which stays false here.
    """
    validate_identity(identity, identity['source_url'])
    if any(identity[k] != categories['context'][k] for k in IDENTITY_KEYS):
        raise SquareDataError('identity_mismatch')
    if not isinstance(pages, (list, tuple)) or not pages:
        raise SquareDataError('empty_catalog')
    binding = {k: categories[k] for k in ('context_key', 'effective_ready_at')}
    result, page_ids, product_ids, sku_ids = [], set(), set(), set()
    plan = None
    for page in pages:
        if any(page[k] != v for k, v in binding.items()):
            raise SquareDataError('mixed_capture_contexts')
        p = page['pagination']
        signature = (p['total'], p['per_page'], p['total_pages'])
        if plan is not None and signature != plan or p['current_page'] in page_ids:
            raise SquareDataError('mixed_or_duplicate_pages')
        plan = signature
        page_ids.add(p['current_page'])
        for product in page['result']:
            if product['item_id'] in product_ids:
                raise SquareDataError('overlapping_product_pages')
            product_ids.add(product['item_id'])
            for variant in product['variants']:
                if variant['variant_id'] in sku_ids:
                    raise SquareDataError('duplicate_sku_id')
                sku_ids.add(variant['variant_id'])
            result.append(deepcopy(product))
    availability = {}
    for batch in availability_batches:
        if any(batch[k] != v for k, v in binding.items()):
            raise SquareDataError('mixed_capture_contexts')
        if availability.keys() & batch['items'].keys() or not batch['items'].keys() <= product_ids:
            raise SquareDataError('overlapping_or_unknown_availability')
        availability.update(deepcopy(batch['items']))
    warnings = []
    for product in result:
        product['contextual_availability'] = availability.get(product['item_id'])
        if product['unresolved_category_ids']:
            warnings.append({'code': 'category_references_outside_returned_tree', 'item_id': product['item_id'],
                             'category_ids': product['unresolved_category_ids']})
        if product['unresolved_variant_option_refs']:
            warnings.append({'code': 'missing_variant_option_links', 'item_id': product['item_id'],
                             'variants': product['unresolved_variant_option_refs']})
        if product.get('variant_selection_ambiguities'):
            warnings.append({'code':'ambiguous_variant_selection','item_id':product['item_id'],
                             'selections':product['variant_selection_ambiguities']})
    sections = deepcopy(categories['sections'])
    product_aliases = {}
    for product in result:
        for alias in (product['item_id'], product['source_product_id']):
            if alias in product_aliases and product_aliases[alias] != product['item_id']:
                raise SquareDataError('ambiguous_product_alias')
            product_aliases[alias] = product['item_id']
    for section in sections:
        members = [p['item_id'] for p in result if section['section_id'] in p['section_ids']]
        source_preferred = section['preferred_item_ids']
        preferred = list(dict.fromkeys(product_aliases[k] for k in source_preferred if k in product_aliases))
        section['source_preferred_item_ids'] = source_preferred
        section['preferred_item_ids'] = preferred
        section['item_ids'] = [key for key in preferred if key in members] + [key for key in members if key not in preferred]
        section['unresolved_preferred_item_ids'] = sorted(set(source_preferred) - product_aliases.keys())
        section['preferred_ids_outside_membership'] = sorted(set(preferred) - set(members))
    if location_settings is not None:
        if (location_settings['location_id'] != identity['location_id']
                or location_settings['timezone'] != categories['context']['timezone']):
            raise SquareDataError('location_context_mismatch')
    if set(availability) != product_ids:
        warnings.append({'code': 'incomplete_contextual_availability', 'missing_item_ids': sorted(product_ids - availability.keys())})
    total, _, total_pages = plan
    source_complete = page_ids == set(range(1, total_pages + 1)) and len(result) == total
    return {'schema_version': CAPTURE_SCHEMA_VERSION, 'platform': 'square', 'source_schema': SOURCE_SCHEMA,
            'source_url': identity['source_url'], 'restaurant': deepcopy(identity), 'currency': 'USD',
            'requested_order_mode': 'pickup', 'order_mode': None, 'order_mode_verified': False,
            'context': deepcopy(categories['context']), 'effective_ready_at': categories['effective_ready_at'],
            'location_settings': deepcopy(location_settings), 'sections': [s for s in sections if not s['hidden']],
            'hidden_sections': [s for s in sections if s['hidden']], 'result': result, 'warnings': warnings,
            'inventory': {'scope': 'pickup_catalog', 'products': len(result), 'variants': len(sku_ids),
                          'source_total_products': total, 'captured_pages': sorted(page_ids), 'source_total_pages': total_pages,
                          'source_pagination_complete': source_complete,
                          'parsed_details_complete': all(p['options_captured'] for p in result),
                          'availability_complete': set(availability) == product_ids, 'inventory_validated': False},
            'completion': {'batch_complete': False, 'menu_complete': False, 'restaurant_complete': False}, 'complete': False}
