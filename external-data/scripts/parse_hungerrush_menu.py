#!/usr/bin/env python3
"""Parse HungerRush publications or saved category/detail packets into canonical JSON.

Supports two input modes:
  1. Worker publication JSON (compacted with ``option_groups_table`` or legacy inline):
       parse_hungerrush_menu.py <publication.json> <output.json> [--inline-options] [--validate]
  2. Saved raw shell HTML + category/detail packets (reparse-only without new observations):
       parse_hungerrush_menu.py <shell.html> --url <url> \
         --category <SOURCE_URL> <PACKET> [--detail <ITEM_ID> <PACKET>] \
         --output <output.json> [--inline-options]

By default, recurring size/modifier/preference/half/quantity option trees are
deduplicated into a top-level ``option_groups_table`` (using ``og_<10-hex>``
references and ``nested_group_ids``), directly consumable by
``menu_matcher.adapters.load_menu`` and ``menu_matcher.engine.option_text``.
Use ``--inline-options`` to write expanded inline options per item instead.
"""
from __future__ import annotations

import argparse
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from menu_capture_storage import atomic_json
from hungerrush_contract import PARTIAL_CAPABILITY, SOURCE_SCHEMA, detail_task
from hungerrush_capture_storage import (
    REF_PREFIX,
    STORAGE_VERSION,
    TABLE_KEY,
    VERSION_KEY,
    expand_hungerrush_document,
    inventory,
    item_key,
    read as read_evidence,
    validate_publication,
)
from hungerrush_data import parse_detail, parse_shell
from hungerrush_daypart import assess_hungerrush_dayparting, strip_daypart_item_fields


def _intern_group(group: dict[str, Any], table: dict[str, dict[str, Any]]) -> str:
    encoded = json.dumps(group, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    gid = REF_PREFIX + hashlib.sha256(encoded).hexdigest()[:10]
    if gid not in table:
        table[gid] = group
    return gid


def _format_cents(cents: int | None) -> str | None:
    if isinstance(cents, int) and not isinstance(cents, bool):
        return f'${cents / 100:.2f}'
    return None


def _parse_price_text(text: str | None) -> tuple[int | None, list[int] | None]:
    if not isinstance(text, str) or not text.strip():
        return None, None
    matches = re.findall(r'\$\s*(\d+(?:\.\d{1,2})?)', text)
    if not matches:
        return None, None
    values = [int(Decimal(m) * 100) for m in matches]
    lo, hi = min(values), max(values)
    return lo, ([lo, hi] if len(values) > 1 or lo != hi else None)


def _category_label(url: str, label_map: dict[str, str]) -> str:
    if url in label_map and label_map[url]:
        return label_map[url]
    parsed = urlsplit(url)
    names = parse_qs(parsed.query).get('Name')
    if names and names[0].strip():
        return unquote(names[0]).strip()
    return url


def _clean_size_name(label: str | None, value: str | None) -> str:
    if isinstance(label, str) and label.strip():
        stripped = re.sub(r'\s*\$\d+\.\d{2}\s*$', '', label.strip()).strip()
        if stripped:
            return stripped
        return label.strip()
    return str(value or '')


def _preference_group_name(pref: dict[str, Any]) -> str:
    label = pref.get('label')
    if isinstance(label, str) and label.strip():
        return label.strip()
    req = (pref.get('raw_attributes') or {}).get('data-val-required')
    if isinstance(req, str) and req.strip():
        cleaned = re.sub(r'\s+preference\s+is\s+required\s*$', '', req.strip(), flags=re.I)
        cleaned = re.sub(r'\s+is\s+required\s*$', '', cleaned, flags=re.I)
        if cleaned:
            return cleaned
    return 'Preference'


def _convert_detail_option_groups(
    detail: dict[str, Any],
    table: dict[str, dict[str, Any]] | None,
    stats: dict[str, int],
) -> list[dict[str, Any] | str]:
    groups: list[dict[str, Any] | str] = []

    sizes = detail.get('sizes') or []
    if sizes:
        stats['group_refs'] += 1
        size_opts: list[dict[str, Any]] = []
        for s in sizes:
            stats['choices'] += 1
            cents = s.get('absolute_price_cents')
            size_opts.append({
                'name': _clean_size_name(s.get('label'), s.get('value')),
                'label': s.get('label') or '',
                'value': s.get('value'),
                'price_cents': cents,
                'price': _format_cents(cents),
                'price_basis': 'absolute',
                'selected_by_default': bool(s.get('selected', False)),
            })
        size_group: dict[str, Any] = {
            'name': 'Size',
            'group_kind': 'size',
            'required': True,
            'min_selections': 1,
            'max_selections': 1,
            'price_basis': 'absolute',
            'options': size_opts,
        }
        groups.append(_intern_group(size_group, table) if table is not None else size_group)

    modifiers = detail.get('modifiers') or []
    if modifiers:
        stats['group_refs'] += 1
        mod_opts: list[dict[str, Any]] = []
        for m in modifiers:
            stats['choices'] += 1
            raw_attrs = m.get('raw_attributes') or {}
            name = (m.get('label') or raw_attrs.get('data-displayname') or '').strip()
            entry: dict[str, Any] = {
                'name': name,
                'value': m.get('value'),
                'price_cents': m.get('additive_price_cents'),
                'price_basis': 'additive_unavailable',
                'selected_by_default': bool(m.get('selected', False)),
            }
            qchoices = m.get('quantity_choices') or []
            if qchoices:
                stats['group_refs'] += 1
                q_opts: list[dict[str, Any]] = []
                for qc in qchoices:
                    stats['choices'] += 1
                    q_opts.append({
                        'name': (qc.get('label') or '').strip(),
                        'value': qc.get('value'),
                        'price_cents': qc.get('additive_price_cents'),
                        'selected_by_default': bool(qc.get('selected', False)),
                    })
                qty_group: dict[str, Any] = {
                    'name': 'Quantity',
                    'group_kind': 'quantity',
                    'required': False,
                    'min_selections': 0,
                    'max_selections': 1,
                    'price_basis': 'additive_unavailable',
                    'options': q_opts,
                }
                if table is not None:
                    entry['nested_group_ids'] = [_intern_group(qty_group, table)]
                else:
                    entry['nested'] = [qty_group]
            mod_opts.append(entry)
        mod_group: dict[str, Any] = {
            'name': 'Modifiers',
            'group_kind': 'modifier',
            'required': False,
            'min_selections': None,
            'max_selections': None,
            'price_basis': 'additive_unavailable',
            'options': mod_opts,
        }
        groups.append(_intern_group(mod_group, table) if table is not None else mod_group)

    for pref in detail.get('preferences') or []:
        stats['group_refs'] += 1
        required = bool((pref.get('raw_attributes') or {}).get('data-val-required'))
        pref_opts: list[dict[str, Any]] = []
        for c in pref.get('choices') or []:
            val = c.get('value')
            lbl = (c.get('label') or '').strip()
            if val == '' and lbl.startswith('--'):
                continue
            stats['choices'] += 1
            pref_opts.append({
                'name': lbl,
                'value': val,
                'price_cents': c.get('additive_price_cents'),
                'selected_by_default': bool(c.get('selected', False)),
            })
        pref_group: dict[str, Any] = {
            'name': _preference_group_name(pref),
            'group_kind': 'preference',
            'required': required,
            'min_selections': 1 if required else 0,
            'max_selections': 1,
            'price_basis': 'additive_unavailable',
            'options': pref_opts,
        }
        groups.append(_intern_group(pref_group, table) if table is not None else pref_group)

    for half in detail.get('half_controls') or []:
        stats['group_refs'] += 1
        half_opts: list[dict[str, Any]] = []
        for c in half.get('choices') or []:
            stats['choices'] += 1
            half_opts.append({
                'name': (c.get('label') or '').strip(),
                'value': c.get('value'),
                'price_cents': c.get('additive_price_cents'),
                'selected_by_default': bool(c.get('selected', False)),
            })
        half_group: dict[str, Any] = {
            'name': 'Second Half',
            'group_kind': 'half',
            'required': False,
            'min_selections': 0,
            'max_selections': 1,
            'price_basis': 'additive_unavailable',
            'options': half_opts,
        }
        groups.append(_intern_group(half_group, table) if table is not None else half_group)

    return groups


def _build_canonical_output(
    *,
    raw_items: list[dict[str, Any]],
    details_by_item_key: dict[str, dict[str, Any]],
    label_map: dict[str, str],
    category_urls: list[str],
    order_mode: str,
    source_meta: dict[str, Any],
    dedup_options: bool = True,
    extra_top_level: dict[str, Any] | None = None,
) -> dict[str, Any]:
    table: dict[str, dict[str, Any]] | None = {} if dedup_options else None
    stats = {'group_refs': 0, 'choices': 0}

    # Detect whether any source item_id appears more than once (distinct request_contexts)
    id_counts: dict[str, int] = {}
    for row in raw_items:
        iid = str(row.get('item_id') or '')
        id_counts[iid] = id_counts.get(iid, 0) + 1

    section_order: list[str] = []
    section_items: dict[str, list[str]] = {}
    section_urls: dict[str, str] = {}
    for url in category_urls:
        lbl = _category_label(url, label_map)
        if lbl not in section_items:
            section_order.append(lbl)
            section_items[lbl] = []
            section_urls[lbl] = url

    canonical_items: list[dict[str, Any]] = []
    items_with_details = 0

    for row in raw_items:
        ikey = item_key(row)
        raw_iid = str(row['item_id'])
        canonical_id = raw_iid if id_counts.get(raw_iid, 0) <= 1 else f'{raw_iid}:{ikey[:8]}'
        memberships = list(row.get('memberships') or [])
        sec_labels = list(dict.fromkeys(_category_label(m, label_map) for m in memberships))
        primary_category = sec_labels[0] if sec_labels else 'Uncategorized'
        for m, lbl in zip(memberships, [_category_label(x, label_map) for x in memberships]):
            if lbl not in section_items:
                section_order.append(lbl)
                section_items[lbl] = []
                section_urls[lbl] = m
            if canonical_id not in section_items[lbl]:
                section_items[lbl].append(canonical_id)
        if not memberships:
            if primary_category not in section_items:
                section_order.append(primary_category)
                section_items[primary_category] = []
            section_items[primary_category].append(canonical_id)

        detail = details_by_item_key.get(ikey)
        if detail is not None:
            items_with_details += 1
            option_groups = _convert_detail_option_groups(detail, table, stats)
            size_prices = [
                s['absolute_price_cents']
                for s in (detail.get('sizes') or [])
                if isinstance(s.get('absolute_price_cents'), int)
            ]
        else:
            option_groups = []
            size_prices = []

        if size_prices:
            lo, hi = min(size_prices), max(size_prices)
            price_cents: int | None = lo
            price_range = [lo, hi] if len(set(size_prices)) > 1 else None
        else:
            price_cents, price_range = _parse_price_text(row.get('displayed_price_text'))

        entry: dict[str, Any] = {
            'id': canonical_id,
            'item_id': canonical_id,
            'source_item_id': str(row.get('source_item_id') or raw_iid),
            'name': row.get('name') or '',
            'title': row.get('name') or '',
            'category': primary_category,
            'sections': sec_labels or [primary_category],
            'description': row.get('description') or '',
            'ingredients_or_description': row.get('description') or '',
            'displayed_price_text': row.get('displayed_price_text'),
            'price_cents': price_cents,
            'price': _format_cents(price_cents),
            'price_range_cents': price_range,
            'currency': 'USD',
            'price_basis': 'base',
            'fulfillment': order_mode,
            'has_options': bool(row.get('has_options')),
            'options_captured': detail is not None,
        }
        for dp_key in ('observed_slices', 'dayparts', 'daypart_variant', 'canonical_source_item_id'):
            if row.get(dp_key) is not None:
                entry[dp_key] = row[dp_key]
        if table is not None:
            entry['option_group_ids'] = option_groups
        else:
            entry['options'] = option_groups
        canonical_items.append(entry)

    menu_sections = [
        {
            'section': lbl,
            'category_url': section_urls.get(lbl),
            'item_ids': section_items[lbl],
            'item_count': len(section_items[lbl]),
        }
        for lbl in section_order
    ]

    output: dict[str, Any] = {
        'schema_version': 1,
        'platform': 'hungerrush',
        'fulfillment': order_mode,
        'source': source_meta,
        'counts': {
            'categories': len(menu_sections),
            'items': len(canonical_items),
            'items_with_details': items_with_details,
            'option_group_refs': stats['group_refs'],
            'option_groups_unique': len(table) if table is not None else stats['group_refs'],
            'option_choices': stats['choices'],
        },
        'menu_sections': menu_sections,
        'items': canonical_items,
    }
    if table is not None:
        output[VERSION_KEY] = STORAGE_VERSION
        output[TABLE_KEY] = table
    if extra_top_level:
        output.update(extra_top_level)
    return output


def _extract_label_map_from_publication(doc: dict[str, Any]) -> dict[str, str]:
    labels: dict[str, str] = {}
    if isinstance(doc.get('category_labels'), dict):
        labels.update({str(k): str(v) for k, v in doc['category_labels'].items()})
    evidence = doc.get('evidence') or {}
    setup_ref = evidence.get('setup')
    run_id = (doc.get('capture_run') or {}).get('run_id')
    if isinstance(setup_ref, dict) and setup_ref.get('path') and Path(setup_ref['path']).exists():
        try:
            proof = read_evidence(setup_ref, run_id)
            shell = parse_shell(proof['native']['html'], proof['native']['url'])
            for row in shell['categories']:
                labels.setdefault(row['url'], row['label'])
        except Exception:
            pass
    return labels


def parse_hungerrush_publication(
    document: dict[str, Any],
    *,
    response_path: str | None = None,
    dedup_options: bool = True,
    validate: bool = False,
    output: Path | None = None,
) -> dict[str, Any]:
    """Convert a HungerRush worker publication JSON (compacted or inline) to canonical JSON."""
    if not isinstance(document, dict) or document.get('platform') != 'hungerrush' or not isinstance(document.get('result'), list):
        raise ValueError('Expected HungerRush worker publication JSON with platform="hungerrush" and result list')
    expanded = expand_hungerrush_document(document)
    if validate:
        validate_publication(expanded, output=output)

    ctx = expanded.get('context') or {}
    order_mode = ctx.get('mode') or 'pickup'
    raw_items = expanded['result']
    units = expanded.get('units') or {}

    details_by_item_key: dict[str, dict[str, Any]] = {}
    for row in raw_items:
        unit = None
        ukey = row.get('unit_key')
        if isinstance(ukey, str) and ukey in units:
            unit = units[ukey]
        elif ctx:
            base_row = strip_daypart_item_fields(row)
            if row.get('daypart_variant') and row.get('canonical_source_item_id'):
                base_row['item_id'] = row['canonical_source_item_id']
                vkey = f"{detail_task(base_row, ctx)['key']}@{row.get('variant_slice_id')}"
                unit = units.get(vkey)
            else:
                tkey = detail_task(base_row, ctx)['key']
                unit = units.get(tkey)
        if isinstance(unit, dict) and isinstance(unit.get('detail'), dict):
            details_by_item_key[item_key(row)] = unit['detail']

    label_map = _extract_label_map_from_publication(expanded)
    category_urls = list(expanded.get('category_scope') or [])

    source_meta: dict[str, Any] = {
        'platform': 'hungerrush',
        'source_schema': expanded.get('source_schema', SOURCE_SCHEMA),
        'source_url': expanded.get('source_url'),
        'identity': ctx.get('identity'),
        'context': ctx,
        'capability': expanded.get('capability', PARTIAL_CAPABILITY),
        'order_mode': order_mode,
        'orderable_verified': bool(ctx.get('orderable_verified', False)),
        'full_price_complete': False,
        'status': expanded.get('status'),
        'complete': bool(expanded.get('complete', False)),
        'completion': expanded.get('completion'),
        'capture_run': expanded.get('capture_run'),
        'limits': expanded.get('limits'),
    }
    if response_path is not None:
        source_meta['response_path'] = response_path

    extra_top: dict[str, Any] = {}
    for meta_key in ('daypart_coverage', 'daypart_assessment', 'store_status', 'featured_deals'):
        if expanded.get(meta_key) is not None:
            extra_top[meta_key] = expanded[meta_key]

    return _build_canonical_output(
        raw_items=raw_items,
        details_by_item_key=details_by_item_key,
        label_map=label_map,
        category_urls=category_urls,
        order_mode=order_mode,
        source_meta=source_meta,
        dedup_options=dedup_options,
        extra_top_level=extra_top or None,
    )


def parse_hungerrush_packets(
    shell_html: str,
    url: str,
    category_packets: dict[str, dict[str, Any]],
    detail_packets: list[tuple[str, dict[str, Any]]] | tuple[tuple[str, dict[str, Any]], ...] = (),
    *,
    response_path: str | None = None,
    dedup_options: bool = True,
) -> dict[str, Any]:
    """Reparse saved HungerRush shell HTML + category/detail packets into canonical JSON."""
    setup = parse_shell(shell_html, url)
    identity = setup['identity']
    raw_items = inventory(category_packets, identity)
    details_list: list[dict[str, Any]] = []
    details_by_item_key: dict[str, dict[str, Any]] = {}
    for ident, pkt in detail_packets:
        found = [i for i in raw_items if i['item_id'] == ident]
        if len(found) != 1:
            raise ValueError(f'Item context ambiguous or missing for {ident}')
        parsed = parse_detail(pkt, identity, found[0])
        details_list.append(parsed)
        details_by_item_key[item_key(found[0])] = parsed

    label_map = {r['url']: r['label'] for r in setup['categories']}
    order_mode = setup.get('mode_selected') or 'pickup'
    windows = [
        {k: v for k, v in packet.items() if k in ('requested_url', 'started_at', 'finished_at')}
        for packet in category_packets.values()
    ]
    source_meta: dict[str, Any] = {
        'platform': 'hungerrush',
        'source_schema': SOURCE_SCHEMA,
        'source_url': identity['source_url'],
        'identity': identity,
        'capability': PARTIAL_CAPABILITY,
        'order_mode': order_mode,
        'orderable_verified': False,
        'full_price_complete': False,
        'reparse_only': True,
        'new_observation': False,
        'freshness_renewed': False,
        'original_observation_windows': windows,
    }
    if response_path is not None:
        source_meta['response_path'] = response_path

    assessment = assess_hungerrush_dayparting(
        category_labels=label_map,
        category_schedule_hints=setup.get('category_schedule_hints'),
        store_status=setup.get('store_status'),
        featured_deals=setup.get('featured_deals'),
    ).to_dict()

    return _build_canonical_output(
        raw_items=raw_items,
        details_by_item_key=details_by_item_key,
        label_map=label_map,
        category_urls=list(category_packets),
        order_mode=order_mode,
        source_meta=source_meta,
        dedup_options=dedup_options,
        extra_top_level={
            'reparse_only': True,
            'new_observation': False,
            'freshness_renewed': False,
            'capability': PARTIAL_CAPABILITY,
            'identity': identity,
            'full_price_complete': False,
            'orderable_verified': False,
            'original_observation_windows': windows,
            'store_status': setup.get('store_status'),
            'featured_deals': setup.get('featured_deals', []),
            'daypart_assessment': assessment,
        },
    )


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('input', type=Path, help='HungerRush publication JSON, or saved shell HTML (with --url and --category)')
    p.add_argument('output_pos', nargs='?', type=Path, help='Output JSON path (positional alternative to --output)')
    p.add_argument('--output', type=Path, help='Output JSON path')
    p.add_argument('--url', help='Storefront URL (required in shell/packet reparse mode)')
    p.add_argument('--category', nargs=2, action='append', metavar=('SOURCE_URL', 'PACKET'), default=[])
    p.add_argument('--detail', nargs=2, action='append', metavar=('ITEM_ID', 'PACKET'), default=[])
    p.add_argument('--inline-options', action='store_true', help='Write expanded inline options per item instead of deduplicated option_groups_table.')
    p.add_argument('--validate', action='store_true', help='Run full validate_publication replay check before exporting publication JSON.')
    return p


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    out_path = a.output or a.output_pos
    if out_path is None:
        raise SystemExit('Specify an output path (positional OUTPUT or --output OUTPUT)')
    if a.input.resolve() == out_path.resolve():
        raise SystemExit('Use a separate output path to preserve the raw capture')

    dedup = not a.inline_options
    if a.category or a.url:
        if not a.url or not a.category:
            raise SystemExit('Packet reparse mode requires both --url and at least one --category SOURCE_URL PACKET')
        packets = {u: json.loads(Path(f).read_text(encoding='utf-8')) for u, f in a.category}
        details = [(ident, json.loads(Path(path).read_text(encoding='utf-8'))) for ident, path in a.detail]
        result = parse_hungerrush_packets(
            a.input.read_text(encoding='utf-8'),
            a.url,
            packets,
            details,
            response_path=str(a.input),
            dedup_options=dedup,
        )
    else:
        doc = json.loads(a.input.read_text(encoding='utf-8'))
        result = parse_hungerrush_publication(
            doc,
            response_path=str(a.input),
            dedup_options=dedup,
            validate=a.validate,
            output=a.input if a.validate else None,
        )

    atomic_json(out_path, result)
    extra = f", {len(result[TABLE_KEY])} deduplicated option groups" if TABLE_KEY in result else ''
    print(f"Wrote {out_path} ({result['counts']['categories']} sections, {result['counts']['items']} items, {result['counts']['items_with_details']} with details{extra})")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
