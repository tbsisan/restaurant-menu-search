"""Decode Clover's observed Next.js catalog without executing page scripts.

Supports JSON Flight models and model references, not the complete React Flight
protocol. Unrecognized or incomplete catalog structures fail explicitly.
"""
from __future__ import annotations

from collections import Counter
import copy
import hashlib
from html.parser import HTMLParser
import json
import re
from urllib.parse import parse_qs, urljoin, urlsplit

METHOD = 'clover-next-flight'
SCHEMA_VERSION = 3
SUPPORTED_SCHEMA_VERSIONS = (1, 2, 3)
GIFT_ITEM = 'GIFTCARD_ITEM'
GIFT_CATEGORY = 'GIFTCARD'
COLLECTIONS = {'items', 'categories', 'modifierGroups', 'modifiers'}
PUSH = re.compile(r'\b(?:self|window|globalThis)\.__next_f\.push\s*\(')
REFERENCE = re.compile(r'^\$([0-9a-f]+)(?::(.+))?$')


class CatalogError(ValueError):
    """Catalog identity/schema cannot safely be used."""


class CatalogNotReady(CatalogError):
    """The streamed catalog and rendered inventory do not yet agree."""


class UnsupportedCatalogError(CatalogError):
    """A valid-looking site representation needs a scraper update, not a proxy."""


def _reject_constant(value):
    raise CatalogError('Non-finite JSON number in Clover payload')


DECODER = json.JSONDecoder(parse_constant=_reject_constant)


def scripts_from_html(html):
    """Offline fixture/recovery helper; browser capture reads script text via DOM."""
    class Scripts(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.inside = False
            self.parts = []
            self.scripts = []
        def handle_starttag(self, tag, attrs):
            if tag == 'script':self.inside = True; self.parts = []
        def handle_data(self, data):
            if self.inside:self.parts.append(data)
        def handle_endtag(self, tag):
            if tag == 'script' and self.inside:
                text = ''.join(self.parts)
                if PUSH.search(text):self.scripts.append(text)
                self.inside = False
    parser = Scripts();parser.feed(html)
    return parser.scripts


def decode_records(scripts):
    if not isinstance(scripts, list) or any(not isinstance(s, str) for s in scripts):
        raise CatalogError('Invalid Flight script list')
    chunks = []
    for script in scripts:
        position = 0
        while match := PUSH.search(script, position):
            start = match.end()
            while start < len(script) and script[start].isspace():start += 1
            try:frame, position = DECODER.raw_decode(script, start)
            except json.JSONDecodeError as exc:
                raise CatalogNotReady('Incomplete or unsupported Flight frame') from exc
            if not isinstance(frame, list) or not frame or type(frame[0]) is not int:
                raise CatalogError('Invalid Flight frame')
            if frame[0] == 1:
                if len(frame) != 2 or not isinstance(frame[1], str):
                    raise CatalogError('Invalid Flight text frame')
                chunks.append(frame[1])
            elif frame[0] not in (0, 2):
                raise UnsupportedCatalogError('Unsupported Flight frame type')
    if not chunks:raise CatalogNotReady('No Clover Flight payload yet')
    records = {}
    for line in ''.join(chunks).splitlines():
        key, marker, value = line.partition(':')
        if not marker or not re.fullmatch('[0-9a-f]+', key):continue
        if value.startswith('T'):
            raise UnsupportedCatalogError('Unsupported raw Flight text record')
        if not value.startswith(('{', '[', '"')):continue  # imports/hints are not menu models
        try:parsed = json.loads(value, parse_constant=_reject_constant)
        except json.JSONDecodeError as exc:
            raise CatalogNotReady('Incomplete or unsupported Flight JSON model') from exc
        if key in records and records[key] != parsed:
            raise CatalogError('Conflicting Flight model IDs')
        records[key] = parsed
    return records


def _walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():yield from _walk(child)
    elif isinstance(value, list):
        for child in value:yield from _walk(child)


def _resolve(value, records, active=frozenset()):
    if isinstance(value, list):return [_resolve(v, records, active) for v in value]
    if isinstance(value, dict):return {k:_resolve(v, records, active) for k,v in value.items()}
    if not isinstance(value, str):return value
    if value.startswith('$$'):return value[1:]
    if value == '$undefined':return None
    match = REFERENCE.fullmatch(value)
    if not match:return value
    if value in active:raise CatalogError('Cyclic Flight model reference')
    if match[1] not in records:raise CatalogNotReady('Missing Flight model reference')
    result = records[match[1]]
    try:
        for part in (match[2] or '').split(':') if match[2] else []:
            if isinstance(result, list):result = result[3] if part == 'props' else result[int(part)]
            else:result = result[part]
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise CatalogError('Invalid Flight model reference path') from exc
    return _resolve(result, records, active | {value})


def _text(value, field):
    if not isinstance(value, str) or not value.strip():raise CatalogError('Missing '+field)
    return value


def _integer(value, field, *, signed=False):
    if type(value) is not int or (not signed and value < 0):raise CatalogError('Invalid '+field)
    return value


def _ids(value, field):
    if not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value):
        raise CatalogError('Invalid '+field)
    if len(set(value)) != len(value):raise CatalogError('Duplicate '+field)
    return value


def _index(rows, field):
    if not isinstance(rows, list):raise CatalogError('Invalid '+field)
    result = {}
    for row in rows:
        if not isinstance(row, dict):raise CatalogError('Invalid '+field+' row')
        key = _text(row.get('id'), field+' ID')
        if key in result:raise CatalogError('Duplicate '+field+' ID')
        result[key] = row
    return result


def money(cents, currency='USD'):
    amount = f'{cents // 100}.{cents % 100:02d}' if cents >= 0 else '-'+money(-cents, '').strip()
    return ('$' if currency == 'USD' else currency+' ' if currency else '')+amount


def _same_price(text, cents, currency):
    if not isinstance(text, str):return False
    # Rendered USD amounts may include grouping commas; compare exact cents.
    return text.replace(',', '') == money(cents, currency)


def extract_catalog(scripts, menu_url, source_url, *, schema_version=SCHEMA_VERSION):
    """Locate by shape, resolve model references, and bind to the merchant URL."""
    records = decode_records(scripts)
    candidates = [_resolve(node, records) for node in _walk(records) if COLLECTIONS <= node.keys()]
    if not candidates:raise CatalogNotReady('No Clover catalog model yet')
    canonical = {json.dumps(c, sort_keys=True, allow_nan=False):c for c in candidates}
    if len(canonical) != 1:raise CatalogError('Multiple different Clover catalogs')
    catalog = next(iter(canonical.values()))
    merchants = [_resolve(n['merchant'], records) for n in _walk(records)
                 if isinstance(n.get('merchant'), dict) and n['merchant'].get('slug')]
    identities = {tuple(_text(m.get(k), 'merchant '+k) for k in ('id', 'slug', 'defaultCurrency'))
                  for m in merchants}
    if len(identities) != 1:raise CatalogError('Missing or ambiguous Clover merchant')
    merchant = merchants[0]
    mid = _text(merchant.get('id'), 'merchant ID')
    slug = _text(merchant.get('slug'), 'merchant slug')
    currency = _text(merchant.get('defaultCurrency'), 'currency')
    if not re.fullmatch('[A-Z]{3}', currency):raise CatalogError('Invalid currency')
    resolved, requested = urlsplit(menu_url), urlsplit(source_url)
    host = slug+'.cloveronline.com'
    if resolved.scheme not in ('https', 'http') or resolved.hostname != host:
        raise CatalogError('Catalog merchant differs from resolved menu URL')
    if requested.hostname in ('clover.com', 'www.clover.com'):
        match = re.fullmatch(r'/online-ordering/([^/]+)/?', requested.path)
        # Legacy links can use the exact slug bound to the resolved host above.
        # Explicit slug=false links still require the merchant ID.
        slug_flags = parse_qs(requested.query, keep_blank_values=True).get('slug')
        allowed = (mid, slug) if slug_flags in (None, ['true']) else (mid,)
        if not match or match[1] not in allowed:
            raise CatalogError('Catalog merchant differs from requested Clover ID or slug')
    elif requested.hostname != host:
        raise CatalogError('Catalog merchant differs from requested merchant host')
    if any(n['merchantId'] != mid for n in _walk(records) if n.get('merchantId')):
        raise CatalogError('Conflicting page merchant IDs')
    identity = {k:merchant.get(k) for k in ('id', 'slug', 'name', 'defaultCurrency')}
    if schema_version >= 2:
        flags = [m.get('isEssentialMerchant') for m in merchants]
        if any(v is not None and type(v) is not bool for v in flags) or len(set(flags)) != 1:
            raise UnsupportedCatalogError('Ambiguous Clover modifier quantity capability')
        identity['is_essential'] = flags[0]
    return catalog, identity


def _fixed_variant(item, schema_version):
    """A size already named and priced on its own item card has no surcharge."""
    options = item.get('options')
    if options in (None, []):
        return None
    if (schema_version >= 3 and item['priceType'] == 'FIXED'
            and isinstance(options, list) and len(options) == 1):
        label = options[0]
        if (isinstance(label, dict) and label.keys() == {'id', 'name'}
                and all(isinstance(v, str) and v.strip() for v in label.values())
                and item['name'].strip().endswith(' ' + label['name'].strip())):
            return label
    raise UnsupportedCatalogError('Unsupported item variant options')


def normalize_catalog(catalog, merchant, menu_url, *, include_options=True, schema_version=SCHEMA_VERSION):
    """Produce one raw entry per category occurrence, retaining stable item IDs."""
    items = _index(catalog.get('items'), 'items')
    categories, groups = catalog.get('categories'), catalog.get('modifierGroups')
    if not isinstance(categories, dict) or not isinstance(groups, dict):
        raise CatalogError('Invalid category or modifier-group collection')
    # Clover injects a custom-value gift card outside the food menu. Retain
    # the unmodified source catalog, but do not price this as a free dish.
    if GIFT_ITEM in items:
        gift = items.pop(GIFT_ITEM)
        section = categories.get(GIFT_CATEGORY)
        if (not isinstance(section, dict) or section.get('id') != GIFT_CATEGORY
                or section.get('items') != [GIFT_ITEM] or gift.get('categoryIds') != [GIFT_CATEGORY]
                or gift.get('name') != 'Gift card' or gift.get('price') != 0
                or gift.get('modifierGroupIds') != [] or gift.get('options') != []
                or any(key in gift for key in ('priceType', 'itemType', 'itemUrl'))):
            raise UnsupportedCatalogError('Unsupported Clover gift card representation')
        categories = {key:value for key,value in categories.items() if key != GIFT_CATEGORY}
    if not items:raise CatalogNotReady('Clover catalog has no items')
    for key, category in categories.items():
        if not isinstance(category, dict) or category.get('id') != key:raise CatalogError('Invalid category ID')
        _text(category.get('name'), 'category name')
        _integer(category.get('sortOrder'), 'category order')
        if set(_ids(category.get('items'), 'category members'))-items.keys():
            raise CatalogError('Category references missing item')
        if category.get('itemSortOrder') not in (None, {}):
            raise UnsupportedCatalogError('Unsupported category item ordering')
    choices = _index(catalog.get('modifiers'), 'modifiers')
    grouped = {gid:[] for gid in groups}
    for choice in choices.values():
        if choice.keys()-{'id', 'name', 'price', 'groupId', 'sortOrder', 'available'}:
            raise UnsupportedCatalogError('Unsupported modifier choice fields')
        _text(choice.get('name'), 'choice name')
        _integer(choice.get('price'), 'choice price', signed=True)
        _integer(choice.get('sortOrder'), 'choice order')
        if type(choice.get('available')) is not bool:raise CatalogError('Invalid choice availability')
        if choice.get('groupId') not in groups:raise CatalogError('Choice references missing group')
        grouped[choice['groupId']].append(choice)
    normalized_groups = {}
    for gid, group in groups.items():
        if not isinstance(group, dict) or group.get('id') != gid:raise CatalogError('Invalid group ID')
        if group.keys()-{'id', 'name', 'minRequired', 'maxAllowed', 'modifiers'}:
            raise UnsupportedCatalogError('Unsupported modifier group fields')
        # Clover uses empty headings for some modifier groups. Group IDs
        # preserve their identity even when several headings are empty.
        if not isinstance(group.get('name'), str):raise CatalogError('Invalid group name')
        minimum = _integer(group.get('minRequired'), 'minimum selections')
        maximum = _integer(group.get('maxAllowed'), 'maximum selections')
        if maximum < minimum:raise CatalogError('Invalid selection range')
        if group.get('modifiers') not in (None, []):
            raise UnsupportedCatalogError('Unsupported nested modifier representation')
        options = [{'option_id':c['id'], 'name':c['name'], 'price':c['price']/100,
                    'price_cents':c['price'], 'available':c['available'], 'sort_order':c['sortOrder']}
                   for c in sorted(grouped[gid], key=lambda c:c['sortOrder'])]
        normalized_groups[gid] = {'group_id':gid, 'group_name':group['name'],
            'required':minimum > 0, 'min_selections':minimum, 'max_selections':maximum,
            'available':any(c['available'] for c in options), 'options':options}
        if schema_version >= 2:
            # Observed storefront code counts quantities, not distinct choices.
            # Non-Essentials merchants show per-choice steppers capped at 99;
            # Essentials hides those steppers. Missing capability stays unknown.
            single = maximum <= 1
            essential = merchant.get('is_essential')
            cap = 1 if single or essential is True else min(maximum,99) if essential is False else None
            normalized_groups[gid]['quantity_rules'] = {
                'minimum_total':minimum, 'maximum_total':maximum, 'maximum_per_option':cap,
                'model':'single_choice' if single else 'distinct_choices' if essential is True else
                        'option_quantities' if essential is False else 'unknown'}
    variants = {}
    for item in items.values():
        _text(item.get('name'), 'item name')
        _integer(item.get('price'), 'base price')
        if type(item.get('available')) is not bool:raise CatalogError('Invalid item availability')
        if item.get('description') is not None and not isinstance(item['description'], str):
            raise CatalogError('Invalid item description')
        accepted_prices = ('FIXED', 'PER_UNIT') if schema_version >= 2 else ('FIXED',)
        if item.get('priceType') not in accepted_prices or item.get('itemType') != 'REGULAR':
            raise UnsupportedCatalogError('Unsupported item pricing/type')
        if item.get('priceType') == 'PER_UNIT':_text(item.get('unitName'), 'per-unit price unit')
        variant = _fixed_variant(item, schema_version)
        if variant:
            variants[item['id']] = variant
        if set(_ids(item.get('categoryIds'), 'item categories'))-categories.keys():
            raise CatalogError('Item references missing category')
        if set(_ids(item.get('modifierGroupIds'), 'item modifier groups'))-groups.keys():
            raise CatalogError('Item references missing modifier group')
        for cid in item['categoryIds']:
            if item['id'] not in categories[cid]['items']:raise CatalogError('Nonreciprocal category membership')
        raw_url = _text(item.get('itemUrl'), 'item URL')
        item_url = urlsplit(urljoin(menu_url, raw_url if '://' in raw_url else '//'+raw_url))
        # A punctuation-only name can produce /menu/<id> with no slug.
        if (item_url.netloc != urlsplit(menu_url).netloc or item_url.scheme != 'https'
                or not (item_url.path.endswith('-'+item['id'])
                        or item_url.path == '/menu/'+item['id'] and re.fullmatch(r'[a-zA-Z0-9_]+', item['id']))):
            raise CatalogError('Invalid catalog item URL')
    entries = []
    memberships = [(cid, iid) for cid,c in sorted(categories.items(), key=lambda pair:pair[1]['sortOrder'])
                   for iid in c['items']]
    memberships += [(None, i['id']) for i in items.values() if not i['categoryIds']]
    for cid, iid in memberships:
        item = items[iid]
        if cid is not None and cid not in item['categoryIds']:raise CatalogError('Nonreciprocal item membership')
        href = '/menu/'+item['itemUrl'].rsplit('/menu/', 1)[-1]
        entry = {'item_id':iid, 'section_id':cid, 'section':categories[cid]['name'] if cid else 'Uncategorized',
            'category_ids':list(item['categoryIds']), 'name':item['name'], 'description':item.get('description') or '',
            'price':money(item['price'], merchant['defaultCurrency']), 'price_cents':item['price'],
            'currency':merchant['defaultCurrency'], 'available':item['available'], 'href':href,
            'modifier_group_ids':list(item['modifierGroupIds']), 'option_capture_method':METHOD}
        if iid in variants:
            entry['variant'] = variants[iid].copy()
        if include_options:
            entry['option_groups'] = [copy.deepcopy(normalized_groups[g]) for g in item['modifierGroupIds']]
        if item['priceType'] == 'PER_UNIT':
            entry.update(price_type='PER_UNIT', unit_name=item['unitName'], unit_price_cents=item['price'])
        entries.append(entry)
    return entries


def prepare_capture(snapshot, source_url, *, include_options=True, schema_version=SCHEMA_VERSION):
    if type(schema_version) is not int or schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        raise UnsupportedCatalogError('Unsupported Clover capture schema')
    if not isinstance(snapshot, dict):raise CatalogError('Invalid Clover browser snapshot')
    if snapshot.get('known_blocker') is not None:
        raise CatalogNotReady('Recognized Clover blocker is still visible')
    menu_url = _text(snapshot.get('url'), 'resolved menu URL')
    scripts = snapshot.get('flight_scripts')
    catalog, merchant = extract_catalog(scripts, menu_url, source_url, schema_version=schema_version)
    entries = normalize_catalog(catalog, merchant, menu_url, include_options=include_options, schema_version=schema_version)
    cards = snapshot.get('cards')
    if not isinstance(cards, list):raise CatalogError('Invalid rendered-card snapshot')
    expected = {i['id']:i for i in catalog['items']}
    gift = expected.pop(GIFT_ITEM, None)
    gift_seen = False
    observed = Counter()
    for card in cards:
        if not isinstance(card, dict):raise CatalogError('Invalid rendered card')
        href = card.get('href') or ''
        if not isinstance(href, str):
            raise CatalogError('Invalid rendered item link')
        link = urlsplit(urljoin(menu_url, href))
        if link.scheme != 'https' or link.netloc != urlsplit(menu_url).netloc:
            raise CatalogError('Rendered item link has a different origin')
        if gift and href == '/giftcard':
            if gift_seen or card.get('name') != gift['name'] or card.get('price') != 'Custom value':
                raise CatalogNotReady('Unexpected Clover gift card')
            gift_seen = True
            continue
        path = urlsplit(href).path  # links may carry ?menu=<active menu>
        bare = re.fullmatch(r'/menu/([a-zA-Z0-9_]+)', path)
        iid = bare[1] if bare else path.rsplit('-', 1)[-1]
        if iid not in expected:raise CatalogNotReady('Rendered inventory differs from structured catalog')
        item = expected[iid]
        bare_catalog = urlsplit(item['itemUrl']).path.rsplit('/menu/', 1)[-1] == iid
        if bool(bare) != bare_catalog:
            raise CatalogNotReady('Rendered item link differs from catalog')
        if card.get('name') != item['name'].strip():raise CatalogNotReady('Rendered item name differs from catalog')
        price = card.get('price')
        # Image Focused cards include the availability badge inside the price.
        # Only remove it when the structured item independently says sold out.
        if item['available'] is False and isinstance(price, str) and price.endswith('Sold Out'):
            price = price.removesuffix('Sold Out').rstrip()
        if price is not None and not _same_price(price, item['price'], merchant['defaultCurrency']):
            raise CatalogNotReady('Rendered item price differs from catalog')
        if price is None and item['available']:
            raise CatalogNotReady('Available item lacks a rendered price')
        observed[iid] += 1
    if gift and not gift_seen:raise CatalogNotReady('Missing Clover gift card')
    if set(observed) != set(expected):raise CatalogNotReady('Rendered inventory has not covered the catalog')
    if observed != Counter(e['item_id'] for e in entries):
        raise CatalogNotReady('Rendered category occurrences differ from catalog')
    canonical = json.dumps(catalog, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()
    fulfillment={'mode':'unknown','verified':False}
    if schema_version>=3:
        from clover_fulfillment import verify
        fulfillment=verify(snapshot,merchant['id'])
    return {'schema_version':schema_version, 'capture_method':METHOD, 'source_url':source_url,
        'menu_url':menu_url, 'final_url':menu_url, 'merchant':merchant,
        'fulfillment':fulfillment,
        'json_ld_used':False, 'inventory_complete':True, 'options_captured':include_options,
        'options_scope':'flat_catalog',
        'items':entries, 'catalog':catalog, 'catalog_sha256':hashlib.sha256(canonical).hexdigest(),
        'coverage':{'unique_items':len(expected), 'card_occurrences':sum(observed.values()),
                    'categories':len(catalog['categories']) - int(gift_seen), 'groups':len(catalog['modifierGroups']),
                    **({'excluded_non_menu_ids':[GIFT_ITEM]} if gift_seen else {}),
                    'choices':len(catalog['modifiers']), 'rendered_ids_match':True}}
