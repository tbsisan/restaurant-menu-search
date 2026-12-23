"""Decode Owner's Astro source and resolve one location/menu's catalog graph."""
from __future__ import annotations

from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from owner_contract import OwnerError, host_key, native_id, normalized_address, required_text, storefront_url

DISPLAY_TYPES = ('single-select', 'multi-select', 'custom', 'pizza-topping')
FLAGS = ('hidden', 'visible', 'available', 'soldOut', 'isHidden', 'isAvailable', 'isSoldOut', 'status')


# Facts added after captures already existed; an older capture may lack them, not contradict them.
ADDED_FIELDS = ('unlisted_items', 'catering_menu_available', 'special_hours')


def matches_source(capture, expected):
    return all(capture.get(key) == value or key in ADDED_FIELDS and key not in capture for key, value in expected.items())


def invalid(detail):
    return OwnerError('unsupported_source_schema', detail)


def mapping(value, label):
    if not isinstance(value, dict):
        raise invalid(f'expected object: {label}')
    return value


def array(value, label):
    if not isinstance(value, list):
        raise invalid(f'expected array: {label}')
    return value


def decode_astro(node):
    if node == [0]:  # Astro writes an undefined value this way.
        return None
    if not isinstance(node, list) or len(node) != 2 or type(node[0]) is not int:
        raise invalid('malformed Astro node')
    tag, value = node
    if tag == 0:
        if isinstance(value, dict):
            return {key: decode_astro(child) for key, child in value.items()}
        if value is None or isinstance(value, (str, bool, int, float)):
            return value
    if tag == 1 and isinstance(value, list):
        return [decode_astro(child) for child in value]
    raise invalid('unsupported Astro tag or payload')


def unpack(envelope):
    mapping(envelope, 'source envelope')
    if envelope.get('ownerFooter') is not True:
        raise OwnerError('unsupported_storefront', 'Owner attribution missing')
    url = storefront_url(envelope.get('documentUrl'))
    try:
        props = {k: decode_astro(v) for k, v in mapping(envelope.get('props'), 'Astro props').items()}
        return url, props['brandData'], props['pageData']['pageInterface']['data']
    except (KeyError, TypeError, RecursionError):
        raise invalid('missing or malformed MenuIsland content') from None


def index(value, label):
    indexed = {}
    for row in array(value, label):
        key = native_id(mapping(row, label).get('id'))
        if key in indexed:
            raise invalid(f'duplicate source ID in {label}')
        indexed[key] = row
    return indexed


def location_listing(brand):
    result = []
    for key, row in index(brand.get('locations'), 'locations').items():
        address = mapping(row.get('address'), 'location address')
        result.append({
            'location_id': key, 'name': required_text(row.get('name')),
            'full_display_name': row.get('fullDisplayName'),
            'slug': native_id(row.get('slug')), 'street_address': required_text(address.get('street')),
            'city': required_text(address.get('city')), 'state': required_text(address.get('state')),
            'postal_code': required_text(address.get('zip')), 'unit': address.get('unit'),
            'timezone': required_text(row.get('localTimezone')),
            'pickup_enabled': (row.get('orderTypes') or {}).get('pickup', {}).get('enabled') is True,
            'status': row.get('status'),
        })
    return result


def choose_location(locations, *, address, city=None, location_id=None):
    def matches(row):
        return (
            (location_id is None or row['location_id'] == location_id)
            and normalized_address(row['street_address']) == normalized_address(address)
            and (not city or normalized_address(row['city']) == normalized_address(city))
        )
    result = [row for row in locations if matches(row)]
    if len(result) != 1:
        raise OwnerError('identity_mismatch', 'expected one matching physical location')
    return result[0]


def reference_list(value, entities, label):
    keys = [native_id(key) for key in array(value, label)]
    if len(keys) != len(set(keys)) or any(key not in entities for key in keys):
        raise invalid(f'broken or duplicate reference: {label}')
    return keys


def integer(value, label, *, allow_negative=False):
    if type(value) is not int or (not allow_negative and value < 0):
        raise invalid(f'invalid integer: {label}')
    return value


def limits(row):
    if 'min' not in row or 'max' not in row:
        raise invalid('missing modifier limits')
    low = integer(row['min'], 'modifier min')
    high = row['max']
    if high is not None and integer(high, 'modifier max') < low:
        raise invalid('modifier max below min')
    return {'minimum': low, 'maximum': high}


def flags(row):
    return {key: row[key] for key in FLAGS if key in row}


def declared_hours(row):
    value = row.get('hours')
    return mapping(value, 'declared hours') if value is not None else None


def parse_menu(envelope, *, location, menu_id=None, requested_url=None):
    url, brand, data = unpack(envelope)
    domain = required_text(brand.get('domain'))
    if host_key(url) != host_key('https://' + domain) or (requested_url and host_key(url) != host_key(requested_url)):
        raise OwnerError('identity_mismatch', 'Owner storefront host')
    matches = [row for row in location_listing(brand) if row == location]
    if len(matches) != 1 or not location['pickup_enabled']:
        raise OwnerError('identity_mismatch', 'selected pickup location missing from source')
    scopes = [
        row for row in array(data.get('allBrandMenusByLocation'), 'location menus')
        if mapping(row, 'location menus').get('locationId') == location['location_id']
    ]
    if len(scopes) != 1:
        raise OwnerError('identity_mismatch', 'selected location absent or ambiguous in the menu document')
    scope = scopes[0]
    menus = index(scope.get('menus'), 'menus')
    if menu_id is None and len(menus) == 1:
        menu_id = next(iter(menus))
    if menu_id not in menus:
        raise OwnerError('unverified_menu_scope', 'expected one identified menu')
    menu = menus[menu_id]
    merchant = mapping(brand.get('brand'), 'brand')
    currency = mapping(merchant.get('paymentDetails'), 'brand currency').get('currency')
    if currency != 'USD':
        raise invalid('unsupported currency')
    try:
        ZoneInfo(location['timezone'])
    except (ValueError, ZoneInfoNotFoundError):
        raise invalid('unknown source timezone') from None
    identity = {
        'storefront': 'https://' + host_key(url), 'source_url': url,
        'merchant_id': native_id(merchant.get('id')), 'merchant_name': required_text(merchant.get('name')),
        'location_id': location['location_id'], 'location_name': location['name'],
        'street_address': location['street_address'], 'city': location['city'], 'state': location['state'],
        'postal_code': location['postal_code'], 'timezone': location['timezone'],
        'currency': currency, 'menu_id': menu_id, 'menu_name': required_text(menu.get('name')),
    }
    graph = normalize_graph(menu)
    extra_location_items, catalog = [], {}
    if scope.get('itemCatalog') is not None:
        catalog = index(scope['itemCatalog'], 'location item catalog')
        ordinary = index(menu['items'], 'menu items')
        if any(catalog.get(key) != row for key, row in ordinary.items()):
            raise invalid('location and menu catalog disagree')
        extra_location_items = [key for key in catalog if key not in ordinary]
    # The location catalog spans every menu, so an item missing from this one belongs to
    # another (usually catering) or to a section the site is not showing.
    unlisted = [{'item_id': key, 'name': catalog[key].get('name'), 'price_cents': catalog[key].get('amount')}
                for key in extra_location_items]
    listing = next((row for row in brand['locations'] if row.get('id') == location['location_id']), {})
    return {
        'identity': identity, 'menu_type': menu.get('type'), 'declared_hours': declared_hours(menu),
        'known_location_ids': [row['location_id'] for row in location_listing(brand)],
        'known_menu_ids': list(menus), 'unscoped_location_item_ids': extra_location_items, 'unlisted_items': unlisted,
        'catering_menu_available': listing.get('hasAvailableCateringMenu'), 'special_hours': listing.get('specialHours'),
        'service_fee': (scope.get('serviceFee') or {}).get('pickup'),
        **graph,
    }


def topping_portions(row, variations, parent_types):
    """Observed Full/Left/Right model. Portion prices replace the choice charge."""
    if len(variations) != 1 or 'pizza-topping' not in parent_types:
        return None
    group = variations[0]
    if not isinstance(group, dict) or type(group.get('available')) is not bool:
        return None
    determines_price = group.get('determinesPrice')
    options = group.get('variations')
    if type(determines_price) is not bool or not isinstance(options, list) or len(options) != 3:
        return None
    if not all(isinstance(option, dict) for option in options):
        return None
    if [option.get('name') for option in options] != ['Full', 'Left', 'Right']:
        return None
    for index, option in enumerate(options):
        if (type(option.get('available')) is not bool or option.get('default') is not (index == 0)
                or type(option.get('amount')) is not int or option['amount'] < 0):
            return None
    if determines_price and (options[0]['amount'] != row['amount'] or parent_types != {'pizza-topping'}):
        return None
    if not determines_price and (row['amount'] != 0 or any(option['amount'] for option in options)):
        return None
    return {
        'name': group.get('name'), 'available': group['available'],
        'price_mode': 'replaces_choice_charge' if determines_price else 'choice_charge',
        'choices': [{'name': option['name'], 'available': option['available'], 'default': option['default'],
                     'price_cents': option['amount']} for option in options],
    }


def normalize_graph(menu):
    raw_items = index(menu.get('items'), 'items')
    raw_groups = index(menu.get('modifierSets'), 'modifier groups')
    raw_choices = index(menu.get('modifiers'), 'modifier choices')
    raw_categories = index(menu.get('categories'), 'categories')
    categories, memberships = [], {key: [] for key in raw_items}
    for key, row in raw_categories.items():
        refs = reference_list(row.get('items'), raw_items, 'category items')
        categories.append({
            'category_id': key, 'name': required_text(row.get('name')),
            'description': row.get('description'), 'item_ids': refs,
            'declared_hours': declared_hours(row), 'source_flags': flags(row),
        })
        for item_id in refs:
            memberships[item_id].append(key)

    parent_types = {key: set() for key in raw_choices}
    group_choices = {}
    for key, row in raw_groups.items():
        refs = reference_list(row.get('modifiers'), raw_choices, 'group choices')
        group_choices[key] = refs
        for ref in refs:
            parent_types[ref].add(required_text(row.get('displayType')))

    choices, unresolved_choices = {}, set()
    for key, row in raw_choices.items():
        variations = array(row.get('variationGroups'), 'choice variation groups')
        portions = topping_portions(row, variations, parent_types[key]) if variations else None
        if variations and not portions:
            unresolved_choices.add(key)
        choices[key] = {
            'modifier_id': key, 'name': required_text(row.get('name')),
            'additive_price_cents': integer(row.get('amount'), 'choice price', allow_negative=True),
            'child_group_ids': reference_list(row.get('modifierSets'), raw_groups, 'child groups'),
            'source_variation_groups': variations, 'topping_portions': portions, 'topping': row.get('topping'),
            'source_flags': flags(row), **limits(row),
        }

    groups, unresolved_groups = {}, set()
    for key, row in raw_groups.items():
        refs = group_choices[key]
        defaults = reference_list(row.get('preselectedModifiers'), set(refs), 'group defaults')
        display = required_text(row.get('displayType'))
        rules = limits(row)
        caps = [choices[choice]['maximum'] for choice in refs]
        impossible_minimum = None not in caps and rules['minimum'] > sum(caps)
        if (display not in DISPLAY_TYPES or (rules['maximum'] is not None and len(defaults) > rules['maximum'])
                or impossible_minimum):
            unresolved_groups.add(key)
        groups[key] = {
            'modifier_group_id': key, 'name': required_text(row.get('name')), 'display_type': display,
            'choice_ids': refs, 'default_choice_ids': defaults, **rules,
        }

    resolved, visiting = {}, set()

    def resolved_group(key):
        if key in visiting:
            raise invalid('recursive modifier group cycle')
        if key not in resolved:
            visiting.add(key)
            supported = key not in unresolved_groups
            for modifier_id in groups[key]['choice_ids']:
                if modifier_id in unresolved_choices:
                    supported = False
                for child in choices[modifier_id]['child_group_ids']:
                    if not resolved_group(child):
                        supported = False
            visiting.remove(key)
            resolved[key] = supported
        return resolved[key]

    try:
        for key in groups:
            resolved_group(key)
    except RecursionError:
        raise invalid('modifier graph exceeds supported recursion depth') from None

    items = []
    for key, row in raw_items.items():
        refs = reference_list(row.get('modifierSets'), raw_groups, 'item groups')
        variations = array(row.get('variationGroups'), 'item variation groups')
        derived = mapping(row.get('derivedPrice'), 'display price')
        variable = derived.get('hasVariablePricing')
        if type(variable) is not bool:
            raise invalid('invalid derived display price')
        items.append({
            'item_id': key, 'slug': native_id(row.get('slug')), 'name': required_text(row.get('name')),
            'description': row.get('description'), 'category_ids': memberships[key],
            'price_cents': integer(row.get('amount'), 'item base price'),
            'display_price_cents': integer(derived.get('amount'), 'item display price'),
            'variable_display_price': variable, 'source_flags': flags(row), 'upsell': row.get('upsell'),
            'group_ids': refs, 'source_variation_groups': variations,
            'options_complete': not variations and all(resolved[group] for group in refs),
        })
    popularity = menu.get('mostOrderedItems')
    return {
        'categories': categories, 'items': items, 'modifier_groups': groups, 'modifier_choices': choices,
        'popularity': popularity if isinstance(popularity, dict) else {},
        'eligible_item_ids': [row['item_id'] for row in items if row['category_ids']],
    }
