"""Build the November discovery vs. Maps comparison from saved observations."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from discovery_storefronts import PROVIDER_FAMILIES as FAMILIES
from google_maps_provider_session import d
from menu_capture_storage import atomic_json, atomic_write


ROOT = Path(__file__).resolve().parents[2]
HISTORICAL = ROOT / 'external-data/menu-scraping/provider-discovery-state.jsonl'
MAPS = ROOT / 'external-data/raw-untracked/google-maps-provider-discovery'
CONFIRMATIONS = ROOT / 'external-data/derived/maps-ordering-provider-confirmations.json'
OUTPUT = ROOT / 'external-data/derived-untracked/ordering-provider-comparison'
EXCLUDED = {'permanently_closed', 'temporarily_closed', 'resolution_failed'}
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


def provider_names(historical):
    return set(historical) | set(DOMAINS.values()) | NEW_NAMED_CHANNELS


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


def catalog_websites(workspace, entries=None):
    """Older frozen jobs omitted the Maps website. Join by stable listing ID."""
    missing = None if entries is None else {entry['id'] for entry in entries if not entry.get('website')}
    manifest = workspace/'plan.json'
    if missing == set() or not manifest.is_file():
        return {}
    catalog = Path(json.loads(manifest.read_text()).get('catalog') or
                   ROOT/'external-data/derived-untracked/downriver-google-maps-food-businesses.jsonl')
    if not catalog.is_file():
        return {}
    with catalog.open() as stream:
        return {row['listing_id']: row['website'] for line in stream if line.strip()
                if (row := json.loads(line)).get('website') and (missing is None or row['listing_id'] in missing)}


def merchant_ordering(workspace, receipt, catalog_website=''):
    """Assess direct ordering at this branch from the same evidence the worker saved."""
    record, place = receipt['record'], receipt['listing']
    if record['result'] in EXCLUDED:
        return None
    site = place.get('website') or catalog_website
    lead = None

    def observation(status, reason, target, source):
        host = d.domain_of(site)
        if d.related_merchant_hosts(site, target) and len(d.domain_of(target)) < len(host):
            host = d.domain_of(target)
        host = re.sub(r'^(?:locations|restaurants|order|orders|togo)\.', '', host)
        return dict(status=status, provider=host, reason=reason, url=target, source=source)

    def own(url):
        host = d.domain_of(site)
        return (d.external_url(site) and d.external_url(url) and d.related_merchant_hosts(site, url)
                and not any(host == h or host.endswith('.' + h) for h in d.NOT_OWN_SITE)
                and not d.match_domain(site, DOMAINS))

    def pickup_lists_checkout(url):
        # A signed Google link can have no destination, while its displayed
        # domain still corroborates the branch's explicit Order Online link.
        host = d.provider_key(d.domain_of(url))
        if not d.external_url(url) or host in GENERIC or d.match_domain(url, DOMAINS):
            return False
        return any(source['method'] in {'google_chooser', 'google_locations_chooser'}
                   and source.get('mode', '').casefold() == 'pickup'
                   and d.provider_key(d.clean_provider_name(source.get('label', ''))) == host
                   for sources in record.get('provider_sources', {}).values() for source in sources)

    for folder in receipt.get('evidence', []):
        if not folder.endswith('-first-party'):
            continue
        saved = workspace/folder
        if not (saved/'evidence.json').is_file() or not (saved/'snapshot.txt').is_file():
            continue
        landed = json.loads((saved/'evidence.json').read_text())['url']
        if not site:
            site = landed
        if not own(landed):
            continue
        content = d.readable_merchant_content(landed, (saved/'snapshot.txt').read_text())
        if content is None:
            continue
        scoped = d.merchant_branch_content(content, place)
        takes_orders, vendor, target = d.first_party_ordering(landed, scoped)
        if vendor:  # The merchant route already has a named ordering provider.
            return None
        if takes_orders:
            same_site = own(target)
            if not same_site and not pickup_lists_checkout(target):
                continue
            text = scoped
            if scoped == content and (saved/'page.txt').is_file():
                text = (saved/'page.txt').read_text()
            phone = d.branch_phone(place)
            same_phone = bool(phone and any(d._phone_digits(p) == phone for p in d.BRANCH_PHONE_RE.findall(text)))
            if (d.branch_checkout_url(target, order_link=True)
                    and target.split('#', 1)[0] != landed.split('#', 1)[0]
                    and d.address_in_text(place.get('street', ''), place.get('city', ''), text, same_phone=same_phone)):
                reason = 'order_link_on_branch_page' if same_site else 'branch_order_link_in_pickup_chooser'
                return observation('confirmed', reason, target, folder)
            if same_site:
                lead = observation('probable', 'merchant_order_link', target, folder)
        elif re.search(r'\border (?:ahead |online )?(?:in|through|using|with) (?:our |the )?(?:mobile )?app\b', scoped, re.I):
            lead = observation('probable', 'app_ordering_mentioned', landed, folder)

    for sources in record.get('provider_sources', {}).values():
        for source in sources:
            if source['method'] not in {'google_chooser', 'google_locations_chooser'}:
                continue
            target = d.google_link_destination(source.get('target_url') or source.get('link_url') or '')
            if own(target):
                if d.branch_checkout_url(target):
                    return observation('confirmed', 'branch_checkout_in_google_picker', target, source['method'])
                lead = lead or observation('probable', 'merchant_in_google_picker', target, source['method'])

    # Earlier receipts predate per-link observations. Only use the stored POS URL
    # if the picker itself listed the merchant domain.
    if not record.get('provider_sources') and record['result'] in {'pickup_chooser', 'order_online_chooser'}:
        for label in record['providers']:
            label = METADATA.sub('', d.clean_provider_name(label)).strip().lower()
            if not re.fullmatch(r'[\w.-]+\.[a-z]{2,}', label) or not own('https://' + label):
                continue
            target = record.get('pos_url') or ''
            if own(target) and d.branch_checkout_url(target):
                return observation('confirmed', 'branch_checkout_in_google_picker', target, 'saved_picker')
            lead = lead or observation('probable', 'merchant_in_google_picker', target if own(target) else '', 'saved_picker')
    return lead


def location_evidence(receipt, workspace, names, catalog_website=''):
    record = receipt['record']
    labels = set(record['platforms']) | set(record['providers'])
    if record.get('pos'):
        labels.add(record['pos'])
    for field in ('pos_url', 'doordash_url'):
        if host := urlsplit(record.get(field) or '').hostname:
            labels.add(host)
    mapped = {label: classify(label, names) for label in sorted(labels)}
    evidence = defaultdict(set)
    for kind, name in mapped.values():
        evidence[kind].add(name)
    # Older workers returned as soon as they had inspected the matched Locations card.
    # Recover independently identified branches from the saved search, keeping the receipt intact.
    if record['result'] not in EXCLUDED and any(s.get('label') == 'Locations Order' for s in receipt.get('surfaces', [])):
        place = receipt['listing']
        for folder in receipt.get('evidence', []):
            if not folder.endswith('-google-panel'):
                continue
            path, meta = workspace/folder/'snapshot.txt', workspace/folder/'evidence.json'
            if not path.is_file() or not meta.is_file():
                continue
            page = json.loads(meta.read_text())
            if page.get('listing_id') != place['id'] or not d.is_google_url(page['url']):
                continue
            snap = path.read_text()
            if not d.matching_location(place, snap):
                continue
            for row in d.address_matched_organic_listings(place, snap):
                kind, name = classify(row['platform'], names)
                evidence[kind].add(name)
                evidence['location_organic'].add((name, row['identity'], row['title'], str(path.relative_to(workspace))))
    direct = receipt.get('merchant_ordering')
    if not direct or direct['status'] != 'confirmed':
        direct = merchant_ordering(workspace, receipt, catalog_website) or direct
    if direct and direct['status'] == 'confirmed':
        # A vendor attributed to the merchant's own ordering link already
        # represents this checkout. Independently listed marketplaces still count.
        named = any(classify(label, names)[0] == 'provider'
                    and any(s['method'] == 'merchant_website' and
                            (s.get('target_url') or s.get('link_url')) == direct['url'] for s in sources)
                    for label, sources in record.get('provider_sources', {}).items())
        if not named:
            evidence['provider'].add(direct['provider'])
        evidence['other_channel'].discard(direct['provider'])
    elif direct and direct['provider'] not in evidence['provider']:
        evidence['probable'].add(direct['provider'])
    return evidence, mapped, direct


def compare(history, workspace, output, confirmations_path=CONFIRMATIONS):
    old, old_outcomes, old_with_provider = historical_counts(history)
    names = provider_names(old)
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
    websites = catalog_websites(workspace)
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
        evidence, mapped, direct = location_evidence(receipt, workspace, names, websites.get(place['id'], ''))
        by_label.update(mapped)
        raw_counts.update(mapped.keys())
        additional_evidence = confirmations.get(place['id'], [])
        for row in additional_evidence:
            if (row['restaurant'], row['address']) != (place['name'], place['address']):
                raise ValueError(f"Confirmation disagrees with Maps branch identity in {path.name}")
        providers = evidence['provider'] | {FAMILIES.get(row['provider'], row['provider']) for row in additional_evidence}
        new.update(providers)
        cleaned.append({
            'listing_id': place['id'], 'name': place['name'], 'address': place['address'],
            'receipt': path.name, 'outcome': outcome, 'providers': sorted(providers),
            'branch_organic_evidence': [dict(provider=n, identity=i, title=t, snapshot=p)
                                        for n, i, t, p in sorted(evidence['location_organic'])],
            'merchant_ordering': direct,
            'probable_providers': sorted(evidence['probable']),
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
              f'Maps receipts identify a provider or a confirmed merchant ordering channel for {from_receipts:,} locations. '
              f'With separately verified branch links the total is {with_provider:,} of {new_n:,} ({with_provider/new_n:.1%}).',
              f"{sum(bool(row['probable_providers']) and not row['providers'] for row in cleaned):,} additional locations "
              'have a probable merchant ordering channel only.',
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
               'Confirmed direct ordering counts under the merchant domain when the checkout vendor is unknown. '
               'Probable merchant ordering leads and their evidence appear in the location records.',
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
