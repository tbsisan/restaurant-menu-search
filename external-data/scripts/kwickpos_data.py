"""Decode KwickMenu catalog and modifier evidence without browser dependencies."""
from collections import Counter
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from html import unescape
import json
import re
from urllib.parse import urlsplit

SCHEMA = 'kwickmenu_bulk_v1'
INTERPRETATION_VERSION = 2
CATALOG_KEYS = {'Cats', 'Iids', 'Iis', 'Ios'}
POOL_KEYS = {'Cos', 'CosPool'}


class KwickError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def signature(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def strict_json(raw):
    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise KwickError('duplicate_source_key')
            result[key] = value
        return result

    def reject_constant(_):
        raise KwickError('invalid_source_number')

    return json.loads(raw, object_pairs_hook=object_pairs, parse_constant=reject_constant)


def canonical_url(url):
    p = urlsplit(url)
    if (p.scheme != 'https' or not re.fullmatch(r'[a-z0-9-]+\.kwickmenu\.com', p.hostname or '')
            or p.username or p.password or p.port or p.path not in ('', '/', '/index.php')):
        raise KwickError('unsupported_kwickmenu_url')
    return f'https://{p.hostname}/'


def cents(value):
    try:
        amount = Decimal(str(value)) * 100
        if not amount.is_finite() or amount != amount.to_integral_value():
            raise InvalidOperation()
        return int(amount)
    except (ValueError, InvalidOperation):
        raise KwickError('invalid_source_price') from None


def flag(value):
    if value is None:
        return None
    if str(value) not in ('0', '1'):
        raise KwickError('invalid_visibility_flag')
    return str(value) == '1'


def checked_maps(catalog, loaded_pools=None):
    if not isinstance(catalog, dict) or not CATALOG_KEYS <= catalog.keys():
        raise KwickError('missing_catalog_maps')
    embedded = POOL_KEYS & catalog.keys()
    if embedded and embedded != POOL_KEYS:
        raise KwickError('incomplete_inline_pool')
    if embedded and loaded_pools is not None:
        raise KwickError('mixed_inline_and_split_pools')
    pools = catalog if embedded else loaded_pools
    if not isinstance(pools, dict) or not POOL_KEYS <= pools.keys():
        raise KwickError('missing_modifier_pools')
    if (any(not isinstance(catalog[k], dict) for k in CATALOG_KEYS)
            or not isinstance(pools['Cos'], dict) or not isinstance(pools['CosPool'], list)):
        raise KwickError('invalid_catalog_maps')
    return pools, 'inline' if embedded else 'split'


def verify_tree(edges, key):
    visiting, finished = set(), set()

    def visit(node):
        if node in visiting:
            raise KwickError(f'cyclic_{key}_reference')
        if node in finished:
            return
        visiting.add(node)
        for child in edges[node]:
            if child not in edges:
                raise KwickError(f'missing_{key}_reference')
            visit(child)
        visiting.remove(node)
        finished.add(node)

    for node in edges:
        visit(node)


def option_groups(item, pools, master_groups):
    definitions = item.get('co') or {}
    references = item.get('cos') or {}
    raw_order = item.get('coptions') or ''
    order_text = re.sub(r':0-$', '', raw_order)
    ordered_layout = bool(re.search(r'\d-$', order_text))
    order = list(dict.fromkeys(token for token in order_text.split('-') if token))
    if not isinstance(definitions, dict) or not isinstance(references, dict) or definitions.keys() != references.keys():
        raise KwickError('unpaired_modifier_groups')
    warnings = []
    if ordered_layout and set(order) != definitions.keys():
        warnings.append('unresolved_group_order')
    groups = {}

    def choice_row(choice, master):
        raw_conditional = master.get('cgrp')
        child_ids = [token for token in (raw_conditional or '').split('-') if token]
        if raw_conditional:
            warnings.append('unverified_conditional_choice')
        if flag(choice.get('qty')):
            warnings.append('unverified_modifier_quantity')
        return {'id': str(choice['id']), 'name': choice['name'], 'price_delta_cents': cents(choice['price']),
                'source_order': choice.get('did'), 'quantity_enabled': flag(choice.get('qty')),
                'default': None, 'child_group_ids': child_ids, 'source_conditional': raw_conditional}

    for group_id in dict.fromkeys([*order, *definitions]):
        if group_id not in definitions:
            continue
        definition = definitions[group_id]
        if str(definition['grp']) != group_id:
            raise KwickError('conflicting_group_id')
        choices = references[group_id]
        if type(choices) is int:
            if not 0 <= choices < len(pools['CosPool']):
                raise KwickError('missing_pool_index')
            choices = pools['CosPool'][choices]
        if not isinstance(choices, list):
            raise KwickError('unsupported_choice_list')
        seen = set()
        parsed_choices = []
        for choice in choices:
            choice_id = str(choice['id'])
            master = pools['Cos'].get(choice_id)
            if (choice_id in seen or not master or str(master['coption_id']) != choice_id
                    or str(master['grp']) != group_id or cents(master['price']) != cents(choice['price'])):
                raise KwickError('conflicting_choice_reference')
            seen.add(choice_id)
            parsed_choices.append(choice_row(choice, master))
        minimum, maximum = int(definition['min']), int(definition['max'])
        if min(minimum, maximum) < 0 or (maximum and minimum > maximum):
            raise KwickError('invalid_group_bounds')
        source_max = maximum
        if not maximum and ordered_layout and group_id in order:
            # Observed frontend enables this group and uses 999 as the click limit.
            maximum = 999
        elif not maximum and not ordered_layout:
            # Legacy rendering skips zero-max groups without ordered tokens.
            continue
        groups[group_id] = {'id': group_id, 'name': unescape(re.sub(r'<[^>]*>', '', definition['name'])),
                            'source_name': definition['name'], 'min': minimum,
                            'max': maximum or None, 'source_max': source_max,
                            'choices': parsed_choices}

    pending = {child for group in groups.values() for choice in group['choices']
               for child in choice['child_group_ids']} - groups.keys()
    while pending:
        group_id = pending.pop()
        if group_id in groups:
            continue
        definitions = master_groups.get(group_id)
        if not definitions:
            raise KwickError('missing_conditional_reference')
        rules = {(row['grpname'], int(row['grpmin']), int(row['grpmax'])) for row in definitions}
        if len(rules) != 1:
            raise KwickError('conflicting_conditional_rule')
        title, minimum, maximum = rules.pop()
        choices = [choice_row({**row, 'id': row['coption_id']}, row) for row in definitions]
        groups[group_id] = {'id': group_id, 'name': title, 'source_name': title,
                            'min': minimum, 'max': maximum or None, 'source_max': maximum,
                            'conditional_only': True, 'choices': choices}
        pending.update(child for choice in choices for child in choice['child_group_ids'] if child not in groups)

    edges = {gid: [child for choice in group['choices'] for child in choice['child_group_ids']]
             for gid, group in groups.items()}
    if any(edges.values()):
        verify_tree(edges, 'conditional')
    return list(groups.values()), sorted(set(warnings))


def parse_catalog(catalog, loaded_pools=None, inventory=None):
    if inventory is not None and (not isinstance(inventory, dict) or
            any(not re.fullmatch(r'(?:co)?\d+', key) or type(count) is not int or count < 0
                for key, count in inventory.items())):
        raise KwickError('invalid_inventory_overlay')
    pools, layout = checked_maps(catalog, loaded_pools)
    master_groups = {}
    for key, row in pools['Cos'].items():
        if str(row['coption_id']) != key:
            raise KwickError('conflicting_choice_reference')
        master_groups.setdefault(str(row['grp']), []).append(row)
    categories = {}
    edges = {}
    for category_id, source in catalog['Cats'].items():
        if str(source['id']) != category_id:
            raise KwickError('conflicting_category_id')
        parent = str(source.get('parent') or '0')
        categories[category_id] = {'id': category_id, 'name': source['category'],
                                   'parent_id': None if parent == '0' else parent,
                                   'description': source.get('description'), 'timer': source.get('timer')}
        edges[category_id] = [] if parent == '0' else [parent]
    verify_tree(edges, 'category')
    records = {}
    for item_id, source in catalog['Iids'].items():
        if str(source.get('item_id', item_id)) != item_id:
            # The older full composite rows publish the parent ID in item_id.
            if '-' not in item_id or str(source['item_id']) != item_id.split('-', 1)[0]:
                raise KwickError('conflicting_item_id')
        category = str(source['category_id'])
        if category not in categories:
            raise KwickError('missing_item_category')
        groups, warnings = option_groups(source, pools, master_groups)
        price = cents(source['price'])
        if price < 0:
            raise KwickError('negative_item_price')
        records[item_id] = {
            'id': item_id, 'name': source['name'], 'description': source.get('description'),
            'price_cents': price, 'currency': 'USD', 'category_ids': [category],
            'image_url': source.get('picture') or None,
            'online': flag(source.get('item_online')), 'live': flag(source.get('item_live')),
            'sold_out': flag(source.get('item_soldout')),
            'timing': {'timer': source.get('timer'), 'vtime': source.get('vtime'),
                       'lunch': flag(source.get('item_lunch')), 'breakfast': flag(source.get('item_breakfast'))},
            'option_groups': groups, 'option_group_order': source.get('coptions'), 'warnings': warnings,
        }
        if inventory is not None:
            records[item_id]['observed_inventory_count'] = inventory.get(item_id)
            for group in groups:
                for choice in group['choices']:
                    key = 'co' + choice['id']
                    choice['observed_inventory_count'] = inventory.get(key)
    used_composites = set()
    for item_id, refs in catalog['Iis'].items():
        if item_id not in records or not isinstance(refs, list):
            raise KwickError('bad_variant_parent')
        item = records[item_id]
        variants = []
        for variant in refs:
            variant = str(variant)
            composite_id = f'{item_id}-{variant}'
            source = catalog['Ios'].get(variant)
            if composite_id in used_composites or composite_id not in records or not source:
                raise KwickError('unresolved_variant')
            if str(source['option_id']) != variant or str(source.get('item_id', item_id)) != item_id:
                raise KwickError('conflicting_variant_id')
            used_composites.add(composite_id)
            composite = records[composite_id]
            increment = cents(source['price'])
            if item['price_cents'] + max(0, increment) != composite['price_cents']:
                raise KwickError('variant_price_conflict')
            variants.append({**composite, 'variant_id': variant, 'variant_name': source['name'],
                             'source_increment_cents': increment, 'source_order': source.get('position')})
        item['variants'] = variants
    if set(key for key in records if '-' in key) != used_composites:
        raise KwickError('orphan_composite')
    items = [item for key, item in records.items() if key not in used_composites]
    if not items:
        raise KwickError('empty_catalog')
    counts = Counter('online' if item['online'] else 'not_online' for item in items)
    return {'source_schema': SCHEMA, 'layout': layout, 'categories': list(categories.values()),
            'items': items, 'source_counts': dict(counts), 'inventory_signature': signature(records)}
