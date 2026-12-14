"""Build the November discovery vs. Maps comparison from saved observations."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from google_maps_provider_session import d
from menu_capture_storage import atomic_json, atomic_write


ROOT = Path(__file__).resolve().parents[2]
HISTORICAL = ROOT / 'external-data/menu-scraping/provider-discovery-state.jsonl'
MAPS = ROOT / 'external-data/raw-untracked/google-maps-provider-discovery'
CONFIRMATIONS = ROOT / 'external-data/derived/maps-ordering-provider-confirmations.json'
OUTPUT = ROOT / 'external-data/derived-untracked/ordering-provider-comparison'
EXCLUDED = {'permanently_closed', 'temporarily_closed', 'resolution_failed'}
FAMILIES = {'Caviar': 'DoorDash', 'Postmates': 'Uber Eats', 'Seamless': 'Grubhub',
            'Grubhub Direct': 'Grubhub', 'Five Star Food Express': 'ActiveMenus',
            'Five Star Express': 'ActiveMenus', 'TakeoutStar': 'ActiveMenus', 'Takeout Star': 'ActiveMenus'}
HISTORICAL_ALIASES = {'cash.app': 'Cash App', 'heartland.us': 'Heartland Restaurant'}
LABEL_ALIASES = {
    **FAMILIES, 'Online Ordering by DoorDash': 'DoorDash', 'Toast Local': 'Toast',
    'Toast Online Ordering': 'Toast', 'Order Clover': 'Clover', 'ChowNow Local': 'ChowNow',
    'Shift4 Online Ordering': 'SkyTab',
}
# Additional identifiable storefront domains observed in the Maps receipts.
DOMAINS = {
    **d.MARKETPLACE_DOMAINS, **d.POS_DOMAINS, **HISTORICAL_ALIASES,
    'cloveronline.com': 'Clover', 'toast.site': 'Toast', 'toast.app': 'Toast',
    'order.store': 'Uber Eats', 'foodtecsolutions.com': 'FoodTec Solutions',
    'alohaorderonline.com': 'Aloha Online Ordering', 'cake.net': 'CAKE',
    'restaurantlogin.com': 'GloriaFood', 'incentivio.com': 'Incentivio',
    'netwaiter.com': 'NetWaiter', 'orderinghere.com': 'OrderingHere',
    '24onlinetogo.com': 'OrderingHere', 'snappyeats.com': 'SnappyEats',
    'takeout7.com': 'TakeOut7', 'tapmango.com': 'TapMango', 'thanx.com': 'Thanx',
    'touchpoint.io': 'Touchpoint', 'tryperdiem.com': 'Per Diem',
    'order.deltaco.com': 'Del Taco Ordering Channel',
    'online-orders.com': 'RSM Online',
}
NEW_NAMED_CHANNELS = {'Wix', 'SpotHopper', 'RestaurantDirect'}
GENERIC = {'smart.link', 'bit.ly', 'Direct Ordering Online', 'Business website', 'singleplatform.com'}
METADATA = re.compile(
    r'\s+(?:No(?:\s+fee)?|May offer (?:pickup|delivery)(?:\s+Business website)?|Business website'
    r'|\(preferred by business\))$', re.I)


def published_label(label):
    """Use the November combine.py rules for the published side of the comparison."""
    name = d.clean_provider_name(label)
    if '.' in name and ' ' not in name:
        url = name if name.startswith(('https://', 'http://')) else 'https://' + name
        name = d.match_domain(url, d.POS_DOMAINS) or d.match_domain(url, d.MARKETPLACE_DOMAINS) or name
    name = HISTORICAL_ALIASES.get(name, name)
    return FAMILIES.get(name, name)


def historical_counts(path):
    counts = Counter()
    outcomes = Counter()
    with_provider = 0
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        outcomes[record['result']] += 1
        if record['result'] not in EXCLUDED:
            named = {name for label in record['platforms'] if '.' not in (name := published_label(label))}
            counts.update(named)
            if named:
                with_provider += 1
    return counts, outcomes, with_provider


def classify(raw, names):
    # Remove the parenthesized form before the older cleaner matches the words inside.
    label = d.clean_provider_name(METADATA.sub('', raw.strip()))
    label = METADATA.sub('', label).strip()
    if label in GENERIC:
        return 'unattributed', label
    if re.fullmatch(r'(?:https?://)?[\w.-]+\.[a-zA-Z]{2,}(?:/\S*)?', label):
        url = label if '://' in label else 'https://' + label
        host = (urlsplit(url).hostname or '').removeprefix('www.')
        if vendor := d.match_domain('https://' + host, DOMAINS):
            return 'provider', FAMILIES.get(vendor, vendor)
        return 'other_channel', host
    if label in LABEL_ALIASES:
        return 'provider', LABEL_ALIASES[label]
    if label in names:
        return 'provider', label
    return 'other_channel', label


def compare(history, workspace, output, confirmations_path=CONFIRMATIONS):
    old, old_outcomes, old_with_provider = historical_counts(history)
    names = set(old) | set(DOMAINS.values()) | NEW_NAMED_CHANNELS
    confirmations = defaultdict(list)
    for row in json.loads(confirmations_path.read_text()):
        if d.match_domain(row['ordering_url'], DOMAINS) != row['provider']:
            raise ValueError(f"Ordering URL does not establish {row['provider']} for {row['listing_id']}")
        confirmations[row['listing_id']].append(row)
    new = Counter()
    outcomes = Counter()
    raw_counts = Counter()
    by_label = {}
    cleaned = []
    seen = set()
    for path in sorted((workspace/'results').glob('*.json')):
        receipt = json.loads(path.read_text())
        record, place = receipt['record'], receipt['listing']
        if place['id'] in seen:
            raise ValueError(f"Repeated Maps listing ID in {path}")
        seen.add(place['id'])
        outcome = record['result']
        outcomes[outcome] += 1
        if outcome in EXCLUDED:
            continue
        labels = set(record['platforms']) | set(record['providers'])
        if record.get('pos'):
            labels.add(record['pos'])
        for field in ('pos_url', 'doordash_url'):
            if host := urlsplit(record.get(field) or '').hostname:
                labels.add(host)
        evidence = defaultdict(set)
        for label in sorted(labels):
            kind, name = classify(label, names)
            evidence[kind].add(name)
            by_label[label] = (kind, name)
            raw_counts[label] += 1
        additional_evidence = confirmations.get(place['id'], [])
        for row in additional_evidence:
            if (row['restaurant'], row['address']) != (place['name'], place['address']):
                raise ValueError(f"Confirmation disagrees with Maps branch identity in {path.name}")
        providers = evidence['provider'] | {FAMILIES.get(row['provider'], row['provider']) for row in additional_evidence}
        new.update(providers)
        cleaned.append({
            'listing_id': place['id'], 'name': place['name'], 'address': place['address'],
            'receipt': path.name, 'outcome': outcome, 'providers': sorted(providers),
            'captured_providers': sorted(evidence['provider']), 'additional_evidence': additional_evidence,
            'other_channels': sorted(evidence['other_channel']), 'unattributed': sorted(evidence['unattributed']),
        })
    old_n = sum(v for k,v in old_outcomes.items() if k not in EXCLUDED)
    new_n = len(cleaned)
    if not old_n or not new_n:
        raise ValueError('Both surveys need open/resolved observations')
    with_provider = sum(bool(row['providers']) for row in cleaned)
    from_receipts = sum(bool(row['captured_providers']) for row in cleaned)
    rows = sorted(set(old) | set(new), key=lambda n: (-new[n], -old.get(n, 0), n.casefold()))
    header = ['# Ordering-provider comparison', '',
              f'November: {old_n:,} open/resolved of {old_outcomes.total():,} checked. '
              f'Maps: {new_n:,} open/resolved of {outcomes.total():,} checked.',
              'Shares include open/resolved locations with no identified provider. Each family counts once per location. '
              'The surveys cover different mixes of restaurants and can overlap.',
              f'November identified at least one named provider or ordering channel for {old_with_provider:,} '
              f'of {old_n:,} locations ({old_with_provider/old_n:.1%}).',
              f'Maps receipts identify a named provider or ordering channel for {from_receipts:,} locations. '
              f'With separately verified branch links the total is {with_provider:,} of {new_n:,} ({with_provider/new_n:.1%}).',
              'An em dash marks a provider without a named row in the published November table. '
              'Some ordering domains were recorded separately in that survey.',
              '', '| Provider or named ordering channel | November locations | November share | Maps locations | Maps share |',
              '|---|---:|---:|---:|---:|']
    for name in rows:
        historic = f'{old[name]:,} | {old[name]/old_n:.1%}' if name in old else '— | —'
        header.append(f'| {name} | {historic} | {new[name]:,} | {new[name]/new_n:.1%} |')
    header += ['', 'Caviar and Order Online by DoorDash count with DoorDash, Postmates with Uber Eats, and Seamless '
               'and Grubhub Direct with Grubhub. Toast Local and Toast Online Ordering count together. '
               'Five Star Food Express and TakeoutStar count together as ActiveMenus. '
               'Merchant-site domains, merchant-only labels outside the historical table, generic redirects and '
               'unidentified channels appear in the audit. A listed channel establishes observed presence during discovery.',
               '', 'Each row of maps-cleaned.jsonl references a file under the fleet workspace’s results directory. '
               'label-audit.json lists the mapping and the number of distinct eligible locations carrying each input label.']
    if any(row['additional_evidence'] for row in cleaned):
        header.extend(['', '## Additional branch confirmations', '',
                       '| Restaurant | Address | Provider | Sources |', '|---|---|---|---|'])
        for row in cleaned:
            for item in row['additional_evidence']:
                header.append(f"| {row['name']} | {row['address']} | {item['provider']} | "
                              f"[Merchant]({item['source_url']}) · [Ordering page]({item['ordering_url']}) |")
    atomic_write(output/'comparison.md', ('\n'.join(header)+'\n').encode())
    atomic_write(output/'maps-cleaned.jsonl', ''.join(json.dumps(row, ensure_ascii=False)+'\n' for row in cleaned).encode())
    atomic_json(output/'label-audit.json', [{'label':k, 'kind':by_label[k][0], 'normalized':by_label[k][1],
                                            'locations':raw_counts[k]} for k in sorted(raw_counts,key=str.casefold)])
    return old, new, old_outcomes, outcomes


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--history', type=Path, default=HISTORICAL)
    parser.add_argument('--workspace', type=Path, default=MAPS)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--confirmations', type=Path, default=CONFIRMATIONS)
    args = parser.parse_args()
    compare(args.history, args.workspace, args.output, args.confirmations)
    print(args.output/'comparison.md')
