#!/usr/bin/env python3
"""Read-only audit of saved DoorDash fulfillment provenance and derived menus.

Report disagreements without claiming a card/header difference proves a
fulfillment bug: discounts, changed prices and configurations can also differ.
Historical Delivery attribution is a code-based inference, not request evidence.
"""
from __future__ import annotations

import argparse
from collections import Counter
import datetime as dt
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import subprocess
from urllib.parse import parse_qs, urlsplit


def pickup_url(value):
    return isinstance(value, str) and parse_qs(urlsplit(value).query).get("pickup", [""])[-1].lower() == "true"


def analyze_capture(path, doc):
    items = [i for i in doc['items'] if isinstance(i, dict) and isinstance(i.get('item_page'), dict)]
    harvest = doc.get('harvest') or {}
    discovery = harvest.get('discovery') or {}
    urls = [doc.get('source_url')]
    urls.extend((discovery.get(key) or {}).get('url') for key in ['initial_page', 'final_page', 'collection_state'])
    context = doc.get('capture_context') or {}
    urls.append(context.get('discovery_observed_url'))
    pickup_evidence = any(pickup_url(u) for u in urls) or context.get('discovery_requested_mode') == 'pickup'
    explicit_modes = Counter((i.get('item_page_capture') or {}).get('fulfillment_type', 'unrecorded') for i in items)
    selection_mode = (harvest.get('selection') or {}).get('fulfillment_type')
    consistent_contract = bool(items) and selection_mode in {'Pickup', 'Delivery'} and set(explicit_modes) == {selection_mode}
    if consistent_contract and pickup_evidence and selection_mode == 'Delivery':
        status = 'pickup_discovery_explicit_delivery_details'
    elif consistent_contract:
        status = 'explicit_mode_recorded'
    elif pickup_evidence:
        status = 'pickup_discovery_legacy_delivery_details'
    elif 'pickup' in path.name.lower():
        status = 'pickup_filename_intent_legacy_delivery_details'
    elif any((discovery.get(key) or {}).get('url') for key in ['initial_page', 'final_page']):
        status = 'delivery_discovery_legacy_request_mode_unstamped'
    else:
        status = 'legacy_mode_provenance_incomplete'
    comparisons, differences = 0, []
    for item in items:
        header = item['item_page'].get('itemHeader') or {}
        card = item.get('card_price')
        try:
            if not isinstance(card, str) or header.get('unitAmount') is None:
                continue
            card_cents = int(Decimal(card.strip().removeprefix('$').replace(',', '')) * 100)
            detail_cents = int(header['unitAmount'])
        except (ValueError, TypeError, InvalidOperation):
            continue
        comparisons += 1
        if card_cents != detail_cents:
            differences.append({'item_id': str(item.get('item_id')), 'name': item.get('name'),
                                'card_price_cents': card_cents, 'detail_base_price_cents': detail_cents,
                                'header_discount_prices': header.get('discountPricesList')})
    return {'path': str(path), 'store_id': str(doc.get('store_id')), 'successful_records': len(items),
            'status': status, 'pickup_discovery_evidence': pickup_evidence,
            'discovery_urls': [u for u in urls if u], 'recorded_request_modes': dict(explicit_modes),
            'legacy_request_attribution': None if consistent_contract else
                'Delivery inferred from the legacy harvester source; historic per-request mode was not logged.',
            'card_header_pairs_compared': comparisons, 'card_header_price_differences': differences,
            'unique_item_ids': sorted({str(i.get('item_id')) for i in items}),
            'action': ('No mode-specific action indicated.' if status == 'explicit_mode_recorded' else
                       'Do not use as verified pickup data or resume into a fixed-mode capture. Preserve original; use a new output for recapture.')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path.home() / 'Projects')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--exclude-root', type=Path, action='append', default=[],
                        help='exclude a generated validation/repair directory from the historical inventory')
    args = parser.parse_args()
    listing = subprocess.run(['rg', '--files', '--hidden', '--no-ignore', '-g', '*.json',
        '-g', '!**/node_modules/**', '-g', '!**/.git/**', '-g', '!**/.venv/**',
        '-g', '!**/venv/**', '-g', '!**/dist/**', '-g', '!**/build/**', str(args.root)],
        capture_output=True, text=True, check=True)
    paths = [Path(p) for p in listing.stdout.splitlines()]
    captures, parsed, page_prices, single_responses, skipped_large = [], [], [], [], []
    for path in paths:
        if any(path.is_relative_to(excluded.resolve()) for excluded in args.exclude_root):
            continue
        # Restrict JSON parsing to menu/DoorDash artifacts, avoiding credentials
        # and unrelated project data even when the search root is broad.
        if not any(term in str(path).lower() for term in ['doordash', 'menu-scraping', 'menus/raw']):
            continue
        if any(part in {'raw-untracked', '.codex', '.claude'} for part in path.parts):
            continue
        if path.stat().st_size > 60_000_000:
            skipped_large.append(str(path)); continue
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        if isinstance(doc.get('items'), list) and any(isinstance(i, dict) and 'item_page' in i for i in doc['items']):
            captures.append(analyze_capture(path, doc))
        elif isinstance(doc.get('source'), dict) and doc['source'].get('method') == 'graphql/itemPage':
            parsed.append({'path': str(path), 'response_path': doc['source'].get('response_path'),
                           'recorded_fulfillment_type': doc['source'].get('fulfillment_type') or
                               (doc['source'].get('capture_context') or {}).get('itempage_requested_fulfillment_type')})
        elif isinstance(doc.get('modes'), dict) and any(isinstance(v, dict) and isinstance(v.get('items'), list) for v in doc['modes'].values()) and 'doordash' in str(path).lower():
            page_prices.append({'path': str(path), 'modes': list(doc['modes']),
                                'status': 'Separate page/JSON-LD scraper; not affected by hard-coded itemPage fulfillment.'})
        elif isinstance(doc.get('data'), dict) and isinstance(doc['data'].get('itemPage'), dict):
            single_responses.append({'path': str(path), 'status': 'Single itemPage response lacks request-mode evidence; not verified pickup.'})
    by_name = {}
    for row in captures:
        by_name.setdefault(Path(row['path']).name, []).append(row)
    for row in parsed:
        upstream = by_name.get(Path(row['response_path'] or '').name, [])
        row['upstream_capture_statuses'] = sorted({r['status'] for r in upstream})
        row['action'] = 'Retain same fulfillment caveats as upstream; do not relabel or rescale prices automatically.'
    status_counts = Counter(r['status'] for r in captures)
    store_items = {(r['store_id'], item_id) for r in captures for item_id in r['unique_item_ids']}
    report = {'generated_at': dt.datetime.now(dt.timezone.utc).isoformat(), 'scan_root': str(args.root),
        'excluded_roots': [str(p.resolve()) for p in args.exclude_root],
        'scope': 'JSON menu artifacts across Projects, including ignored files; dependency/build directories, secrets and files over 60 MB excluded.',
        'summary': {'raw_capture_files': len(captures), 'successful_records_including_repeat_captures': sum(r['successful_records'] for r in captures),
                    'unique_store_item_pairs': len(store_items), 'capture_status_counts': dict(status_counts),
                    'derived_itempage_files': len(parsed), 'separate_page_price_files': len(page_prices),
                    'single_item_response_files_without_mode': len(single_responses),
                    'card_header_price_difference_records': sum(len(r['card_header_price_differences']) for r in captures)},
        'interpretation': 'Mode mismatch is not proof every price is numerically wrong. Card/header price differences need mode/promotion/configuration checks; they are not automatically attributed to this bug. No historical price is rewritten.',
        'captures': captures, 'derived_files': parsed, 'separate_page_price_files': page_prices,
        'single_responses': single_responses, 'skipped_large_files': skipped_large}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(json.dumps(report['summary'], indent=2))


if __name__ == '__main__':
    main()
