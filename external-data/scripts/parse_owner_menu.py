#!/usr/bin/env python3
"""Convert an Owner.com capture into the canonical menu format.

Reads the publication written by ``scrape_owner_menu.py`` and emits ``items``,
``menu_sections`` and a shared ``option_groups_table`` that
``menu_matcher.adapters.load_menu`` consumes directly. Unless ``--no-validate``
is given, the publication is rebuilt from its hashed source artifact first.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from menu_capture_storage import read_artifact
from menu_daypart_policy import assess_owner_dayparting
from owner_contract import OwnerError, SCHEMA_VERSION, SOURCE_SCHEMA
from owner_menu_data import choose_location, location_listing, parse_menu, unpack
from scrape_owner_menu import PROVIDER, selected_output


def is_owner_capture(value):
    return (isinstance(value, dict) and value.get('provider') == PROVIDER
            and value.get('schema_version') == SCHEMA_VERSION and value.get('source_schema') == SOURCE_SCHEMA)


def validate_capture(capture):
    """Rebuild the published selection from the saved source and require an exact match."""
    identity = capture['identity']
    envelope = json.loads(read_artifact(capture['receipt']['source']))
    location = choose_location(location_listing(unpack(envelope)[1]), address=identity['street_address'],
                               city=identity['city'], location_id=identity['location_id'])
    catalog = parse_menu(envelope, location=location, menu_id=identity['menu_id'])
    expected = selected_output(catalog, capture['selection']['limit_items'], capture['selection']['item_slug'])
    if any(capture.get(key) != value for key, value in expected.items()):
        raise OwnerError('invalid_publication')


def option_table(capture):
    """Return the shared groups table and a source-group-ID to table-key mapping."""
    groups, choices = capture['modifier_groups'], capture['modifier_choices']
    table, keys = {}, {}

    def intern(group_id):
        if group_id in keys:
            return keys[group_id]
        group = groups[group_id]
        options = []
        for choice_id in group['choice_ids']:
            choice = choices[choice_id]
            option = {
                'id': choice_id, 'name': choice['name'], 'price_cents': choice['additive_price_cents'],
                'price_basis': 'additive_modifier_charge',
                'selected_by_default': choice_id in group['default_choice_ids'],
                'min_quantity': choice['minimum'], 'max_quantity': choice['maximum'],
            }
            if choice['source_flags']:
                option['source_flags'] = choice['source_flags']
            if choice['topping_portions']:
                option['portions'] = choice['topping_portions']
            if choice['child_group_ids']:
                option['nested_group_ids'] = [intern(child) for child in choice['child_group_ids']]
            options.append(option)
        normalized = {
            'platform_group_id': group_id, 'name': group['name'], 'type': group['display_type'],
            'required': group['minimum'] > 0, 'min_choices': group['minimum'], 'max_choices': group['maximum'],
            'options': options,
        }
        content = json.dumps(normalized, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
        key = keys[group_id] = f'{group_id}:{hashlib.sha256(content).hexdigest()[:12]}'
        table[key] = normalized
        return key

    for item in capture['items']:
        for group_id in item['group_ids']:
            intern(group_id)
    return table, keys


def parse_capture(capture, *, response_path=None, validate=True):
    if not is_owner_capture(capture):
        raise ValueError('Expected an Owner.com capture')
    if validate:
        validate_capture(capture)
    identity = capture['identity']
    table, keys = option_table(capture)
    names = {row['category_id']: row['name'] for row in capture['categories']}
    items = []
    for row in capture['items']:
        sections = [names[key] for key in row['category_ids']]
        # The storefront shows the base price plus the cheapest required choices.
        price, base = row['display_price_cents'], row['price_cents']
        items.append({
            'item_id': row['item_id'], 'slug': row['slug'], 'title': row['name'], 'name': row['name'],
            'category': sections[0] if sections else 'Uncategorized', 'sections': sections,
            'section_ids': list(row['category_ids']), 'description': row['description'] or '',
            'ingredients_or_description': row['description'] or '',
            'price': f'${price / 100:.2f}', 'price_cents': price, 'base_price_cents': base,
            'price_basis': 'base' if price == base else 'required_minimum',
            'currency': identity['currency'], 'fulfillment': capture['fulfillment']['mode'],
            'option_group_ids': [keys[key] for key in row['group_ids']], 'options_captured': row['options_complete'],
            **({'source_flags': row['source_flags']} if row['source_flags'] else {}),
        })
    source = {
        'platform': PROVIDER, 'schema_version': capture['schema_version'], 'source_schema': capture['source_schema'],
        'url': identity['source_url'], 'restaurant': identity['merchant_name'], 'identity': identity,
        'currency': identity['currency'], 'order_mode': capture['fulfillment']['mode'], 'order_mode_verified': True,
        'fulfillment': capture['fulfillment'], 'captured_at': capture['receipt']['acquired_at'],
        'complete': capture['coverage']['served_menu_complete'], 'coverage': capture['coverage'],
        'service_fee': capture.get('service_fee'), 'declared_hours': capture['declared_hours'],
        'daypart_assessment': assess_owner_dayparting(capture).to_dict(),
    }
    if response_path is not None:
        source['response_path'] = response_path
    return {
        'source': source, 'option_groups_table': table, 'items': items,
        'menu_sections': [{'section_id': row['category_id'], 'section': row['name'], 'item_ids': row['item_ids'],
                           'description': row['description'], 'declared_hours': row['declared_hours']}
                          for row in capture['categories']],
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('input', type=Path)
    p.add_argument('output', type=Path)
    p.add_argument('--no-validate', action='store_true', help='skip rebuilding the capture from its saved source')
    args = p.parse_args()
    if args.input.resolve() == args.output.resolve():
        p.error('use a separate output path to preserve the raw capture')
    result = parse_capture(json.loads(args.input.read_text()), response_path=str(args.input),
                           validate=not args.no_validate)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False))
    print(f"Wrote {args.output} ({len(result['menu_sections'])} sections, {len(result['items'])} items, "
          f"{len(result['option_groups_table'])} unique option groups)")


if __name__ == '__main__':
    main()
