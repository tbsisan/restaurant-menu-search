"""Normalize one version-3 ChowNow menu without expanding shared definitions."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal, InvalidOperation
import re

from chownow_contract import ChowNowError


def reject(detail):
    raise ChowNowError('unsupported_menu_schema', detail)


def field_list(obj, key):
    value = obj.get(key)
    if not isinstance(value, list):
        reject(f'invalid {key}')
    return value


def text(value, field, *, optional=False):
    if optional and value is None:
        return None
    if not isinstance(value, str) or (not optional and not value.strip()):
        reject(f'invalid {field}')
    return value


def index(rows, kind, *, repeated=False):
    by_id = {}
    for row in rows:
        if not isinstance(row, dict):
            reject(f'invalid {kind} definition')
        key = text(row.get('id'), f'{kind} ID')
        if key in by_id and (not repeated or by_id[key] != row):
            reject(f'duplicate or conflicting {kind} ID: {key}')
        by_id[key] = row
    return by_id


def references(obj, field, available):
    ids = field_list(obj, field)
    if any(not isinstance(key, str) or key not in available for key in ids) or len(set(ids)) != len(ids):
        reject(f'broken or duplicate {field} reference')
    return ids


def cents(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        reject('invalid price')
    try:
        amount = Decimal(str(value)) * 100
        if amount.is_finite() and 0 <= amount <= 10**12 and amount == amount.to_integral_value():
            return int(amount)
    except InvalidOperation:
        pass
    reject('invalid price')


def flag(row, key):
    value = row.get(key)
    if type(value) is not bool:
        reject(f'invalid {key} flag')
    return value


def choice_definition(source):
    if set(source) - {'id', 'name', 'price', 'description', 'is_taxable', 'is_default', 'tax_rate', 'x_id'}:
        reject('unrecognized modifier fields')
    return {'choice_id': source['id'], 'name': text(source.get('name'), 'choice name'),
            'description': text(source.get('description'), 'choice description', optional=True),
            'additive_price_cents': cents(source.get('price')), 'is_default': flag(source, 'is_default'),
            'is_taxable': None if source.get('is_taxable') is None else flag(source, 'is_taxable')}


def group_definition(source, choices):
    if set(source) - {'id', 'name', 'modifiers', 'min_qty', 'max_qty', 'x_id'}:
        reject('unrecognized modifier group fields')
    minimum, maximum = source.get('min_qty'), source.get('max_qty')
    if ('max_qty' not in source or type(minimum) is not int or minimum < 0
            or maximum is not None and (type(maximum) is not int or maximum < minimum)):
        reject('invalid modifier bounds')
    ids = references(source, 'modifiers', choices)
    if minimum and not ids:
        reject('required group has no choices')
    limit_status = 'explicit'
    if maximum is None:
        limit_status = 'no_announced_maximum' if minimum == 0 else 'null_unverified'
    return {'group_id': source['id'], 'name': text(source.get('name'), 'group name'),
            'choice_ids': ids, 'minimum': minimum, 'maximum': maximum,
            'default_choice_ids': [key for key in ids if choices[key]['is_default']],
            'limit_status': limit_status}


def concrete_item(source, groups):
    allowed = {'id', 'name', 'description', 'price', 'size', 'modifier_categories',
               'delivery_charge', 'tax_rate', 'is_meta', 'image', 'x_id'}
    if set(source) - allowed:
        reject('unrecognized concrete item fields')
    ids = references(source, 'modifier_categories', groups)
    return {'item_id': source['id'], 'name': text(source.get('name'), 'item name'),
            'description': text(source.get('description'), 'item description', optional=True),
            'size': text(source.get('size'), 'size', optional=True), 'price_cents': cents(source.get('price')),
            'group_ids': ids, 'optionless': not ids,
            'options_complete': all(groups[key]['limit_status'] != 'null_unverified' for key in ids)}


def parse_menu(source):
    if source == {}:
        raise ChowNowError('empty_preview')
    if (not isinstance(source, dict) or set(source) - {'id', 'menu_categories', 'modifier_categories', 'modifiers', 'version'}
            or ('version' in source and source['version'] != '2')):
        reject('unexpected bulk response')
    menu_id = text(source.get('id'), 'menu revision')
    source_categories = index(field_list(source, 'menu_categories'), 'category')
    choices = {key: choice_definition(row) for key, row in index(field_list(source, 'modifiers'), 'choice').items()}
    groups = {key: group_definition(row, choices)
              for key, row in index(field_list(source, 'modifier_categories'), 'group').items()}
    records = index([row for category in source_categories.values() for row in field_list(category, 'items')],
                    'item', repeated=True)
    concrete = {key: concrete_item(value, groups) for key, value in records.items() if not flag(value, 'is_meta')}
    owners = {}
    meta = {}
    for key in records.keys() - concrete.keys():
        row = records[key]
        details = row.get('meta_item_details')
        if (not isinstance(details, dict) or set(details) != {'serving_size_group'}
                or set(row) - {'id', 'name', 'description', 'is_meta', 'meta_item_details', 'image'}):
            reject('unrecognized serving-size parent')
        sizes = details['serving_size_group']
        if not isinstance(sizes, dict) or set(sizes) != {'default_id', 'child_ids'}:
            reject('unrecognized serving-size group')
        children = references(sizes, 'child_ids', concrete)
        default = sizes['default_id']
        if default not in children:
            reject('broken default serving-size reference')
        for child in children:
            if child in owners:
                reject('serving size belongs to multiple parents')
            owners[child] = key
        variants = [concrete[child] for child in children]
        meta[key] = {'item_id': key, 'name': text(row.get('name'), 'item name'),
                     'description': text(row.get('description'), 'item description', optional=True),
                     'price_cents': concrete[default]['price_cents'], 'default_variant_id': default,
                     'variants': variants, 'group_ids': [], 'optionless': all(v['optionless'] for v in variants),
                     'options_complete': all(v['options_complete'] for v in variants)}

    items = {key: (meta[key] if key in meta else concrete[key]) for key in records if key not in owners}
    categories, popular = [], []
    for key, row in source_categories.items():
        if set(row) != {'id', 'name', 'items'}:
            reject('unrecognized category fields')
        name = text(row.get('name'), 'category name')
        ids = list(dict.fromkeys(owners.get(item['id'], item['id']) for item in row['items']))
        if key == '0' and name.casefold() == 'popular items':
            popular.extend(ids)
        else:
            categories.append({'category_id': key, 'name': name, 'item_ids': ids})

    memberships = {key: [] for key in items}
    for category in categories:
        for key in category['item_ids']:
            memberships[key].append(category['category_id'])
    eligible = [key for key in items if memberships[key]]
    if not eligible:
        raise ChowNowError('empty_scoped_menu')
    for key, row in items.items():
        row['category_ids'] = memberships[key]
    return {'menu_id': menu_id, 'categories': categories, 'items': list(items.values()),
            'popular_item_ids': popular, 'eligible_item_ids': eligible,
            'modifier_groups': groups, 'modifier_choices': choices}


def selected_output(graph, limit):
    eligible = set(graph['eligible_item_ids'])
    ready = [row for row in graph['items'] if row['item_id'] in eligible and row['options_complete']]
    items = ready[:limit] if limit else ready
    ids = {item['item_id'] for item in items}
    groups = {key for item in items for entry in [item, *item.get('variants', [])] for key in entry['group_ids']}
    choices = {key for group in groups for key in graph['modifier_groups'][group]['choice_ids']}
    return {
        'menu_id': graph['menu_id'],
        'items': items,
        'categories': [dict(category, item_ids=[key for key in category['item_ids'] if key in ids])
                       for category in graph['categories']],
        'popular_item_ids': [key for key in graph['popular_item_ids'] if key in ids],
        'modifier_groups': {key: row for key, row in graph['modifier_groups'].items() if key in groups},
        'modifier_choices': {key: row for key, row in graph['modifier_choices'].items() if key in choices},
        'coverage': {
            'eligible_count': len(eligible), 'validated_count': len(items),
            'pending_item_ids': [row['item_id'] for row in graph['items'] if row['item_id'] in eligible - ids],
            'served_menu_complete': bool(eligible) and ids == eligible, 'restaurant_complete': False,
        },
    }


def verify_native_cards(source, graph, cards):
    """Bind the acquired price graph to the rendered scope, including repeated cards."""
    rows = {row['item_id']: row for row in graph['items']}

    def name(value):
        return ' '.join((value or '').split())

    expected = Counter((name(item['name']), rows[item['id']]['price_cents'])
        for category in source['menu_categories'] for item in category['items'] if item['id'] in rows)
    actual = Counter()
    for card in cards:
        price = card['price'] or ''
        match = re.fullmatch(r'\$([\d,]+)\.(\d\d)', price)
        if not match:
            raise ChowNowError('native_catalog_mismatch', 'unrecognized displayed price')
        amount = int(match[1].replace(',', '')) * 100 + int(match[2])
        actual[(name(card['name']), amount)] += 1
    if expected != actual:
        raise ChowNowError('native_catalog_mismatch',
                           f'{sum((expected - actual).values())} source-only and '
                           f'{sum((actual - expected).values())} native-only card signatures')
