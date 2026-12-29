"""Offline Slice core-v3 legacy extraction; no requests, browser or file writes.

Parsed data is not a verified pickup capture. Source identity/inventory checks
are separate from the worker's fulfillment, artifact and freshness validation.
"""
from collections import Counter
import copy
from decimal import Decimal
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bs4 import BeautifulSoup

from menu_ratings import slice_restaurant_rating
from slice_contract import (CAPTURE_SCHEMA_VERSION, SOURCE_SCHEMA, SliceContractError,
                            canonical_url, stable_id, validate_identity, web_slug)


class SliceDataError(SliceContractError):
    """Stable local codes only; never include source bodies or application keys."""


def clean(value):
    return ' '.join(value.split())


def text(value, *, empty=False):
    if empty and value is None:
        return ''
    if not isinstance(value, str) or not empty and not clean(value):
        raise SliceDataError('invalid_text')
    return clean(value)


def ident(value):
    return stable_id(str(value) if type(value) is int else value)


def fields(row, allowed, required=()):
    if not isinstance(row, dict) or not set(required) <= row.keys():
        raise SliceDataError('missing_source_fields')
    if row.keys() - set(allowed):
        raise SliceDataError('unsupported_source_fields')
    return row


def schedule_rules(rules):
    if not isinstance(rules, list): raise SliceDataError('unsupported_category_schedule')
    for rule in rules:
        fields(rule, {'dayOfWeek', 'startTime', 'endTime'}, {'dayOfWeek', 'startTime', 'endTime'})
        if rule['dayOfWeek'] not in ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday') or any(
                not isinstance(rule[k], str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', rule[k]) for k in ('startTime', 'endTime')):
            raise SliceDataError('unsupported_category_schedule')
    return copy.deepcopy(rules)


def index(rows):
    if not isinstance(rows, list):
        raise SliceDataError('invalid_source_list')
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise SliceDataError('invalid_source_row')
        key = ident(row.get('id'))
        if key in result:
            raise SliceDataError('duplicate_source_id')
        result[key] = row
    return result


def references(values):
    if not isinstance(values, list):
        raise SliceDataError('missing_references')
    keys = [ident(v) for v in values]
    if len(keys) != len(set(keys)):
        raise SliceDataError('duplicate_reference')
    return keys


def cents(value, *, decimal_string=False, additive=False):
    if decimal_string:
        if not isinstance(value, str) or not re.fullmatch(r'\d+(?:\.\d{1,2})?', value):
            raise SliceDataError('invalid_price')
        return int(Decimal(value) * 100)
    if type(value) is not int or not additive and value < 0:
        raise SliceDataError('invalid_price')
    return value


def money(value):
    return format(Decimal(value) / 100, '.2f')


def flag(row, key):
    value = row.get(key)
    if key in row and type(value) is not bool:
        raise SliceDataError('invalid_source_flag')
    return value


def _json_pairs(values):
    result = {}
    for key, item in values:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = item
    return result


def _json_constant(_):
    raise ValueError('non-finite number')


def strict_json(value):
    try:
        return json.loads(value, object_pairs_hook=_json_pairs, parse_constant=_json_constant)
    except (ValueError, TypeError):
        raise SliceDataError('malformed_json') from None


def assignment(script, variable):
    raw = script.get_text()
    match = re.match(r'\s*window\.' + re.escape(variable) + r'\s*=\s*', raw)
    if not match:
        raise SliceDataError('unsupported_embedded_state')
    decoder = json.JSONDecoder(object_pairs_hook=_json_pairs, parse_constant=_json_constant)
    try:
        value, end = decoder.raw_decode(raw[match.end():])
    except ValueError:
        raise SliceDataError('malformed_json') from None
    if not isinstance(value, dict):
        raise SliceDataError('unsupported_embedded_state')
    remaining = raw[match.end() + end:].strip()
    allowed = {'__SLICE_BREAKPOINT_STATE__': str, '__SLICE_LOCALE__': str,
               '__SLICE_GPC_ENABLED__': bool, '__SLICE_CONSENT__': dict} if variable == '__SLICE_REDUX_STATE__' else {}
    seen = set()
    while remaining:
        if not remaining.startswith(';'):
            raise SliceDataError('unsupported_embedded_state')
        remaining = remaining[1:].strip()
        if not remaining:
            break
        extra = re.match(r'window\.([A-Z_]+)\s*=\s*', remaining)
        if extra is None or extra[1] not in allowed or extra[1] in seen:
            raise SliceDataError('unsupported_embedded_state')
        try:
            metadata, end = decoder.raw_decode(remaining[extra.end():])
        except ValueError:
            raise SliceDataError('malformed_json') from None
        if not isinstance(metadata, allowed[extra[1]]):
            raise SliceDataError('unsupported_embedded_state')
        seen.add(extra[1])
        remaining = remaining[extra.end() + end:].strip()
    return value


def document(html):
    if not isinstance(html, str) or not re.search(r'</html\s*>\s*$', html, re.I):
        raise SliceDataError('incomplete_document')
    return BeautifulSoup(html, 'html.parser')


def one(nodes, code):
    if len(nodes) != 1:
        raise SliceDataError(code)
    return nodes[0]


def _rendered_card(card):
    item_id = stable_id(card.get('id', '').removeprefix('productItem'))
    name = card.get('data-name', '')
    if not name.endswith('_wrapper'):
        raise SliceDataError('unsupported_rendered_card')
    price = one(card.select('[data-testid="menuProductPrice"]'), 'rendered_price_missing').get_text()
    match = re.fullmatch(r'\s*\$\s*(\d+(?:,\d{3})*\.\d{2})\s*', price)
    if not match:
        raise SliceDataError('unsupported_rendered_price')
    descriptions = card.select('[data-testid="menuProductDescription"]')
    if len(descriptions) > 1:
        raise SliceDataError('ambiguous_rendered_description')
    return {'item_id': item_id, 'name': text(name.removesuffix('_wrapper')),
            'description': text(descriptions[0].get_text(' ', strip=True), empty=True) if descriptions else '',
            'price_cents': cents(match[1].replace(',', ''), decimal_string=True)}


def rendered_snapshot(html, response_url):
    """Read stable DOM attributes; account for every card, including repeats."""
    soup = document(html)
    if soup.find(string=lambda s: s and s.strip().startswith('V2 Preview Mode:')):
        raise SliceDataError('unsupported_source_schema')
    name = one(soup.select('[data-name="shop-name"]'), 'rendered_identity_missing')
    address = one(soup.select('address[data-name="shop-address"]'), 'rendered_identity_missing')
    categories, accounted = [], set()
    for node in soup.select('[data-name="menu-page-category"]'):
        heading = one(node.select('h2[data-name="category-title"]'), 'rendered_category_missing')
        section_id = stable_id(heading.get('id', '').removeprefix('categoryTitleFor'))
        cards = node.select('[data-type="menu-product-card"]')
        accounted.update(id(card) for card in cards)
        categories.append({'section_id': section_id, 'name': text(heading.get_text()),
                           'items': [_rendered_card(card) for card in cards]})
    promotional = []
    all_cards = soup.select('[id^="productItem"]')
    for card in all_cards:
        if id(card) not in accounted:
            if card.get('data-type') != 'featured-product-card' or card.find_parent(attrs={'data-name': 'menu-page-category'}):
                raise SliceDataError('unaccounted_rendered_card')
            promotional.append(_rendered_card(card))
    return {'source_url': canonical_url(response_url), 'restaurant_name': text(name.get_text()),
            'address': text(address.get_text()), 'categories': categories, 'promotional_items': promotional,
            'card_instances_including_house_favorites': len(all_cards)}


def validate_rendered(catalog, snapshot):
    """Compare a saved/live DOM inventory. This does not verify fulfillment."""
    if not isinstance(snapshot, dict) or canonical_url(snapshot.get('source_url')) != catalog['source_url']:
        raise SliceDataError('rendered_identity_mismatch')
    restaurant = catalog['restaurant']
    if 'restaurant_name' in snapshot and text(snapshot['restaurant_name']) != restaurant['name']:
        raise SliceDataError('rendered_identity_mismatch')
    if 'address' in snapshot:
        expected = ', '.join([restaurant['street_address'], restaurant['city'], restaurant['state'] + ' ' + restaurant['postal_code']])
        if clean(text(snapshot['address']).replace(',', ' ')).casefold() != clean(expected.replace(',', ' ')).casefold():
            raise SliceDataError('rendered_identity_mismatch')
    categories = snapshot.get('categories')
    if not isinstance(categories, list):
        raise SliceDataError('rendered_inventory_mismatch')
    sections = {s['section_id']: s for s in catalog['sections']}
    items = {i['item_id']: i for i in catalog['result']}
    observed = {}
    for category in categories:
        if not isinstance(category, dict):
            raise SliceDataError('rendered_inventory_mismatch')
        key = ident(category.get('section_id'))
        if key in observed or key not in sections or text(category.get('name')) != sections[key]['section']:
            raise SliceDataError('rendered_category_mismatch')
        members = category.get('items')
        if not isinstance(members, list):
            raise SliceDataError('rendered_inventory_mismatch')
        ids = []
        for card in members:
            if not isinstance(card, dict):
                raise SliceDataError('rendered_inventory_mismatch')
            item_id = ident(card.get('item_id'))
            if (item_id not in items or text(card.get('name')) != items[item_id]['name']
                    or text(card.get('description'), empty=True) != items[item_id]['description']
                    or cents(card.get('price_cents')) != items[item_id]['price_cents']):
                raise SliceDataError('rendered_item_or_price_mismatch')
            ids.append(item_id)
        if len(ids) != len(set(ids)) or set(ids) != set(sections[key]['item_ids']):
            raise SliceDataError('rendered_inventory_mismatch')
        observed[key] = True
    if set(observed) != set(sections):
        raise SliceDataError('rendered_inventory_mismatch')
    if 'promotional_items' in snapshot:
        if not isinstance(snapshot['promotional_items'], list):
            raise SliceDataError('rendered_inventory_mismatch')
        for card in snapshot['promotional_items']:
            if not isinstance(card, dict) or card.get('item_id') not in items:
                raise SliceDataError('unaccounted_rendered_card')
            product = items[card['item_id']]
            if (text(card.get('name')) != product['name'] or text(card.get('description'), empty=True) != product['description']
                    or cents(card.get('price_cents')) != product['price_cents']):
                raise SliceDataError('rendered_item_or_price_mismatch')
        if snapshot.get('card_instances_including_house_favorites') != sum(len(c['items']) for c in categories) + len(snapshot['promotional_items']):
            raise SliceDataError('rendered_inventory_mismatch')
    return catalog


def _availability(row):
    out = flag(row, 'isOutOfStock')
    until = row.get('outOfStockUntil')
    if until is not None and (not isinstance(until, str) or not until):
        raise SliceDataError('invalid_availability')
    return {'stock_status': 'unknown' if out is None else 'out_of_stock' if out else 'available',
            'out_of_stock_until': until, 'availability_verified': False,
            'source_availability': {k: row[k] for k in ('isOutOfStock', 'outOfStockUntil') if k in row}}


def _raw_product(row):
    fields(row, {'id', 'name', 'description', 'basePrice', 'image', 'isBestSeller', 'isFeatured', 'isLoyaltyReward', 'productTypes'},
           {'id', 'name', 'basePrice', 'productTypes'})
    if row.get('image') is not None and not isinstance(row['image'], str):
        raise SliceDataError('invalid_image')
    variants = []
    for key, variant in index(row['productTypes']).items():
        fields(variant, {'id', 'name', 'price'}, {'id', 'name', 'price'})
        price = cents(variant['price'], decimal_string=True)
        variants.append({'variant_id': key, 'name': text(variant['name']), 'price_cents': price,
                         'price_amount': money(price), 'price_basis': 'absolute_item_price', **_availability({}),
                         'option_capture_status': 'pending', 'option_groups': None})
    if not variants:
        raise SliceDataError('missing_variants')
    price = cents(row['basePrice'], decimal_string=True)
    if price != min(v['price_cents'] for v in variants):
        raise SliceDataError('base_price_mismatch')
    return {'item_id': ident(row['id']), 'name': text(row['name']), 'description': text(row.get('description'), empty=True),
            'price_cents': price, 'price_amount': money(price), 'price': '$' + money(price), 'currency': 'USD',
            'price_basis': 'starting_variant_price', 'image_url': row.get('image'), **_availability({}),
            'is_best_seller': flag(row, 'isBestSeller'), 'is_house_favorite': flag(row, 'isFeatured'),
            'is_loyalty_reward': flag(row, 'isLoyaltyReward'), 'variants': variants,
            'options_captured': False, 'option_capture_status': 'pending'}


def _apply_menu_state(product, row):
    fields(row, {'id', 'name', 'description', 'imageUrl', 'price', 'isBestSeller', 'isHouseFavorite', 'isOutOfStock', 'outOfStockUntil', 'variants'},
           {'id', 'name', 'price', 'variants'})
    if (text(row['name']) != product['name'] or text(row.get('description'), empty=True) != product['description']
            or cents(row['price']) != product['price_cents'] or row.get('imageUrl') != product['image_url']):
        raise SliceDataError('catalog_state_mismatch')
    for source, target in [('isBestSeller', 'is_best_seller'), ('isHouseFavorite', 'is_house_favorite')]:
        value = flag(row, source)
        if bool(value) != bool(product[target]):
            raise SliceDataError('catalog_state_mismatch')
    product.update(_availability(row))
    variants = index(row['variants'])
    if set(variants) != {v['variant_id'] for v in product['variants']}:
        raise SliceDataError('catalog_state_mismatch')
    for variant in product['variants']:
        current = variants[variant['variant_id']]
        fields(current, {'id', 'name', 'price', 'isOutOfStock', 'outOfStockUntil'}, {'id', 'name', 'price'})
        if text(current['name']) != variant['name'] or cents(current['price']) != variant['price_cents']:
            raise SliceDataError('catalog_state_mismatch')
        variant.update(_availability(current))


def parse_catalog(html, response_url, *, requested_url=None, expected_shop_id=None,
                  observed_at=None, include_ratings=True):
    """Extract the observed served document and check raw/normalized/DOM/JSON-LD.

    Hidden rows survive separately; no unknown schema falls back to JSON-LD.
    A valid result always remains unverified fulfillment / incomplete capture.
    """
    source_url = canonical_url(response_url)
    if requested_url is not None and source_url != canonical_url(requested_url):
        raise SliceDataError('identity_mismatch')
    slug = web_slug(source_url)
    soup = document(html)
    if soup.find(string=lambda s: s and s.strip().startswith('V2 Preview Mode:')):
        raise SliceDataError('unsupported_source_schema')
    canonical = one(soup.select('link[rel="canonical"]'), 'missing_canonical_url')
    if canonical_url(canonical.get('href')) != source_url:
        raise SliceDataError('identity_mismatch')
    env = assignment(one([s for s in soup.find_all('script') if re.match(r'\s*window\.env\s*=', s.get_text())], 'unsupported_source_schema'), 'env')
    if env.get('ENABLE_MENU_V2') != 'false':
        raise SliceDataError('unsupported_source_schema')
    if soup.select_one('[data-testid="menuStrikethroughPrice"]'):
        # Observed original/discounted presentation needs explicit promotion
        # semantics; never publish a coerced list price as the pickup price.
        raise SliceDataError('unsupported_promotional_pricing')
    state = assignment(one(soup.select('script#state'), 'unsupported_source_schema'), '__SLICE_REDUX_STATE__')
    try:
        shop_record = state['shop']['shops'][slug]
        raw_record = state['menus']['menus'][slug]
        normalized = state['menus']['menuStates'][slug]
        if shop_record['status'] != 'success' or raw_record['status'] != 'success':
            raise SliceDataError('catalog_not_ready')
        shop = shop_record['value']
        location, identifiers = shop['location'], shop['identifiers']
        restaurant = {'shop_id': ident(identifiers['shopId']), 'web_slug': identifiers['webSlug'], 'source_url': source_url,
                      'name': text(shop['name']), 'street_address': text(location['address']), 'city': text(location['city']),
                      'state': text(location['shopState']), 'postal_code': text(location['zipcode'])}
        validate_identity(restaurant, source_url, expected_shop_id=expected_shop_id)
        if include_ratings:
            restaurant.update(slice_restaurant_rating(state, identifiers, observed_at))
        zone = shop['timezoneIdentifier']
        ZoneInfo(zone)
        raw_categories = index(raw_record['value']['categories'])
        mounted_categories = index(normalized['categories'])
    except (KeyError, TypeError, ZoneInfoNotFoundError, ValueError) as error:
        if isinstance(error, SliceContractError):
            raise
        raise SliceDataError('unsupported_catalog_state') from None
    if not raw_categories or shop.get('hasMenu') is not True:
        raise SliceDataError('empty_catalog')
    all_products, sections, hidden_sections, owners = {}, [], [], {}
    active_ids, hidden_ids = set(), set()
    for category_id, category in raw_categories.items():
        fields(category, {'id', 'name', 'description', 'isDisplayed', 'availabilities', 'shippingType', 'groupedProducts'},
               {'id', 'name', 'isDisplayed', 'availabilities', 'groupedProducts'})
        visible = flag(category, 'isDisplayed')
        schedules = category['availabilities']
        if not isinstance(schedules, list) or any(not isinstance(s, dict) for s in schedules):
            raise SliceDataError('unsupported_category_schedule')
        section = {'section_id': category_id, 'section': text(category['name']),
                   'description': text(category.get('description'), empty=True), 'is_displayed': visible,
                   'availabilities': copy.deepcopy(schedules), 'shipping_type': copy.deepcopy(category.get('shippingType')),
                   'item_ids': []}
        for item_id, raw in index(category['groupedProducts']).items():
            current = _raw_product(raw)
            for variant in current['variants']:
                variant_id = variant['variant_id']
                if variant_id in owners and owners[variant_id] != item_id:
                    raise SliceDataError('variant_owner_mismatch')
                owners[variant_id] = item_id
            if item_id in all_products:
                prior = all_products[item_id]
                if {k: v for k, v in prior.items() if k not in ('section_ids', 'section_id', 'section')} != current:
                    raise SliceDataError('conflicting_duplicate_product')
            else:
                all_products[item_id] = {**current, 'section_ids': [], 'section_id': category_id, 'section': section['section']}
            all_products[item_id]['section_ids'].append(category_id)
            section['item_ids'].append(item_id)
            (active_ids if visible else hidden_ids).add(item_id)
        (sections if visible else hidden_sections).append(section)
    if not active_ids:
        raise SliceDataError('empty_catalog')
    # The embedded normalized state must account for every displayed category/id.
    if set(mounted_categories) != {s['section_id'] for s in sections}:
        raise SliceDataError('catalog_state_mismatch')
    applied = {}
    for section in sections:
        category = mounted_categories[section['section_id']]
        fields(category, {'id', 'name', 'description', 'items', 'schedules'}, {'id', 'name', 'items'})
        if text(category['name']) != section['section'] or text(category.get('description'), empty=True) != section['description']:
            raise SliceDataError('catalog_state_mismatch')
        if 'schedules' in category:
            schedules = schedule_rules(category['schedules'])
            if schedules != [{k: v for k, v in r.items() if k != 'id'} for r in section['availabilities']]:
                raise SliceDataError('category_schedule_mismatch')
            section['source_normalized_schedules'] = copy.deepcopy(schedules)
        members = index(category['items'])
        if set(members) != set(section['item_ids']):
            raise SliceDataError('catalog_state_mismatch')
        for item_id, row in members.items():
            if item_id in applied and row != applied[item_id]:
                raise SliceDataError('conflicting_duplicate_product')
            _apply_menu_state(all_products[item_id], row)
            applied[item_id] = row
    result = [p for key, p in all_products.items() if key in active_ids]
    catalog = {'schema_version': CAPTURE_SCHEMA_VERSION, 'platform': 'slice', 'source_schema': SOURCE_SCHEMA,
               'source_url': source_url, 'restaurant': restaurant, 'timezone': zone,
               'order_mode': None, 'order_mode_verified': False, 'complete': False,
               'sections': sections, 'hidden_sections': hidden_sections, 'result': result,
               'hidden_result': [p for key, p in all_products.items() if key in hidden_ids - active_ids],
               'inventory': {'scope': 'active_menu', 'products': len(result), 'variants': sum(len(p['variants']) for p in result),
                             'categories': len(sections), 'hidden_categories': len(hidden_sections),
                             'hidden_products': len(hidden_ids - active_ids), 'restaurant_complete': False,
                             'daypart_rules_present': any(s['availabilities'] for s in sections + hidden_sections),
                             'category_fulfillment_rules_present': any(s['shipping_type'] is not None for s in sections + hidden_sections)},
               'source_fulfillment': copy.deepcopy(state.get('order', {})),
               'source_identity': copy.deepcopy(identifiers)}
    _validate_jsonld(catalog, soup)
    snapshot = rendered_snapshot(html, source_url)
    validate_rendered(catalog, snapshot)
    catalog['promotional_items'] = snapshot['promotional_items']
    catalog['validation'] = {'raw_and_normalized_agree': True, 'jsonld_agrees': True,
                             'document_dom_agrees': True, 'fulfillment_verified': False}
    return catalog


def _check_api_availability(row, expected):
    unavailable = flag(row, 'unavailable')
    status = expected.get('stock_status')
    if unavailable is not None and status in ('available', 'out_of_stock') and unavailable != (status == 'out_of_stock'):
        raise SliceDataError('availability_changed')


def _validate_jsonld(catalog, soup):
    blocks = [strict_json(s.get_text()) for s in soup.select('script[type="application/ld+json"]')]
    ld = one([b for b in blocks if isinstance(b, dict) and b.get('@type') == 'Restaurant'], 'missing_restaurant_jsonld')
    r = catalog['restaurant']
    try:
        address = ld['address']
        if (canonical_url(ld['@id']) != catalog['source_url'] or text(ld['name']) != r['name']
                or [text(address[k]) for k in ('streetAddress', 'addressLocality', 'addressRegion', 'postalCode')]
                != [r[k] for k in ('street_address', 'city', 'state', 'postal_code')]
                or address.get('addressCountry') != 'US'):
            raise SliceDataError('jsonld_identity_mismatch')
        actual = Counter()
        for section in ld['hasMenu']['hasMenuSection']:
            for item in section['hasMenuItem']:
                if item['offers']['priceCurrency'] != 'USD':
                    raise SliceDataError('unsupported_currency')
                actual[(text(section['name']), text(item['name']), text(item.get('description'), empty=True),
                        cents(item['offers']['price'], decimal_string=True))] += 1
    except (KeyError, TypeError):
        raise SliceDataError('unsupported_jsonld_menu') from None
    products = {p['item_id']: p for p in catalog['result']}
    expected = Counter((s['section'], products[key]['name'], products[key]['description'], products[key]['price_cents'])
                       for s in catalog['sections'] for key in s['item_ids'])
    if actual != expected:
        raise SliceDataError('jsonld_inventory_mismatch')


def parse_options(payload, product, shop_id):
    """Resolve a whole product's variant/group/choice graph, without defaults.

    Explicit empty addon lists establish optionless variants. Missing references,
    extra/unreferenced records and unknown semantics never become empty options.
    """
    if not isinstance(product, dict) or not isinstance(product.get('variants'), list):
        raise SliceDataError('invalid_expected_product')
    stable_id(product.get('item_id'))
    text(product.get('name'))
    if not isinstance(product.get('description'), str):
        raise SliceDataError('invalid_expected_product')
    cents(product.get('price_cents'))
    references(product.get('section_ids'))
    expected_variants = {}
    for variant in product['variants']:
        if not isinstance(variant, dict):
            raise SliceDataError('invalid_expected_product')
        key = stable_id(variant.get('variant_id'))
        if key in expected_variants:
            raise SliceDataError('duplicate_variant')
        text(variant.get('name'))
        cents(variant.get('price_cents'))
        expected_variants[key] = variant
    if isinstance(payload, (str, bytes)):
        payload = strict_json(payload)
    fields(payload, {'shopId', 'productTypes', 'relationships'}, {'shopId', 'productTypes', 'relationships'})
    if ident(payload['shopId']) != stable_id(shop_id):
        raise SliceDataError('identity_mismatch')
    relations = fields(payload['relationships'], {'categories', 'products', 'addons', 'selections'}, {'categories', 'products'})
    source_variants = index(payload['productTypes'])
    # Observed optionless encoding: the server omits BOTH empty relation tables
    # and ALL addon links. Partial omission in an otherwise linked graph is still
    # malformed. Production receipts additionally require a zero-choice native UI.
    omitted_empty = ('addons' not in relations and 'selections' not in relations and bool(source_variants) and
                     all('addonIds' not in v for v in source_variants.values()))
    if not omitted_empty and not {'addons', 'selections'} <= relations.keys():
        raise SliceDataError('missing_source_fields')
    categories, products = index(relations['categories']), index(relations['products'])
    groups, choices = index(relations.get('addons', [])), index(relations.get('selections', []))
    item_id = stable_id(product['item_id'])
    if set(products) != {item_id}:
        raise SliceDataError('product_relationship_mismatch')
    raw = fields(products[item_id], {'id', 'code', 'name', 'description', 'price', 'image', 'categoryId', 'productTypeIds', 'isBestSeller', 'isFeatured', 'isDealsExempt', 'unavailable'},
                 {'id', 'name', 'price', 'categoryId', 'productTypeIds'})
    if text(raw['name']) != product['name'] or text(raw.get('description'), empty=True) != product['description']:
        raise SliceDataError('product_changed')
    if cents(raw['price']) != product['price_cents']:
        raise SliceDataError('price_changed')
    flag(raw, 'isBestSeller')
    flag(raw, 'isFeatured')
    deals_exempt = flag(raw, 'isDealsExempt')
    _check_api_availability(raw, product)
    variants = source_variants
    if not variants or set(variants) != set(expected_variants) or set(references(raw['productTypeIds'])) != set(variants):
        raise SliceDataError('incomplete_variant_coverage')
    if not categories or ident(raw['categoryId']) not in categories:
        raise SliceDataError('category_relationship_mismatch')
    category_descriptions, category_availabilities = {}, {}
    for category_id, category in categories.items():
        if category.get('hidden') is True:
            raise SliceDataError('unsupported_hidden_category_detail')
        fields(category, {'id', 'name', 'description', 'productIds', 'availabilities'}, {'id', 'name', 'productIds'})
        if 'availabilities' in category:
            category_availabilities[category_id] = schedule_rules(category['availabilities'])
        if category_id not in product['section_ids'] or references(category['productIds']) != [item_id]:
            raise SliceDataError('category_relationship_mismatch')
        text(category['name'])
        if 'description' in category: category_descriptions[category_id] = text(category['description'], empty=True)
    group_refs, choice_refs, price_owners = set(), set(), {}
    normalized = []
    for variant_id, expected in expected_variants.items():
        variant = fields(variants[variant_id], {'id', 'name', 'price', 'productId', 'addonIds', 'unavailable'},
                         {'id', 'name', 'price', 'productId'} | (set() if omitted_empty else {'addonIds'}))
        if ident(variant['productId']) != item_id or text(variant['name']) != expected['name']:
            raise SliceDataError('variant_relationship_mismatch')
        if cents(variant['price']) != expected['price_cents']:
            raise SliceDataError('price_changed')
        _check_api_availability(variant, expected)
        addon_ids = [] if omitted_empty else references(variant['addonIds'])
        option_groups = []
        for group_id in addon_ids:
            if group_id not in groups:
                raise SliceDataError('broken_group_reference')
            group_refs.add(group_id)
            group = fields(groups[group_id], {'id', 'name', 'kind', 'limit', 'required', 'selectionIds'}, {'id', 'name', 'selectionIds'})
            topping = group.get('kind') == 2 and type(group.get('kind')) is int
            if 'kind' in group and not topping:
                raise SliceDataError('unsupported_group_kind')
            required = flag(group, 'required')
            limit = group.get('limit')
            if 'limit' in group and (type(limit) is not int or limit < 1):
                raise SliceDataError('unsupported_selection_rule')
            selection_ids = references(group['selectionIds'])
            if not selection_ids and required:
                raise SliceDataError('empty_required_group')
            entry = {'group_key': 'variant:' + variant_id + '/group:' + group_id, 'platform_group_id': group_id,
                     'group': text(group['name']), 'kind': 'topping' if topping else 'choices',
                     'required': bool(required), 'min_selections': 1 if required else 0, 'max_selections': limit,
                     'selection': 'single_select' if required and limit == 1 else 'multi_select',
                     'source_rules': {k: copy.deepcopy(group[k]) for k in ('kind', 'limit', 'required') if k in group},
                     'default_selection_known': False, 'price_basis': 'additive_modifier_charge', 'options': []}
            for selection_id in selection_ids:
                if selection_id not in choices:
                    raise SliceDataError('broken_choice_reference')
                choice_refs.add(selection_id)
                choice = fields(choices[selection_id], {'id', 'name', 'prices', 'unavailable'}, {'id', 'name', 'prices'})
                prices = index(choice['prices'])
                records = []
                for price_id, price in prices.items():
                    fields(price, {'id', 'price', 'kind'}, {'id', 'price'})
                    kind = price.get('kind')
                    if topping:
                        if type(kind) is not int or kind not in (2, 3, 4):
                            raise SliceDataError('unsupported_price_kind')
                        coverage = {2: 'left', 3: 'right', 4: 'whole'}[kind]
                    else:
                        if 'kind' in price:
                            raise SliceDataError('unsupported_price_kind')
                        coverage = 'whole'
                    value = cents(price['price'], additive=True)
                    records.append({'platform_price_id': price_id, 'price_cents': value, 'price_amount': money(value),
                                    'coverage': coverage, 'source_kind': kind, 'price_basis': 'additive_modifier_charge'})
                    # A price ID may be reused by a shared selection, but never
                    # assigned to a different selection elsewhere in the graph.
                    if price_id in price_owners and price_owners[price_id] != selection_id:
                        raise SliceDataError('price_owner_mismatch')
                    price_owners[price_id] = selection_id
                if sorted(p['coverage'] for p in records) != (['left', 'right', 'whole'] if topping else ['whole']):
                    raise SliceDataError('incomplete_price_coverage')
                whole = next(p for p in records if p['coverage'] == 'whole')
                unavailable = flag(choice, 'unavailable')
                entry['options'].append({'platform_option_id': selection_id, 'name': text(choice['name']),
                                         'price_cents': whole['price_cents'], 'price_amount': whole['price_amount'],
                                         'price_basis': 'additive_modifier_charge', 'price_records': records,
                                         'selected': None, 'available': None if unavailable is None else not unavailable,
                                         'availability_verified': False,
                                         'source_availability': {'unavailable': unavailable} if 'unavailable' in choice else {}})
            option_groups.append(entry)
        normalized.append({**copy.deepcopy(expected), 'source_availability': {
            **expected.get('source_availability', {}),
            **({'unavailable': flag(variant, 'unavailable')} if 'unavailable' in variant else {})},
            'price_basis': 'absolute_item_price', 'option_groups': option_groups,
            'option_capture_status': 'success' if option_groups else 'confirmed_optionless'})
    if group_refs != set(groups) or choice_refs != set(choices):
        raise SliceDataError('unreferenced_option_records')
    return {**copy.deepcopy(product), 'variants': normalized, 'options_captured': True,
            **({'empty_options_encoding': 'omitted_tables_and_links'} if omitted_empty else {}),
            **({'source_deals_exempt': deals_exempt} if 'isDealsExempt' in raw else {}),
            **({'source_category_descriptions': category_descriptions} if category_descriptions else {}),
            **({'source_category_availabilities': category_availabilities} if category_availabilities else {}),
            'source_product_unavailable': raw.get('unavailable'),
            'option_capture_status': 'success' if groups else 'confirmed_optionless',
            'option_scope': 'returned_legacy_variant_groups', 'conditional_choices_explored': False,
            'option_capture_method': 'slice_browser_session_core_v3'}
