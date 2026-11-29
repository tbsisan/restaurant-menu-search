"""Consolidate verified neighborhood and keyword captures into a food-business inventory."""
import json
import re
from pathlib import Path

from menu_capture_storage import atomic_write


ROOT = Path(__file__).resolve().parents[2]
RAW = ROOT / 'external-data/raw-untracked'
BASE = RAW / 'google-maps-sweep'
OUTPUT = ROOT / 'external-data/derived-untracked/downriver-google-maps-food-businesses.jsonl'
FOOD_CATEGORY = re.compile(
    r'\b(?:restaurant|café|cafe|cafeteria|diner|eatery|deli|pizza|bakery|gelato|takeout|takeaway|'
    r'pub|gastropub|bar|brewery|bistro|creperie|coffee shop|tea (?:house|shop|room|store)|'
    r'ice cream|yogurt|pastry|donut|doughnut|bagel|dessert|sandwich|smoothie|juice|food court|'
    r'food truck|hot dog|steak ?house|candy store|açaí)\b', re.I,
)
TEA_NAME = re.compile(r'\b(?:boba|bubble[ -]+tea)\b', re.I)
FISH_MARKET = re.compile(r'\b(?:fish|seafood) market\b', re.I)
COFFEE_STORE = 'coffee store'
REVIEWED_FOOD_LISTINGS = {
    '0x883b336ddc23ef27:0x2ade74245fbecabf',  # Pupuseria El Tunco, captured as Food producer
    '0x883b33fe6bd61c33:0x5fca7ca3c63729ec',  # Fish Station, serves cooked fish
    '0x883b34900b6280eb:0x5ffb2e1b5ade848d',  # Sonny's Fish Market, serves cooked fish
    '0x883b339fa3a48109:0x379520c5a3cc8628',  # Arabian Village Market, Dix Ave
    '0x883b33031ac0cdeb:0x8d7a746d6d3a88b7',  # Azteca Supermercado, Central St
    '0x883b493336c9a47d:0xbe49f1c338fe659e',  # Circle K, Northline Rd
    '0x883b349741aec441:0xe99dd2b2faaea0c2',  # Dearborn Fresh Supermarket, Colson St
    '0x883b339eecfaac1b:0x9556d6dd3049167',  # Dearborn Sausage Co, Wyoming Ave
    '0x883b333b15d34423:0xe17be210d796229a',  # La Mexicana Supermercado, Vernor Hwy
}
EXCLUDED_CATEGORY = {'restaurant supply store', 'restaurant supply', 'barber shop', 'eyebrow bar',
                     'caterer', 'catering service', 'mobile caterer'}
EXCLUDED_ADDRESS = re.compile(
    r'\b(?:canada|ontario|dtw|worldgateway (?:pl|place)|mcnamara (?:gate|terminal)|evans terminal|'
    r'l\.c\. smith terminal|detroit metropolitan wayne county airport|detroit metro airport|'
    r'detroit metropolitian airport)\b', re.I,
)
CARD_CATEGORY = re.compile(r'^([A-Za-z][^·]+?)\s+·\s+(.+)$')


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def captures():
    for path in sorted(RAW.glob('google-maps-*/monitor-latest.json')):
        monitor = read(path)
        coverage = monitor.get('double_coverage_percent', monitor.get('coverage_percent'))
        if monitor['supervisor_alive'] or coverage != 100:
            continue
        plan = read(path.parent / 'plan.json')
        mode = 'keyword' if plan.get('query') else 'neighborhood'
        for receipt in sorted((path.parent / 'areas').glob('*.json')):
            data = read(receipt)
            if data['status'] == 'complete' and data.get('egress', {}).get('verified'):
                yield receipt.relative_to(ROOT).as_posix(), mode, plan.get('query'), data['cards']


def sidebar_details(card):
    for line in card.get('text', []):
        match = CARD_CATEGORY.match(line)
        if not match:
            continue
        category, description = match.groups()
        if category.casefold().startswith(('open', 'closed', 'temporarily')) or category == card['name']:
            continue
        address = description.split('·')[-1].strip()
        return category, address if re.match(r'^\d+\s+\S', address) else None
    return None, None


def merge(places, receipt, mode, query, card):
    key = card.get('key') or card.get('url')
    if not key or not card.get('name'):
        return
    record = places.setdefault(key, {'listing_id': key, 'categories': [], 'sources': {}})
    category, address = sidebar_details(card)
    categories = card.get('categories') or []
    observed = categories or ([category] if category else [])
    record['categories'] = list(dict.fromkeys([*record['categories'], *observed]))
    if categories:
        record.setdefault('primary_category', categories[0])
    if category:
        record.setdefault('sidebar_category', category)
    if address:
        record.setdefault('sidebar_address', address)
    sources = card.get('discovery_sources', ['sidebar'])
    if card.get('point') and ('point' not in record or 'sidebar' in sources):
        record['point'] = card['point']
    for field in ('name', 'address', 'url', 'website', 'phone', 'rating', 'review_count', 'pin_icon'):
        if card.get(field) is not None:
            record[field] = card[field]
    sweep = str(Path(receipt).parent.parent)
    record['sources'].setdefault(sweep, {'mode': mode, 'query': query, 'receipt': receipt})


def listing_categories(record):
    return {category.casefold() for category in (
        record.get('primary_category'), record.get('sidebar_category'), *record.get('categories', []),
    ) if category}


def is_fish_market_or_coffee_store(categories):
    return COFFEE_STORE in categories or any(FISH_MARKET.search(category) for category in categories)


def add_inferred_categories(record):
    categories = listing_categories(record)
    if COFFEE_STORE in categories and not categories.intersection({'cafe', 'café'}):
        record['categories'] = [*record.get('categories', []), 'Cafe']
        record['inferred_categories'] = list(dict.fromkeys([*record.get('inferred_categories', []), 'Cafe']))


def is_food_business(record, bounds):
    if not record.get('point') or EXCLUDED_ADDRESS.search(record.get('address', '')):
        return False
    west, south, east, north = bounds
    lat, lon = record['point']
    if not (south <= lat <= north and west <= lon <= east):
        return False
    primary = record.get('primary_category') or record.get('sidebar_category') or ''
    if primary.casefold() in EXCLUDED_CATEGORY:
        return False
    if record.get('listing_id') in REVIEWED_FOOD_LISTINGS or TEA_NAME.search(record['name']):
        return True
    categories = listing_categories(record)
    if is_fish_market_or_coffee_store(categories):
        return True
    if categories:
        return any(category not in EXCLUDED_CATEGORY
                   and (category == 'grill' or FOOD_CATEGORY.search(category))
                   for category in categories)
    return record.get('pin_icon') in {'restaurant', 'cafe', 'bar'}


def main():
    bounds = read(BASE / 'plan.json')['bounds']
    places = {}
    for receipt, mode, query, cards in captures():
        for card in cards:
            merge(places, receipt, mode, query, card)
    rows = [record for record in places.values() if is_food_business(record, bounds)]
    rows.sort(key=lambda r: (r['name'].casefold(), r['listing_id']))
    for row in rows:
        add_inferred_categories(row)
        row['sources'] = list(row['sources'].values())
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    payload = ''.join(json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n' for row in rows)
    atomic_write(OUTPUT, payload.encode('utf-8'))
    print(f'{len(rows)} food-business listings in {OUTPUT.relative_to(ROOT)}')


if __name__ == '__main__':
    main()
