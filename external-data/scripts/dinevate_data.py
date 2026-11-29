"""Offline literal Flight decoder and scoped Dinevate menu/availability parser."""
from copy import deepcopy
from bs4 import BeautifulSoup
from dinevate_contract import *

INTERPRETATION_VERSION = 2


def strict_json(text):
    def pairs(rows):
        result = {}
        for key, value in rows:
            if key in result:
                raise ValueError()
            result[key] = value
        return result
    try:
        return json.loads(text, object_pairs_hook=pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (TypeError, ValueError):
        raise DinevateError('malformed_source_json') from None


def flight_records(html):
    """Decode literal push strings and byte-length T records without execution.

    Non-model import/preload records are retained as unsupported descriptors;
    they matter only if the selected business graph references them.
    """
    if not isinstance(html, str) or len(html.encode()) > 8 * 1024 * 1024:
        raise DinevateError('unsupported_document_size')
    soup = BeautifulSoup(html, 'html.parser')
    if 'scheduled maintenance' in soup.get_text(' ', strip=True).lower():
        raise DinevateError('source_maintenance')
    chunks = []
    for script in soup.select('script:not([src])'):
        text = script.get_text().strip()
        if 'self.__next_f.push' not in text:
            continue
        if text == '(self.__next_f=self.__next_f||[]).push([0]);self.__next_f.push([2,null])':
            continue  # Observed inert stream/form-state bootstrap, never executed.
        match = re.fullmatch(r'self\.__next_f\.push\((.*)\)\s*;?', text, re.S)
        if not match:
            raise DinevateError('unsupported_flight_script')
        frame = strict_json(match[1])
        if frame in ([0], [2, None]):
            continue
        if not isinstance(frame, list) or len(frame) != 2 or frame[0] != 1 or not isinstance(frame[1], str):
            raise DinevateError('unsupported_flight_chunk')
        chunks.append(frame[1])
    if not chunks:
        raise DinevateError('unsupported_flight_document')
    stream = ''.join(chunks).encode()
    records = {}
    position = 0
    while position < len(stream):
        if stream[position:position + 1] == b'\n':
            position += 1
            continue
        match = re.match(rb'([0-9a-f]+):', stream[position:])
        if not match:
            raise DinevateError('unsupported_flight_framing')
        key = match[1].decode()
        position += match.end()
        if key in records or len(records) >= 20000:
            raise DinevateError('duplicate_or_excessive_flight_records')
        text_header = re.match(rb'T([0-9a-f]+),', stream[position:])
        if text_header:
            position += text_header.end()
            size = int(text_header[1], 16)
            raw = stream[position:position + size]
            if len(raw) != size:
                raise DinevateError('truncated_flight_text')
            try:
                value = raw.decode()
            except UnicodeDecodeError:
                raise DinevateError('malformed_flight_text') from None
            position += size
        else:
            end = stream.find(b'\n', position)
            if end < 0:
                raise DinevateError('truncated_flight_record')
            raw = stream[position:end].decode()
            position = end + 1
            if raw.startswith(('I[', 'HL[')):
                value = {'__unsupported_flight_record__': raw[:2]}
            else:
                value = strict_json(raw)
        records[key] = value
    return records


def resolve_graph(value, records, active=frozenset(), depth=0):
    if depth > 128:
        raise DinevateError('unsupported_graph_depth')
    if isinstance(value, str):
        if value.startswith('$$'):
            return value[1:]
        match = re.fullmatch(r'\$([0-9a-f]+)', value)
        if match:
            key = match[1]
            if key not in records:
                raise DinevateError('unresolved_flight_reference')
            if key in active:
                raise DinevateError('cyclic_flight_reference')
            return resolve_graph(records[key], records, active | {key}, depth + 1)
        if value == '$undefined':
            return None
        if value.startswith('$D'):
            instant(value[2:])
            return value  # Preserve declared timestamps without guessing semantics.
        if value.startswith('$'):
            raise DinevateError('unsupported_flight_encoding')
        return value
    if isinstance(value, list):
        return [resolve_graph(v, records, active, depth + 1) for v in value]
    if isinstance(value, dict):
        if '__unsupported_flight_record__' in value:
            raise DinevateError('unsupported_referenced_flight_record')
        return {k: resolve_graph(v, records, active, depth + 1) for k, v in value.items()}
    return value


def document_graph(html, url):
    records = flight_records(html)
    candidates = []
    def walk(v):
        if isinstance(v, dict):
            if 'menus' in v and 'restaurant' in v:
                candidates.append({'restaurant': v['restaurant'], 'menus': v['menus']})
            for child in v.values():
                walk(child)
        elif isinstance(v, list):
            for child in v:
                walk(child)
    for v in records.values():
        walk(v)
    results = []
    for candidate in candidates:
        graph = resolve_graph(candidate, records)
        if not isinstance(graph['restaurant'], dict) or graph['restaurant'].get('id') != restaurant_id(url):
            continue
        if not isinstance(graph['menus'], list) or not graph['menus']:
            continue
        if graph not in results:
            results.append(graph)
    if len(results) != 1:
        raise DinevateError('wrong_or_ambiguous_ordering_graph')
    return results[0]


def array(value, field):
    if not isinstance(value, list):
        raise DinevateError('missing_or_invalid_' + field)
    return value


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise DinevateError('invalid_title')
    return value


def declared_hours(value):
    if value is None:
        return None
    if (not isinstance(value, dict)
            or 'isAvailableHoursSameAsRestaurant' in value and type(value['isAvailableHoursSameAsRestaurant']) is not bool
            or value.get('availableHours') is not None and not isinstance(value['availableHours'], dict)):
        raise DinevateError('unsupported_declared_hours')
    return deepcopy(value)


def visibility(value):
    if not isinstance(value, dict) or type(value.get('isVisible')) is not bool:
        raise DinevateError('unsupported_visibility')
    if 'fulfillmentTypes' in value and (not isinstance(value['fulfillmentTypes'], list)
            or any(x not in ('PICKUP', 'DELIVERY', 'DINE_IN') for x in value['fulfillmentTypes'])):
        raise DinevateError('unsupported_fulfillment_type')
    result = deepcopy(value)
    online = value.get('isVisibleOnline')
    if online is not None and type(online) is not bool:
        raise DinevateError('unsupported_online_visibility')
    result['effective_online_visible'] = online if online is not None else value['isVisible']
    return result


def option_group(raw, restaurant, menu):
    if not isinstance(raw, dict):
        raise DinevateError('invalid_option_group')
    if raw.get('restaurantId') != restaurant or raw.get('menuId') != menu:
        raise DinevateError('option_identity_mismatch')
    gid = identifier(raw.get('id'))
    source = raw.get('choices')
    if not isinstance(source, dict):
        raise DinevateError('missing_choices')
    lower, upper = source.get('min'), source.get('max')
    if type(lower) is not int or type(upper) is not int or lower < 0 or upper < lower:
        raise DinevateError('invalid_selection_limits')
    reasons = []
    kind = raw.get('type')
    if kind not in ('SINGLE', 'MULTIPLE', 'DESELECTION'):
        reasons.append('unsupported_selection_type')
    if upper == 0 or kind == 'SINGLE' and lower > 1:
        reasons.append('unresolved_selection_limits')
    extra = raw.get('additionalInfo') or {}
    if any(extra.get(k) not in (None, False) for k in ('isPizzaSize', 'isOptionExtra', 'isPizzaTopping', 'isSizeDependent', 'isChoiceQuantity', 'isTotalQuantity')):
        reasons.append('unverified_pizza_extra_or_quantity_rule')
    nested = source.get('nestedDishOptions')
    if nested is None and kind not in ('SINGLE', 'MULTIPLE', 'DESELECTION'):
        reasons.append('unexpanded_nested_options')
    elif nested is not None and not isinstance(nested, list):
        raise DinevateError('invalid_nested_options')
    elif nested:
        reasons.append('unverified_nested_options')
    choices = []
    seen = set()
    for c in array(source.get('list'), 'choices'):
        if not isinstance(c, dict) or type(c.get('inStock')) is not bool:
            raise DinevateError('invalid_choice')
        cid = identifier(c.get('id'))
        if cid in seen:
            raise DinevateError('duplicate_choice_id')
        seen.add(cid)
        price = cents(c.get('price'))
        if kind == 'DESELECTION' and price != 0:
            reasons.append('unverified_paid_deselection')
        if extra.get('isSizeDependent') and any(cents(x) != 0 for x in (c.get('sizePrices') or {}).values()):
            reasons.append('unverified_size_prices')
        default = c.get('isDefault')
        if default is not None and type(default) is not bool:
            raise DinevateError('invalid_default')
        choices.append({'id': cid, 'name': text(c.get('name')), 'price_delta_cents': price,
                        'price_model': 'additive', 'is_default': default,
                        'included': kind == 'DESELECTION', 'in_stock': c['inStock'],
                        'visibility': visibility(c.get('visibility')),
                        'out_of_stock_until': c.get('outOfStockUntil'),
                        'size_prices': deepcopy(c.get('sizePrices'))})
    if not choices or lower > len(choices):
        reasons.append('unresolved_choice_count')
    return {'id': gid, 'name': text(raw.get('name')), 'selection_type': kind,
            'min_selected': 1 if kind == 'SINGLE' else lower,
            'max_selected': 1 if kind == 'SINGLE' else min(upper, len(choices)),
            'source_limits': {'min': lower, 'max': upper}, 'choices': choices,
            'visibility': visibility(raw.get('visibility')), 'additional_info': deepcopy(extra),
            'nested_source': deepcopy(nested),
            'nested_definition_state': 'omitted_for_plain_type' if nested is None and kind in ('SINGLE','MULTIPLE','DESELECTION') else 'provided',
            'unsupported_reasons': sorted(set(reasons))}


def parse_catalog(graph, url, expected_id=None):
    rid = restaurant_id(url)
    r = graph.get('restaurant')
    if graph.get('priceBasis', PRICE_BASIS) != PRICE_BASIS:
        raise DinevateError('unsupported_price_basis')
    if not isinstance(r, dict) or r.get('id') != rid or expected_id and rid != expected_id:
        raise DinevateError('restaurant_identity_mismatch')
    zone = (r.get('otherSettings') or {}).get('timeZone')
    try:
        ZoneInfo(zone)
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise DinevateError('unsupported_timezone') from None
    restaurant = {k: deepcopy(r.get(k)) for k in ('id', 'name', 'type', 'address', 'hours', 'ordering', 'merchantId')}
    restaurant['timezone'] = zone
    restaurant['reported_adjustment_rate'] = deepcopy(graph.get('adjustmentRate', r.get('adjustmentRate')))
    menus, categories, items = [], [], {}
    seen_menus, seen_categories = set(), set()
    for m in array(graph.get('menus'), 'menus'):
        if not isinstance(m, dict):
            raise DinevateError('invalid_menu')
        mid = identifier(m.get('id'))
        if m.get('restaurantId') != rid or mid in seen_menus:
            raise DinevateError('menu_identity_mismatch')
        seen_menus.add(mid)
        menus.append({'id': mid, 'name': text(m.get('name')), 'visibility': visibility(m.get('visibility')),
                      'section_orders': deepcopy(m.get('sectionOrders'))})
        for s in array(m.get('sections'), 'sections'):
            if not isinstance(s, dict):
                raise DinevateError('invalid_category')
            sid = identifier(s.get('id'))
            if s.get('restaurantId') != rid or s.get('menuId') != mid or sid in seen_categories:
                raise DinevateError('category_identity_mismatch')
            seen_categories.add(sid)
            ids = []
            for i in array(s.get('items'), 'items'):
                if not isinstance(i, dict):
                    raise DinevateError('invalid_item')
                if i.get('restaurantId') != rid or i.get('menuId') != mid or i.get('sectionId') != sid:
                    raise DinevateError('item_identity_mismatch')
                pid = identifier(i.get('id'))
                if type(i.get('inStock')) is not bool or not isinstance(i.get('name'), str) or not i['name'].strip():
                    raise DinevateError('invalid_item')
                groups = [option_group(g, rid, mid) for g in array(i.get('dishOptions'), 'options')]
                if len({g['id'] for g in groups}) != len(groups):
                    raise DinevateError('duplicate_option_id')
                normalized = {'id': pid, 'name': i['name'], 'description': i.get('description'),
                    'price_cents': cents(i.get('price')), 'currency': 'USD', 'price_basis': PRICE_BASIS,
                    'menu_ids': [mid], 'category_ids': [sid], 'visibility': visibility(i.get('visibility')),
                    'in_stock': i['inStock'], 'out_of_stock_until': i.get('outOfStockUntil'),
                    'declared_hours': declared_hours(i.get('itemHours')), 'additional_info': deepcopy(i.get('additionalInfo')),
                    'option_groups': groups, 'source_option_orders': deepcopy(i.get('dishOptionOrders')),
                    'supported': not any(g['unsupported_reasons'] for g in groups)}
                if pid in items and items[pid] != normalized:
                    raise DinevateError('conflicting_item_identity')
                items[pid] = normalized
                ids.append(pid)
            if len(set(ids)) != len(ids):
                raise DinevateError('duplicate_category_item')
            categories.append({'id': sid, 'menu_id': mid, 'name': text(s.get('name')),
                'description': s.get('description'), 'visibility': visibility(s.get('visibility')),
                'declared_hours': declared_hours(s.get('sectionHours')), 'item_ids': ids,
                'source_item_orders': deepcopy(s.get('itemOrders'))})
    if not items:
        raise DinevateError('empty_inventory')
    result = {'restaurant': restaurant, 'menus': menus, 'categories': categories, 'items': list(items.values())}
    result['inventory_signature'] = digest(result)
    return result


def reconcile(catalog, availability):
    if not isinstance(availability, dict) or not isinstance(availability.get('revision'), str) or not availability['revision']:
        raise DinevateError('invalid_availability')
    indexed = {}
    for row in array(availability.get('items'), 'availability_items'):
        if not isinstance(row, dict) or type(row.get('available')) is not bool:
            raise DinevateError('invalid_item_availability')
        pid = identifier(row.get('id'))
        if pid in indexed:
            raise DinevateError('duplicate_availability_id')
        indexed[pid] = row['available']
    choices = availability.get('choices')
    if not isinstance(choices, dict):
        raise DinevateError('invalid_choice_availability')
    for gid, values in choices.items():
        identifier(gid)
        if not isinstance(values, dict):
            raise DinevateError('invalid_choice_availability')
        for cid, available in values.items():
            identifier(cid)
            if type(available) is not bool:
                raise DinevateError('invalid_choice_availability')
    result = deepcopy(catalog)
    known = {i['id'] for i in result['items']}
    result['availability_revision'] = availability['revision']
    result['availability_basis'] = 'provider_menu_availability_endpoint'
    result['availability_only_items'] = [{'id': pid, 'available': indexed[pid]} for pid in sorted(set(indexed) - known)]
    result['availability_missing_items'] = sorted(known - set(indexed))
    known_groups = {}
    for item in result['items']:
        for group in item['option_groups']:
            known_groups.setdefault(group['id'], set()).update(c['id'] for c in group['choices'])
    result['availability_only_choices'] = {gid: {cid: a for cid, a in values.items() if cid not in known_groups.get(gid, set())}
        for gid, values in choices.items() if gid not in known_groups or set(values) - known_groups[gid]}
    for i in result['items']:
        i['observed_available'] = indexed.get(i['id'])
        for g in i['option_groups']:
            for c in g['choices']:
                c['observed_available'] = choices.get(g['id'], {}).get(c['id'])
    return result


def observation_items(catalog):
    rows = [{'item_id': i['id'], 'category_ids': i['category_ids'],
             'fields': {'name': i['name'], 'price_cents': i['price_cents'],
                        'visible': i['visibility']['effective_online_visible'], 'in_stock': i['in_stock'],
                        'observed_available': i.get('observed_available'),
                        'declared_hours_hash': digest(i['declared_hours'])}}
            for i in catalog['items']]
    rows.extend({'item_id': i['id'], 'category_ids': [],
                 'fields': {'name': None, 'price_cents': None,
                            'metadata_state': 'availability_only', 'observed_available': i['available']}}
                for i in catalog.get('availability_only_items', []))
    return rows
