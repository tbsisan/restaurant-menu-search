"""Offline decoder for the Heartland/Genius online-menu setup and stock projections."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlsplit

from menu_target_identity import normalized_address

PROVIDER = 'heartland'
SOURCE_SCHEMA = 'heartland-genius-setup-v1'
API_ORIGIN = 'https://online.hrpos.heartland.us'


class HeartlandError(ValueError):
    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(f'{code}: {detail}' if detail else code)


def storefront(url):
    try:
        parts = urlsplit(url)
        host = re.fullmatch(r'([a-z0-9-]+)\.hrpos\.heartland\.us', parts.hostname or '')
        valid = (parts.scheme == 'https' and host and host[1] != 'online'
                 and parts.port in (None, 443) and not (parts.username or parts.password)
                 and parts.path.rstrip('/') in ('', '/menu'))
    except (AttributeError, TypeError, ValueError):
        valid = False
    if not valid:
        raise HeartlandError('unsupported_storefront')
    return {'subdomain': host[1], 'url': f'https://{parts.hostname}/menu'}


def source_id(value):
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]*', value):
        return value
    raise HeartlandError('unsupported_setup_schema', 'invalid source ID')


def cents(value):
    try:
        amount = Decimal(str(value)) * 100
        if isinstance(value, bool) or not amount.is_finite() or amount != amount.to_integral_value():
            raise ValueError
        return int(amount)
    except (InvalidOperation, ValueError):
        raise HeartlandError('unsupported_setup_schema', 'invalid monetary amount') from None


def records(table, id_field):
    if not isinstance(table, dict):
        raise HeartlandError('unsupported_setup_schema', id_field)
    result = {}
    for key, row in table.items():
        if not isinstance(row, dict) or source_id(key) != source_id(row[id_field]):
            raise HeartlandError('unsupported_setup_schema', id_field)
        result[key] = row
    return result


def lookup(table, key, field):
    ref = source_id(key)
    if ref not in table:
        raise HeartlandError('broken_setup_reference', field + ' ' + ref)
    return table[ref]


def verify_identity(expected, location, native):
    observed = storefront(native['url'])
    if (observed != expected or str(location['Subdomain']).casefold() != expected['subdomain']
            or not native.get('genius')):
        raise HeartlandError('identity_mismatch', 'storefront/source')
    return {**observed, 'location_id': source_id(location['LocationID'])}


def name_key(value):
    if not isinstance(value, str) or not value.strip():
        raise HeartlandError('unsupported_setup_schema', 'empty category name')
    return ' '.join(value.casefold().split())


def select_group(groups, category_names):
    if not isinstance(category_names, list) or not category_names:
        raise HeartlandError('served_menu_unverified', 'native groups unavailable')
    native = [name_key(name) for name in category_names]
    matches = [key for key, row in groups.items() if
               [name_key(cat['name']) for cat in row['categories']] == native]
    if len(matches) != 1:
        raise HeartlandError('served_menu_unverified', 'native category order did not identify one group')
    return matches[0]


def stock_rows(source):
    try:
        if source['status'] != 'ok' or not isinstance(source['payload'], list):
            raise HeartlandError('unsupported_stock_schema')
        result = {}
        for row in source['payload']:
            item_id, kind, count = source_id(row['ItemID']), row['Type'], row['Stock']
            if type(kind) is not int or type(count) is not int or count < 0:
                raise HeartlandError('unsupported_stock_schema')
            key = kind, item_id
            value = {'source_type': kind, 'source_id': item_id, 'reported_count': count}
            if key in result and result[key] != value:
                raise HeartlandError('conflicting_stock_record')
            result[key] = value
        return list(result.values())
    except (KeyError, TypeError, AttributeError):
        raise HeartlandError('unsupported_stock_schema') from None


def sold_out_ingredient_ids(stock):
    # Wally's 2pc Chicken Lunch explicitly marked ingredient 4174905 out
    # of stock for this Type 1 response. Other types and missing rows
    # remain unresolved.
    return {row['source_id'] for row in stock
            if row['source_type'] == 1 and row['reported_count'] == 0}


def parse_setup(source):
    try:
        return _parse_setup(source)
    except (KeyError, TypeError, AttributeError, IndexError) as error:
        raise HeartlandError('unsupported_setup_schema', type(error).__name__) from None


def _parse_setup(source):
    if source['status'] != 'ok':
        raise HeartlandError('unsupported_setup_schema', 'source status')
    graph = source['setup']
    groups = records(graph['setupGroups'], 'groupId')
    sections = records(graph['setupSections'], 'sectionId')
    sizes = records(graph['setupSizes'], 'sizeId')
    items = records(graph['setupMenuItems'], 'itemId')
    templates = records(graph['setupMenuItemTemplates'], 'menuItemTemplateId')
    ingredients = records(graph['setupIngredients'], 'ingredientId')
    contexts = records(graph['setupContextMenuItems'], 'contextId')
    ingredient_contexts = records(graph['setupIngredientContextItems'], 'ingredientContextId')

    schedules = graph['setupSchedules']
    if not isinstance(schedules, list) or not groups or not items:
        raise HeartlandError('unsupported_setup_schema', 'empty or malformed graph')
    for row in schedules:
        lookup(groups, row['menuGroupId'], 'schedule group')
    parsed_groups = {}
    for group_id, group in groups.items():
        cats = []
        for section in lookup(graph['setupGroupSections'], group_id, 'group sections'):
            section_id = source_id(section)
            info = lookup(sections, section_id, 'section')
            ids = [source_id(ref) for ref in lookup(graph['setupSectionItems'], section_id, 'section items')]
            cats.append({'category_id': section_id, 'name': info['defaultName'], 'item_ids': ids,
                         'unresolved_item_ids': [ref for ref in ids if ref not in items],
                         'schedule': {key: info.get(key) for key in ('useDays', 'days')}})
        parsed_groups[group_id] = {'menu_id': group_id, 'name': group['defaultName'], 'categories': cats,
            'schedule': {key: group.get(key) for key in ('useDays', 'dayTimes', 'startDate', 'endDate')},
            'service_schedules': [row for row in schedules if str(row['menuGroupId']) == group_id]}

    parsed_items = {}
    for item_id, row in items.items():
        variants = []
        for size in row['sizes']:
            size_id = source_id(size['sizeInfo']['sizeId'])
            info = lookup(sizes, size_id, 'item size') | size['sizeInfo']
            variants.append({'size_id': size_id, 'name': info['defaultName'],
                             'absolute_price_cents': cents(size['price']),
                             'source_max_price_cents': cents(size['maxPrice']),
                             'source_default': size['isDefault']})
        options = []
        for template in row['modifiers']:
            template_id = source_id(template['menuItemTemplateId'])
            mod = lookup(templates, template_id, 'modifier template') | template
            choices = []
            for choice in mod['ingredients']:
                embedded = choice['ingredientInfo']
                ingredient_id = source_id(embedded['ingredientId'])
                info = lookup(ingredients, ingredient_id, 'ingredient') | embedded
                child = info.get('subMenuItemId')
                if child:
                    lookup(items, child, 'child item')
                joined_contexts = []
                for context in info.get('contextItems') or []:
                    inherited = lookup(ingredient_contexts, context['ingredientContextId'], 'ingredient context') | context
                    context_info = inherited['contextInfo']
                    ref = lookup(contexts, context_info['contextId'], 'context menu item') | context_info
                    joined_contexts.append(inherited | {'contextInfo': ref})
                choices.append({'option_id': ingredient_id, 'name': info['defaultName'],
                                'price_delta_cents': cents(choice['basePrice']),
                                'source_cached_price_cents': cents(choice['cachedPrice']),
                                'source_default': choice['defaultOn'], 'size_rules': choice['sizes'],
                                'child_item_id': source_id(child) if child else None,
                                'child_item_size_id': choice.get('subMenuItemSizeId'),
                                'contexts': joined_contexts})
            min_choice, max_choice = mod['minChoice'], mod['maxChoice']
            if not all(type(value) is int and value >= 0 for value in (min_choice, max_choice)):
                raise HeartlandError('unsupported_setup_schema', 'modifier selection')
            if max_choice and max_choice < min_choice:
                raise HeartlandError('unsupported_setup_schema', 'modifier selection range')
            options.append({'template_id': template_id, 'modifier_id': source_id(mod['modifierId']),
                'name': mod['defaultName'], 'min_choices': min_choice, 'max_choices': max_choice or None,
                'source_max_choices': max_choice, 'rules': {key: mod.get(key) for key in
                    ('type', 'showName', 'includedIngredients', 'allowDuplicateIngredients', 'allowSubstitutes',
                     'ingredientMultiplier', 'ingredientSegments', 'segmentMultiplier')},
                'choices': choices})
        parsed_items[item_id] = {'item_id': item_id, 'name': row['defaultName'],
            'description': row['defaultItemDescription'], 'base_price_cents': cents(row['basePrice']),
            'sizes': variants, 'option_groups': options, 'source_category_id': row.get('categoryId'),
            'source_flags': {key: row.get(key) for key in ('useDays', 'days', 'isManualPrice', 'weighted',
                'displayGroupId', 'tags', 'giftCard', 'isAlcohol', 'segmentPricing')}}
    return {'location': source['location'], 'groups': parsed_groups, 'items': parsed_items}


def check_address(native, street, city):
    address = (native.get('address') or '').splitlines()
    suffixes = {'rd', 'st', 'ave', 'hwy', 'blvd', 'dr'}
    observed = normalized_address(address[0]).split() if address else []
    expected = normalized_address(street).split()
    street_matches = (observed == expected or
                      len(observed) > 0 and observed[-1] in suffixes and observed[:-1] == expected or
                      len(expected) > 0 and expected[-1] in suffixes and expected[:-1] == observed)
    if (len(address) < 2 or not street_matches
            or not normalized_address(address[1]).startswith(normalized_address(city) + ' ')):
        raise HeartlandError('identity_mismatch', 'physical address')
