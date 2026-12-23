#!/usr/bin/env python3
"""Export a validated ChowNow publication into menu_matcher-ready canonical JSON.

ChowNow's native publication JSON already stores modifier definitions once under
top-level ``modifier_groups`` / ``modifier_choices`` and joins them by ID.  This
parser projects those references into the project's canonical ``items`` +
``option_groups_table`` format so ``menu_matcher.adapters.load_menu()`` reads
categories, popularity shelves, prices, serving-size variants, modifier trees,
and verified pickup fulfillment cleanly without duplicating modifier subtrees.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from chownow_contract import PROVIDER, ChowNowError
from menu_capture_storage import atomic_json, read_artifact


def _modifier_group_entry(group: dict[str, Any], choices: dict[str, dict[str, Any]]) -> dict[str, Any]:
    options = []
    for cid in group['choice_ids']:
        if cid not in choices:
            raise ChowNowError('unsupported_menu_schema', f'missing modifier choice {cid}')
        choice = choices[cid]
        options.append({
            'choice_id': choice['choice_id'],
            'name': choice['name'],
            'description': choice.get('description') or '',
            'price_cents': choice['additive_price_cents'],
            'is_default': choice['is_default'],
            'is_taxable': choice.get('is_taxable'),
        })
    return {
        'group_id': group['group_id'],
        'name': group['name'],
        'min_selections': group['minimum'],
        'max_selections': group['maximum'],
        'required': group['minimum'] > 0,
        'limit_status': group['limit_status'],
        'default_choice_ids': list(group.get('default_choice_ids') or []),
        'options': options,
    }


def parse_publication(document: dict[str, Any], *, verify_stage_metadata: bool = True) -> dict[str, Any]:
    """Convert one ChowNow publication JSON dict to canonical menu_matcher format."""
    if not isinstance(document, dict) or document.get('provider') != PROVIDER:
        raise ChowNowError('invalid_publication', 'expected ChowNow publication JSON')
    for key in ('items', 'categories', 'modifier_groups', 'modifier_choices', 'order_mode'):
        if key not in document:
            raise ChowNowError('invalid_publication', f'missing {key}')

    category_names = {cat['category_id']: cat['name'] for cat in document['categories']}
    popular_ids = set(document.get('popular_item_ids') or [])
    choices = document['modifier_choices']
    fulfillment = document['order_mode']

    option_table: dict[str, dict[str, Any]] = {
        gid: _modifier_group_entry(group, choices)
        for gid, group in document['modifier_groups'].items()
    }

    canonical_items: list[dict[str, Any]] = []
    for raw in document['items']:
        cat_ids = raw.get('category_ids') or []
        sections = [category_names[cid] for cid in cat_ids if cid in category_names]
        primary_category = sections[0] if sections else ''
        if raw['item_id'] in popular_ids:
            sections = [*sections, 'Most Ordered']

        option_group_ids: list[str] = []
        variants_out: list[dict[str, Any]] | None = None
        if 'variants' in raw:
            size_key = f"size:{raw['item_id']}"
            size_options = []
            variants_out = []
            for variant in raw['variants']:
                v_groups = list(variant.get('group_ids') or [])
                for gid in v_groups:
                    if gid not in option_table:
                        raise ChowNowError('unsupported_menu_schema', f'missing modifier group {gid}')
                size_opt: dict[str, Any] = {
                    'choice_id': variant['item_id'],
                    'name': variant.get('size') or variant['name'],
                    'price_cents': variant['price_cents'],
                    'price_basis': 'absolute',
                    'is_default': variant['item_id'] == raw.get('default_variant_id'),
                }
                if v_groups:
                    size_opt['nested_group_ids'] = v_groups
                size_options.append(size_opt)
                variants_out.append({
                    'item_id': variant['item_id'],
                    'size': variant.get('size'),
                    'price_cents': variant['price_cents'],
                    'is_default': variant['item_id'] == raw.get('default_variant_id'),
                    'option_group_ids': v_groups,
                })
            option_table[size_key] = {
                'group_id': size_key,
                'name': 'Size',
                'min_selections': 1,
                'max_selections': 1,
                'required': True,
                'price_basis': 'absolute',
                'options': size_options,
            }
            option_group_ids.append(size_key)
        else:
            for gid in raw.get('group_ids') or []:
                if gid not in option_table:
                    raise ChowNowError('unsupported_menu_schema', f'missing modifier group {gid}')
                option_group_ids.append(gid)

        entry: dict[str, Any] = {
            'item_id': raw['item_id'],
            'name': raw['name'],
            'category': primary_category,
            'sections': sections,
            'description': raw.get('description') or '',
            'price_cents': raw['price_cents'],
            'currency': 'USD',
            'price_basis': 'base',
            'fulfillment': fulfillment,
            'option_group_ids': option_group_ids,
            'optionless': bool(raw.get('optionless')),
            'options_complete': bool(raw.get('options_complete')),
        }
        if raw.get('size') is not None:
            entry['size'] = raw['size']
        if variants_out is not None:
            entry['default_variant_id'] = raw.get('default_variant_id')
            entry['variants'] = variants_out
        for dp_key in ('source_item_id', 'canonical_source_item_id', 'daypart_variant', 'dayparts', 'observed_slices'):
            if raw.get(dp_key) is not None:
                entry[dp_key] = raw[dp_key]
        canonical_items.append(entry)

    stage_meta: dict[str, Any] = {}
    if verify_stage_metadata and isinstance(document.get('stage'), dict):
        try:
            stage = json.loads(read_artifact(document['stage']))
            receipt = stage.get('receipt') or {}
            if isinstance(receipt.get('identity'), dict):
                stage_meta['identity'] = receipt['identity']
            if isinstance(receipt.get('context'), dict):
                stage_meta['context'] = receipt['context']
            if receipt.get('started_at'):
                stage_meta['captured_at'] = receipt.get('finished_at') or receipt['started_at']
        except (OSError, ValueError, KeyError, TypeError):
            pass

    parsed_doc = {
        'schema_version': 1,
        'provider': PROVIDER,
        'source_schema': document.get('source_schema'),
        'order_mode': fulfillment,
        'menu_id': document.get('menu_id'),
        'run_id': document.get('run_id'),
        **stage_meta,
        'coverage': document.get('coverage'),
        'categories': document['categories'],
        'popular_item_ids': list(document.get('popular_item_ids') or []),
        'option_groups_storage_version': 1,
        'option_groups_table': option_table,
        'items': canonical_items,
    }
    if isinstance(document.get('menu_ids'), list):
        parsed_doc['menu_ids'] = list(document['menu_ids'])
    if isinstance(document.get('daypart_coverage'), dict):
        parsed_doc['daypart_coverage'] = document['daypart_coverage']
    if isinstance(document.get('daypart_assessment'), dict):
        parsed_doc['daypart_assessment'] = document['daypart_assessment']
    return parsed_doc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, help='ChowNow publication JSON path')
    parser.add_argument('output', type=Path, help='Canonical parsed menu JSON output path')
    args = parser.parse_args()

    document = json.loads(args.input.read_text(encoding='utf-8'))
    parsed = parse_publication(document)
    atomic_json(args.output, parsed)
    print(json.dumps({
        'provider': parsed['provider'],
        'order_mode': parsed['order_mode'],
        'items': len(parsed['items']),
        'categories': len(parsed['categories']),
        'option_groups_table': len(parsed['option_groups_table']),
        'served_menu_complete': (parsed.get('coverage') or {}).get('served_menu_complete'),
        'output': str(args.output),
    }))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
