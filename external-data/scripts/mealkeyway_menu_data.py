"""Normalize the observed MealKeyWay bulk item, category and option graph."""
from decimal import Decimal, InvalidOperation

from mealkeyway_contract import MealKeywayError


def invalid(detail):
    return MealKeywayError('unsupported_menu_schema', detail)


def mapping(value):
    if not isinstance(value, dict):
        raise invalid('expected an object')
    return value


def array(value):
    if not isinstance(value, list):
        raise invalid('expected an array')
    return value


def source_id(value):
    if type(value) is not int or value <= 0:
        raise invalid('invalid numeric ID')
    return str(value)


def integer(value, *, fallback=None):
    if value is None:
        return fallback
    if type(value) is not int or value < 0:
        raise invalid('invalid count')
    return value


def label(value):
    names = mapping(value)
    text = names.get('en') or next((v for v in names.values() if isinstance(v, str) and v.strip()), None)
    if not isinstance(text, str) or not text.strip():
        raise invalid('missing translated name')
    return text.strip()


def flag(row, field, *, fallback=False):
    value = row.get(field, fallback)
    if type(value) is not bool:
        raise invalid(f'invalid {field} flag')
    return value


def cents(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise invalid('non-numeric price')
    try:
        result = Decimal(str(value)) * 100
        if result.is_finite() and result == result.to_integral_value():
            return int(result)
    except InvalidOperation:
        pass
    raise invalid('invalid price precision')


def index(rows, *, repeated=False):
    result = {}
    for element in array(rows):
        row = mapping(element)
        key = source_id(row.get('id'))
        if key in result and (not repeated or row != result[key]):
            raise invalid(f'conflicting or duplicate ID {key}')
        result[key] = row
    return result


def prices(row):
    variants = []
    if row.get('detailPrice') is not None:
        for key, record in index(mapping(row['detailPrice']).get('prices')).items():
            order_type = record.get('orderType')
            if not isinstance(order_type, str) or not order_type:
                raise invalid('missing size price applicability')
            variants.append({'id': key, 'size_id': source_id(record.get('sizeId')),
                             'name': label(record.get('size')), 'order_type': order_type,
                             'price_cents': cents(record.get('price'))})
        if not variants:
            raise invalid('size price list is empty')
    base = row.get('basePrice', row.get('price'))
    if base is None and not variants:
        raise invalid('missing item price')
    base = None if base is None else cents(base)
    return {'base_price_cents': None if variants and base == 0 else base,
            'absolute_size_prices': variants}


def choices(rows):
    result = []
    for key, row in index(rows).items():
        result.append({'id': key, 'name': label(row.get('name')), 'source_names': row['name'],
                       'additive_price_cents': cents(row.get('price')),
                       'default': row.get('preSelected', row.get('default')),
                       'sub_options': choices(row.get('subOptions', []))})
    return result


def combo_groups(item, items):
    groups = []
    for key, section in index(item.get('comboSections', [])).items():
        selection = integer(section.get('itemSelectionRule'))
        pricing = integer(section.get('priceRule'))
        maximum = integer(section.get('maxNumOfSelectionAllowed'))
        minimum = integer(section.get('minNumOfSelectionAllowed'), fallback=0 if selection == 3 else None)
        if maximum is not None and minimum is not None and maximum < minimum:
            raise invalid('inverted combo selection limits')
        alternatives = []
        for entry in array(section.get('comboSectionSaleItems')):
            entry = mapping(entry)
            item_id = source_id(entry.get('saleItemId'))
            target = items.get(item_id)
            if target is None or item_id == source_id(item['id']):
                raise invalid(f'broken or self-referencing combo item {item_id}')
            target_price = prices(target)
            alternatives.append({'item_id': item_id, 'name': label(target.get('name')),
                                 'default': flag(entry, 'preSelected'), 'candidate_price': target_price})
        # Native dialogs verified variable additive rice and exactly-two included
        # choices. Keep a different rule or priced shape pending.
        simple_choices = bool(alternatives) and all(
            ch['candidate_price']['base_price_cents'] is not None
            and not ch['candidate_price']['absolute_size_prices']
            and not any(items[ch['item_id']].get(k) for k in ('options', 'comboSections', 'properties'))
            for ch in alternatives)
        rice = (selection, pricing, minimum, maximum) == (3, 1, 0, 1)
        included = (selection, pricing, minimum, maximum) == (1, 3, 2, 2) and all(
            ch['candidate_price']['base_price_cents'] == 0 for ch in alternatives)
        verified = simple_choices and (rice or included)
        for choice in alternatives:
            candidate = choice.pop('candidate_price')
            choice['additive_price_cents'] = candidate['base_price_cents'] if verified else None
        groups.append({'id': key, 'kind': 'combo', 'name': label(section.get('name')),
                       'selection_rule': selection, 'price_rule': pricing, 'min': minimum, 'max': maximum,
                       'repeated_items': flag(section, 'allowRepeatedItems'), 'choices': alternatives,
                       'rules_verified': verified})
    return groups


def parse_menu(source):
    source = mapping(source)
    if source.get('successful') is not True:
        raise invalid('unsuccessful menu response')
    categories = index(source.get('menuCategories'))
    groups = index(source.get('groups'))
    items = index([row for category in categories.values() for row in array(category.get('saleItems'))],
                  repeated=True)
    if not categories or not items:
        raise MealKeywayError('empty_menu')
    categories_out, normalized = {}, {}
    visible = set()
    for key, row in categories.items():
        category_opts = choices(row.get('options'))
        group_id = row.get('groupId')
        if group_id:
            group_id = source_id(group_id)
            if group_id not in groups:
                raise invalid(f'missing schedule group {group_id}')
        hidden = flag(row, 'hiddenCategory')
        memberships = []
        for item_id, item in index(row['saleItems']).items():
            item_type = item.get('itemType')
            if item_type not in ('SALE_ITEM', 'COMBO_SALE_ITEM'):
                raise invalid(f'unrecognized item type {item_type}')
            if item_id not in normalized:
                normalized[item_id] = {**prices(item), 'id': item_id, 'name': label(item.get('name')),
                                       'source_names': item['name'], 'description': item.get('description'),
                                       'secondary_description': item.get('otherDescription'),
                                       'type': item_type, 'combo_type': item.get('comboType'),
                                       'hidden': flag(item, 'hiddenItem'), 'disabled': flag(item, 'disabled'),
                                       'sold_out': flag(item, 'soldOut'), 'out_of_stock': flag(item, 'outOfStock'),
                                       'min_order_quantity': integer(item.get('minOrderQuantity')),
                                       'properties': array(item.get('properties', [])), 'memberships': []}
            entry = normalized[item_id]
            options = choices(item.get('options'))
            combo = combo_groups(item, items)
            maximum = integer(item.get('maxNumOfItemOptionAllowed'))
            option_groups = list(combo)
            for kind, group_choices in (('item', options), ('category', category_opts)):
                if group_choices:
                    option_groups.append({'id': item_id if kind == 'item' else key, 'kind': kind,
                                          'name': 'Option', 'min': 0, 'max': maximum or None,
                                          'source_max': maximum,
                                          'choices': group_choices})
            complete = (not entry['properties'] and all(group['rules_verified'] for group in combo)
                        and (not options or not category_opts)
                        and all(group['max'] == 1 and not any(choice['sub_options'] for choice in group['choices'])
                                for group in option_groups if group['kind'] != 'combo'))
            entry['memberships'].append({'category_id': key, 'groups': option_groups, 'options_complete': complete})
            memberships.append(item_id)
            if not hidden and not entry['hidden']:
                visible.add(item_id)
        categories_out[key] = {'id': key, 'name': label(row.get('name')), 'source_names': row['name'],
                               'description': row.get('description'), 'hidden': hidden, 'group_id': group_id,
                               'category_hours': row.get('categoryHours'), 'pickup_hours': row.get('pickUpOpenTimeRange'),
                               'disabled_date_ids': array(row.get('disableDateIds', [])), 'item_ids': memberships}
    return {'categories': categories_out, 'items': normalized, 'catalog_item_ids': sorted(visible),
            'declared_schedules': groups, 'disabled_dates': array(source.get('disableDates')),
            'source_available': flag(source, 'available')}


def parse_popularity(source, menu):
    popularity = []
    for entry in array(source):
        entry = mapping(entry)
        item_id = source_id(entry.get('saleItemId'))
        category_id = source_id(entry.get('categoryId'))
        category = menu['categories'].get(category_id)
        if category and item_id in category['item_ids'] and item_id in menu['catalog_item_ids']:
            popularity.append({'item_id': item_id, 'category_id': category_id, 'frequency': entry.get('frequency')})
    return popularity
