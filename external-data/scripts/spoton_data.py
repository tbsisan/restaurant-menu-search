"""Offline extraction for the observed SpotOn catalog/recursive-detail family.

No browser, network, storage or completion authentication lives here. Parsed
context and coverage are not proof of native fulfillment, freshness or success.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from decimal import Decimal, InvalidOperation
import html
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from spoton_contract import (CAPTURE_SCHEMA_VERSION, SOURCE_SCHEMA, IDENTITY_KEYS,
                             SpotOnContractError, catalog_task, context_key,
                             detail_task, native_id, require_supported, validate_context,
                             validate_identity, validate_request)


class SpotOnDataError(SpotOnContractError):
    """Stable reason/path codes; errors never include complete source bodies."""


def _pairs(rows):
    result = {}
    for key, value in rows:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


def _constant(_):
    raise ValueError('Non-finite JSON')


def decode_source(payload):
    try:
        value = (json.loads(payload, object_pairs_hook=_pairs, parse_constant=_constant)
                 if isinstance(payload, (str, bytes)) else deepcopy(payload))
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, RecursionError, UnicodeError):
        raise SpotOnDataError('malformed_json') from None
    return value


def _fields(row, required, allowed=None):
    if not isinstance(row, dict) or not set(required) <= row.keys():
        raise SpotOnDataError('missing_source_fields')
    if allowed is not None and row.keys() - set(allowed):
        raise SpotOnDataError('unsupported_source_fields')


def _list(value):
    if not isinstance(value, list):
        raise SpotOnDataError('invalid_source_list')
    return value


def _text(value, *, empty=False):
    if not isinstance(value, str) or not empty and not value.strip():
        raise SpotOnDataError('invalid_source_text')
    return value


def _flag(value):
    if type(value) is not bool:
        raise SpotOnDataError('invalid_source_flag')
    return value


def _integer(value):
    if type(value) is not int or value < 0:
        raise SpotOnDataError('invalid_source_integer')
    return value


def cents(value):
    """Source decimal-dollar strings become exact cents; never round charges."""
    if not isinstance(value, str) or not re.fullmatch(r'-?[0-9]+(?:\.[0-9]+)?', value):
        raise SpotOnDataError('invalid_price')
    if value.startswith('-'):
        raise SpotOnDataError('unsupported_negative_price')
    try:
        numerator, denominator = Decimal(value).as_integer_ratio()
        amount, remainder = divmod(numerator * 100, denominator)
        if remainder:
            raise ValueError('Fractional cent')
        return amount
    except (ValueError, InvalidOperation, OverflowError):
        raise SpotOnDataError('invalid_price') from None


def _unique(rows, field):
    result = {}
    for row in _list(rows):
        if not isinstance(row, dict):
            raise SpotOnDataError('invalid_source_row')
        ident = native_id(row.get(field))
        if ident in result:
            raise SpotOnDataError('duplicate_source_id')
        result[ident] = row
    return result


def _instant(value):
    try:
        result = datetime.fromisoformat(value)
        if result.utcoffset() is None:
            raise ValueError('Offset required')
        return result
    except (ValueError, TypeError):
        raise SpotOnDataError('invalid_declared_time') from None


def _zone(value):
    try:
        ZoneInfo(value)
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        raise SpotOnDataError('invalid_source_timezone') from None
    return value


def parse_location_settings(merchant_payload, digital_payload, jsonld_payload, *,
                            source_url, expected_identity=None):
    """Read identity and independent declarations; do not infer orderability.

    Setup payloads may contain payment/telemetry configuration. Only the explicit
    identity/ordering projection below enters normalized output; keep originals
    in private raw evidence rather than echoing unrelated configuration.
    """
    m, digital, ld = map(decode_source, (merchant_payload, digital_payload, jsonld_payload))
    _fields(m, {'id', 'merchantId', 'businessLocation', 'name', 'orgName', 'street1', 'city', 'state', 'zip',
                'locationTimezone', 'hoursOfOperation', 'pickupOrderType', 'orderTypeIds', 'pickupLeadTimeMinutes',
                'maxOrderDaysOut', 'asapOnly', 'isOrderingAvailable'})
    _fields(m['businessLocation'], {'id', 'alias'})
    _fields(digital, {'blid', 'name', 'address', 'timezone', 'schedule', 'firstAvailableReadyAt',
                      'isPickupAvailable', 'pickupMenuId', 'isOpen', 'isScheduledOrderingAvailable', 'maxDaysOut'})
    _fields(ld, {'@type', '@id', 'address'})
    if ld['@type'] != 'Restaurant' or any(value != m['merchantId'] for value in (m['businessLocation']['id'], digital['blid'], ld['@id'])):
        raise SpotOnDataError('identity_mismatch')
    _fields(digital['address'], {'address1', 'city', 'state', 'zip'})
    _fields(ld['address'], {'streetAddress', 'addressLocality', 'addressRegion', 'postalCode', 'addressCountry'})
    for key, dk, lk in [('street1', 'address1', 'streetAddress'), ('city', 'city', 'addressLocality'),
                        ('state', 'state', 'addressRegion'), ('zip', 'zip', 'postalCode')]:
        values = (m[key], digital['address'][dk], ld['address'][lk])
        if len({' '.join(_text(v).split()).casefold() for v in values}) != 1:
            raise SpotOnDataError('identity_address_mismatch')
    name = next((v for v in (ld.get('alternateName'), ld.get('name'), digital['name'], m['name'], m['orgName'])
                 if isinstance(v, str) and v.strip()), None)
    identity = {'source_url': 'https://order.spoton.com/' + _text(m['merchantId']),
                'merchant_id': m['merchantId'], 'location_id': native_id(m['id']),
                'business_alias': m['businessLocation']['alias'], 'name': html.unescape(_text(name)).strip(),
                'street_address': m['street1'], 'city': m['city'], 'state': m['state'],
                'postal_code': m['zip'], 'country_code': ld['address']['addressCountry']}
    validate_identity(identity, source_url, expected_identity=expected_identity)
    pickup = m['pickupOrderType']
    _fields(pickup, {'id', 'code', 'asapOrderDateTime', 'scheduleDates'})
    _fields(m['orderTypeIds'], {'pickup'})
    pickup_id = native_id(pickup['id'])
    if pickup['code'] != 'pickup' or pickup_id != m['orderTypeIds']['pickup'] or pickup_id != digital['pickupMenuId']:
        raise SpotOnDataError('pickup_order_type_mismatch')
    if pickup['asapOrderDateTime'] is not None:
        _instant(pickup['asapOrderDateTime'])
    if pickup['scheduleDates'] is not None:
        for when in _list(pickup['scheduleDates']):
            _instant(when)
    if digital['firstAvailableReadyAt'] is not None:
        _instant(digital['firstAvailableReadyAt'])
    for row in _list(m['hoursOfOperation']):
        _fields(row, {'dayOfWeekFull', 'dayOfWeekShort', 'openTime', 'closeTime'})
        for key in ('dayOfWeekFull', 'dayOfWeekShort', 'openTime', 'closeTime'):
            _text(row[key])
    schedule = digital['schedule']
    _fields(schedule, {'weekly', 'overrides'})
    for row in _list(schedule['weekly']):
        _fields(row, {'dayIndex', 'hours', 'isClosed'}); _text(row['dayIndex']); _flag(row['isClosed'])
        for interval in _list(row['hours']):
            _fields(interval, {'startTime', 'endTime'})
            _text(interval['startTime']); _text(interval['endTime'])
    _list(schedule['overrides'])
    declared = {'merchant': {key: deepcopy(m[key]) for key in ('pickupLeadTimeMinutes', 'maxOrderDaysOut', 'asapOnly', 'isOrderingAvailable')},
                'pickup_type': {key: deepcopy(pickup[key]) for key in ('id', 'code', 'asapOrderDateTime', 'scheduleDates')},
                'digital_ordering': {key: deepcopy(digital[key]) for key in ('firstAvailableReadyAt', 'isPickupAvailable', 'isOpen', 'isScheduledOrderingAvailable', 'maxDaysOut')}}
    for key in ('pickupLeadTimeMinutes', 'maxOrderDaysOut'):
        _integer(m[key])
    for key in ('asapOnly', 'isOrderingAvailable'):
        _flag(m[key])
    for key in ('isPickupAvailable', 'isOpen', 'isScheduledOrderingAvailable'):
        _flag(digital[key])
    _integer(digital['maxDaysOut'])
    return {'restaurant': identity, 'timezone': _zone(m['locationTimezone']), 'pickup_order_type_id': pickup_id,
            'declared_hours': {'business': {'timezone': m['locationTimezone'], 'hours': deepcopy(m['hoursOfOperation'])},
                               'ordering': {'timezone': _zone(digital['timezone']), **deepcopy(schedule)}},
            'declared_ordering': declared, 'unresolved_declarations': ['ordering_overrides_not_interpreted'] if schedule['overrides'] else [],
            'currency': 'USD', 'currency_basis': 'supported_US_storefront_scope_and_native_dollar_prices'}


_ITEM_FIELDS = {'id', 'menuItemLocationId', 'name', 'description', 'imageUrl', 'position', 'isSubItem',
                'price', 'inStock', 'isAvailable', 'useQtyOnHand', 'qtyOnHand', 'modifiers', 'defaultModifiers',
                'subItems', 'notesEnabled', 'imageListViewEnabled', 'modifierInlineMax', 'isAlcohol'}
_GROUP_FIELDS = {'id', 'name', 'isChoiceList', 'groupId', 'position', 'min', 'max', 'modifiers', 'implicitDefaultModOptionText'}
_CHOICE_FIELDS = {'id', 'groupItemId', 'name', 'options', 'choiceOptionId', 'choiceListPrice', 'inStock', 'isAvailable'}
_SUB_FIELDS = {'id', 'groupId', 'name', 'position', 'pricingKind', 'priceLevelId', 'isRollup', 'printInRed', 'min', 'max', 'items'}


def _item_base(row, *, child=False):
    _fields(row, _ITEM_FIELDS, _ITEM_FIELDS)
    if _flag(row['isSubItem']) != child:
        raise SpotOnDataError('invalid_sub_item_role')
    quantity = row['qtyOnHand']
    if not isinstance(quantity, str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', quantity):
        raise SpotOnDataError('invalid_source_quantity')
    return {'item_id': native_id(row['id']), 'item_location_id': native_id(row['menuItemLocationId']),
            'name': _text(row['name']).strip(), 'description': _text(row['description'], empty=True),
            'price_cents': cents(row['price']), 'source_price': row['price'], 'price_kind': 'absolute', 'is_sub_item': child,
            'source_availability': {'in_stock': _flag(row['inStock']), 'is_available': _flag(row['isAvailable']),
                                    'use_quantity_on_hand': _flag(row['useQtyOnHand']), 'quantity_on_hand': quantity},
            'rendered_visibility': 'unknown',
            'source_metadata': {'position': _integer(row['position']), 'image_url': _text(row['imageUrl'], empty=True),
                                'notes_enabled': _flag(row['notesEnabled']), 'image_list_view_enabled': _flag(row['imageListViewEnabled']),
                                'modifier_inline_max': _integer(row['modifierInlineMax']), 'is_alcohol': _flag(row['isAlcohol'])}}


def _bind(identity, context):
    validate_context(context); validate_identity(identity, context['source_url'])
    if any(identity[k] != context[k] for k in IDENTITY_KEYS):
        raise SpotOnDataError('identity_mismatch')


def _bind_location(location, context):
    _fields(location, {'restaurant', 'timezone', 'pickup_order_type_id', 'currency'})
    _bind(location['restaurant'], context)
    if (context['order_type_id'] != location['pickup_order_type_id'] or context['timezone'] != location['timezone']
            or context['currency'] != location['currency']):
        raise SpotOnDataError('source_context_mismatch')


CURRENT_INTERPRETATION_VERSION = 2


def parse_catalog(payload, location, context, *, request_url, recommendations=(), interpretation_version=1):
    """Parse the full returned array, preserving unavailable/empty membership.

    Only matching native location IDs merge across real categories. A complete
    source array is not an authenticated/fresh inventory bookend or publication.
    The default retains historical projections; capture workers explicitly use
    CURRENT_INTERPRETATION_VERSION and bind it in their acquisition proof.
    """
    if type(interpretation_version) is not int or interpretation_version not in (1, 2):
        raise SpotOnDataError('unsupported_interpretation_version')
    _bind_location(location, context); validate_request(catalog_task(context), context, request_url)
    identity = location['restaurant']
    source = decode_source(payload); sections = []; items = {}; shared = {}; occurrences = 0
    for category in _unique(source, 'id').values():
        _fields(category, {'id', 'name', 'description', 'position', 'menuItems'}, {'id', 'name', 'description', 'position', 'menuItems'})
        section = {'section_id': category['id'], 'name': _text(category['name']).strip(),
                   'description': _text(category['description'], empty=True), 'position': _integer(category['position']),
                   'item_location_ids': [], 'declared_hours': None}
        rows = [] if category['menuItems'] is None else _list(category['menuItems'])
        for row in _unique(rows, 'menuItemLocationId').values():
            base = _item_base(row)
            for key in ('modifiers', 'defaultModifiers', 'subItems'):
                if row[key] is not None:
                    _list(row[key])
            ident = base['item_location_id']
            comparison = {key: deepcopy(value) for key, value in row.items() if key != 'position'}
            if ident in shared and shared[ident] != comparison:
                raise SpotOnDataError('conflicting_item_location')
            shared[ident] = comparison
            if ident not in items:
                items[ident] = {**base, 'section_ids': [], 'section_positions': {},
                                'source_catalog_relations': {key: deepcopy(row[key]) for key in ('modifiers', 'defaultModifiers', 'subItems')},
                                'options_captured': False, 'option_capture_status': 'pending',
                                'option_groups': None, 'sub_item_groups': None, 'source_defaults': None}
            items[ident]['section_ids'].append(category['id'])
            items[ident]['section_positions'][category['id']] = row['position']
            section['item_location_ids'].append(ident); occurrences += 1
        sections.append(section)
    if not items:
        raise SpotOnDataError('empty_catalog')
    for item in items.values():
        item['section_ids'].sort()
        detail_task(item, context)
    recs = []
    for rank, row in enumerate(_list(decode_source(list(recommendations)) if isinstance(recommendations, tuple) else decode_source(recommendations)), 1):
        _fields(row, {'itemId', 'name'}, {'itemId', 'name'})
        ref = native_id(row['itemId']); found = items.get(ref)
        recs.append({'source_reference_id': ref, 'source_name': _text(row['name'], empty=True), 'rank': rank,
                     'item_location_id': found['item_location_id'] if found else None,
                     'item_id': found['item_id'] if found else None,
                     'reference_status': 'in_catalog' if found else 'unresolved'})
    coverage = {'inventory_complete': True, 'section_ids': [s['section_id'] for s in sections],
                'items': [{key: deepcopy(item[key]) for key in ('item_id', 'item_location_id', 'section_ids')} for item in items.values()]}
    return {**({'interpretation_version': interpretation_version} if interpretation_version != 1 else {}),
            'schema_version': CAPTURE_SCHEMA_VERSION, 'platform': 'spoton', 'source_schema': SOURCE_SCHEMA,
            'source_url': identity['source_url'], 'restaurant': deepcopy(identity), 'context': deepcopy(context),
            'location_settings': deepcopy(location),
            'context_key': context_key(context), 'currency': context['currency'], 'order_mode': 'pickup', 'order_mode_verified': False,
            'sections': sections, 'hidden_sections': [], 'result': list(items.values()), 'recommendations': recs,
            'coverage': coverage, 'inventory': {'scope': context['menu_key'], 'categories': len(sections),
                'item_occurrences': occurrences, 'unique_items': len(items), 'catalog_parsed': True, 'inventory_validated': False},
            'completion': {'batch_complete': False, 'menu_complete': False, 'restaurant_complete': False}, 'complete': False}


def _issue(issues, path, code, domain, **source):
    issues.append({'path': path, 'code': code, 'domain': domain, 'source': source})


def _limits(row, count, path, issues, *, interpretation_version=1):
    minimum, maximum = _integer(row['min']), _integer(row['max'])
    if maximum and minimum > maximum:
        raise SpotOnDataError('invalid_selection_limits', path)
    if minimum > count:
        _issue(issues, path, 'selection_minimum_exceeds_choices', 'rules', minimum=minimum, choices=count)
    if not maximum and interpretation_version == 1:
        _issue(issues, path, 'unresolved_zero_maximum', 'rules', minimum=minimum, maximum=maximum)
    elif maximum > count:
        _issue(issues, path, 'selection_maximum_exceeds_choices', 'rules', minimum=minimum, maximum=maximum, choices=count)
    return {**({'maximum_kind': 'unbounded' if maximum == 0 else 'bounded' if maximum <= count else 'unresolved'} if interpretation_version >= 2 else {}),
            'minimum': minimum, 'maximum': maximum if 0 < maximum <= count else None,
            'required': minimum > 0, 'source_rules': {'minimum': minimum, 'maximum': maximum}}


def _modifier_group(row, path, issues, *, interpretation_version=1):
    _fields(row, _GROUP_FIELDS, _GROUP_FIELDS)
    ident = native_id(row['id']); group_id = native_id(row['groupId']); is_list = _flag(row['isChoiceList'])
    path += '/modifier-group/' + ident
    choices = []; seen_links = set()
    for choice in _unique(row['modifiers'], 'id').values():
        _fields(choice, _CHOICE_FIELDS, _CHOICE_FIELDS)
        link = native_id(choice['groupItemId'])
        if link in seen_links:
            raise SpotOnDataError('duplicate_choice_link', path)
        seen_links.add(link)
        cp = path + '/choice/' + link
        options = []
        for option in _unique(choice['options'], 'id').values():
            _fields(option, {'id', 'name', 'price'}, {'id', 'name', 'price'})
            options.append({'option_id': option['id'], 'name': _text(option['name'], empty=True),
                            'price_cents': cents(option['price']), 'source_price': option['price'], 'price_kind': 'additive'})
        if not options:
            raise SpotOnDataError('missing_modifier_options', cp)
        preferred = native_id(choice['choiceOptionId']); summary = cents(choice['choiceListPrice'])
        indexed = {o['option_id']: o for o in options}
        if preferred != '2' and preferred not in indexed:
            raise SpotOnDataError('broken_choice_option_reference', cp)
        flat = None; basis = 'unresolved'; alternatives = []; source_options = deepcopy(choice['options'])
        if is_list:
            if len(options) == 1 and preferred in indexed and summary == options[0]['price_cents']:
                flat, basis = summary, 'choice_list_price'
            else:
                _issue(issues, cp, 'unverified_choice_list_pricing', 'pricing', choice_option_id=preferred, choice_list_price=choice['choiceListPrice'])
        else:
            if len(options) == 1:
                flat, basis = options[0]['price_cents'], 'single_option_price'
            else:
                alternatives, basis, source_options = options, 'option_specific_price', None
            summary_matches = summary == (0 if preferred == '2' else indexed[preferred]['price_cents'])
            if not summary_matches:
                flat, basis, alternatives, source_options = None, 'unresolved', [], deepcopy(choice['options'])
                _issue(issues, cp, 'unverified_modifier_price_summary', 'pricing', choice_option_id=preferred, choice_list_price=choice['choiceListPrice'])
        if preferred == '2' and preferred in indexed:
            _issue(issues, cp, 'ambiguous_choice_option_sentinel', 'pricing')
        choices.append({'choice_id': choice['id'], 'group_item_id': link, 'name': _text(choice['name']).strip(), 'path': cp,
                        'price_cents': flat, 'price_kind': 'additive', 'price_basis': basis,
                        'options': alternatives, 'source_options': source_options,
                        'source_pricing': {'choice_option_id': preferred, 'choice_list_price': choice['choiceListPrice']},
                        'source_availability': {'in_stock': _flag(choice['inStock']), 'is_available': _flag(choice['isAvailable'])},
                        'initially_selected': None})
    if not choices:
        raise SpotOnDataError('empty_modifier_group', path)
    implicit = _text(row['implicitDefaultModOptionText'], empty=True)
    if implicit:
        _issue(issues, path, 'unverified_implicit_default', 'rules', text=implicit)
    return {'group_id': ident, 'source_group_id': group_id, 'name': _text(row['name']).strip(), 'path': path,
            'position': _integer(row['position']), 'is_choice_list': is_list, **_limits(row, len(choices), path, issues, interpretation_version=interpretation_version),
            'source_implicit_default_text': implicit, 'choices': choices, 'default_status': 'not_declared'}


def _defaults(rows, groups, path, issues):
    index = {g['group_id']: g for g in groups}; seen = set()
    for row in _list(rows):
        _fields(row, {'id', 'modInfoId', 'modifiers', 'disabledOptionIDs'}, {'id', 'modInfoId', 'modifiers', 'disabledOptionIDs'})
        ident = native_id(row['modInfoId']); underlying = native_id(row['id'])
        if ident not in index or index[ident]['source_group_id'] != underlying:
            raise SpotOnDataError('broken_default_group_reference', path)
        if ident in seen:
            raise SpotOnDataError('duplicate_default_group', path)
        seen.add(ident); group = index[ident]
        defaults = _list(row['modifiers']); disabled = row['disabledOptionIDs']
        if disabled is not None:
            if any(not isinstance(v, str) for v in _list(disabled)):
                raise SpotOnDataError('invalid_disabled_option_ids', path)
            for value in disabled:
                native_id(value)
        known_none = not defaults and disabled is None and not group['source_implicit_default_text']
        group['default_status'] = 'explicit_none' if known_none else 'unresolved'
        if known_none:
            for choice in group['choices']:
                choice['initially_selected'] = False
        else:
            _issue(issues, group['path'], 'unverified_default_configuration', 'rules')
    for group in groups:
        if group['group_id'] not in seen:
            _issue(issues, group['path'], 'missing_default_configuration', 'rules')


def _tree(row, path, issues, *, child=False, interpretation_version=1):
    result = _item_base(row, child=child)
    path += '/item/' + result['item_location_id']; result['path'] = path
    if any(row[k] is None for k in ('modifiers', 'defaultModifiers', 'subItems')):
        raise SpotOnDataError('incomplete_detail_tree', path)
    result['option_groups'] = [_modifier_group(g, path, issues, interpretation_version=interpretation_version) for g in _unique(row['modifiers'], 'id').values()]
    _defaults(row['defaultModifiers'], result['option_groups'], path, issues)
    result['source_defaults'] = deepcopy(row['defaultModifiers']); subgroups = []
    for group in _unique(row['subItems'], 'id').values():
        _fields(group, _SUB_FIELDS, _SUB_FIELDS)
        gp = path + '/sub-item-group/' + group['id']
        kind = _integer(group['pricingKind']); rollup = _flag(group['isRollup'])
        supported = kind == 2 and not rollup
        if not supported:
            _issue(issues, gp, 'unverified_sub_item_pricing', 'pricing', pricing_kind=kind, is_rollup=rollup)
        children = []
        for raw in _unique(group['items'], 'menuItemLocationId').values():
            item = _tree(raw, gp, issues, child=True, interpretation_version=interpretation_version)
            item['source_price_cents'] = item.pop('price_cents')
            item['price_adjustment_cents'] = item['source_price_cents'] if supported else None
            item['price_kind'] = 'additive' if supported else 'unresolved'
            children.append(item)
        if not children:
            raise SpotOnDataError('empty_sub_item_group', gp)
        subgroups.append({'group_id': group['id'], 'source_group_id': native_id(group['groupId']),
                          'name': _text(group['name']).strip(), 'path': gp, 'position': _integer(group['position']),
                          **_limits(group, len(children), gp, issues, interpretation_version=interpretation_version), 'items': children,
                          'source_pricing': {'pricing_kind': kind, 'price_level_id': native_id(group['priceLevelId']), 'is_rollup': rollup},
                          'source_print_in_red': _flag(group['printInRed'])})
    result['sub_item_groups'] = subgroups
    return result


def _catalog_scope(catalog):
    _fields(catalog, {'schema_version', 'source_schema', 'platform', 'context', 'context_key', 'restaurant', 'location_settings', 'result'})
    require_supported(schema_version=catalog['schema_version'], source_schema=catalog['source_schema'])
    if catalog['platform'] != 'spoton':
        raise SpotOnDataError('unsupported_platform')
    context = catalog['context']; _bind(catalog['restaurant'], context)
    if type(catalog.get('interpretation_version', 1)) is not int or catalog.get('interpretation_version', 1) not in (1, 2):
        raise SpotOnDataError('unsupported_interpretation_version')
    _bind_location(catalog['location_settings'], context)
    if catalog['restaurant'] != catalog['location_settings']['restaurant']:
        raise SpotOnDataError('identity_mismatch')
    if catalog.get('context_key') != context_key(context):
        raise SpotOnDataError('catalog_context_mismatch')
    _list(catalog['result'])
    return context


def _same_item(left, right):
    fields = ('item_id', 'item_location_id', 'name', 'description', 'price_cents', 'source_availability')
    return (all(left[k] == right[k] for k in fields)
            and {k: v for k, v in left['source_metadata'].items() if k != 'position'}
            == {k: v for k, v in right['source_metadata'].items() if k != 'position'})


def parse_item_detail(payload, catalog, item_location_id, *, request_url):
    """Validate the requested root and normalize all its parent-scoped children."""
    context = _catalog_scope(catalog)
    matches = [r for r in catalog['result'] if r['item_location_id'] == native_id(item_location_id)]
    if len(matches) != 1:
        raise SpotOnDataError('detail_item_not_in_catalog')
    expected = matches[0]; task = detail_task(expected, context)
    validate_request(task, context, request_url)
    source = decode_source(payload); base = _item_base(source)
    if not _same_item(base, expected):
        raise SpotOnDataError('catalog_detail_mismatch')
    issues = []
    try:
        result = _tree(source, '', issues, interpretation_version=catalog.get('interpretation_version', 1))
    except RecursionError:
        raise SpotOnDataError('unsupported_recursive_depth') from None
    coverage = {'tree_complete': True, 'pricing_validated': not any(i['domain'] == 'pricing' for i in issues),
                'rules_validated': not any(i['domain'] == 'rules' for i in issues)}
    captured = all(coverage.values())
    result.update(section_ids=deepcopy(expected['section_ids']), context_key=context_key(context),
                  task_key=task['key'], item_fingerprint=task['item_fingerprint'], unresolved=issues,
                  options_captured=captured, option_capture_status=('partial' if not captured else
                    'success' if result['option_groups'] or result['sub_item_groups'] else 'confirmed_optionless'),
                  coverage={'item_id': result['item_id'], 'item_location_id': result['item_location_id'], **coverage})
    return result


def attach_details(catalog, details):
    """Merge parsed rows, retaining an explicitly unverified capture envelope.

    This is not a reusable-receipt validator. The worker must replay source/proof
    hashes and freshness before supplying this output to completion handling.
    """
    _catalog_scope(catalog)
    result = deepcopy(catalog); index = {row['item_location_id']: row for row in result['result']}; seen = set()
    for detail in details:
        _fields(detail, {'item_location_id', 'item_id', 'name', 'description', 'price_cents', 'source_availability',
                         'source_metadata', 'task_key', 'context_key', 'item_fingerprint', 'options_captured', 'option_capture_status'})
        ident = detail.get('item_location_id')
        if ident not in index or ident in seen:
            raise SpotOnDataError('invalid_detail_attachment')
        seen.add(ident); task = detail_task(index[ident], result['context'])
        if (detail.get('task_key') != task['key'] or detail.get('context_key') != result['context_key']
                or detail.get('item_fingerprint') != task['item_fingerprint']
                or not _same_item(detail, index[ident])):
            raise SpotOnDataError('detail_attachment_scope_mismatch')
        _flag(detail['options_captured'])
        index[ident].update(deepcopy(detail))
    result['extraction'] = {'detail_responses': len(seen), 'supported_details': sum(r['options_captured'] for r in index.values()),
                            'partial_details': sum(r['option_capture_status'] == 'partial' for r in index.values()),
                            'pending_details': sum(r['option_capture_status'] == 'pending' for r in index.values())}
    return result
