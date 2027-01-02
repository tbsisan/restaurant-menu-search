#!/usr/bin/env python3
"""Parse Clover captures while preserving structured options and stable IDs.

Flight captures verify their hashed browser snapshot, keep original descriptions
and raw base prices, and label the minimum price derived from numeric selection
rules. Unsupported or inconsistent evidence fails before replacing output.

Legacy DOM captures remain readable through their original heuristic path.
Its missing prices and empty modifier lists do not establish restaurant errors.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from clover_catalog import METHOD, SCHEMA_VERSION, SUPPORTED_SCHEMA_VERSIONS, CatalogError, money, normalize_catalog, prepare_capture
from clover_capture_storage import read_clover_capture, read_json_artifact
from menu_capture_storage import atomic_json

PRICE_RE = re.compile(r"\$([\d,]+\.\d{2})")


def extract_price_value(text: str | None) -> float | None:
    if not text:
        return None
    match = PRICE_RE.search(text)
    return float(match.group(1).replace(",", "")) if match else None


def parse_required_count(rule_text: str | None) -> int | None:
    """None means the group is optional (or has no rule at all) and can't establish a price."""
    if not rule_text:
        return None
    text = rule_text.lower()
    if "optional" in text:
        return None
    match = re.search(r"(\d+)", text)
    if match:
        return int(match.group(1))
    if "required" in text:
        return 1
    return None


def resolve_item_price(
    base_price: float, groups: list[dict[str, Any]]
) -> tuple[float, list[str], list[str]]:
    """Return (final_price, description_notes, review_flags)."""
    total_addon = 0.0
    notes: list[str] = []
    flags: list[str] = []

    for group in groups:
        required_count = parse_required_count(group.get("rule_text"))
        if required_count is None:
            continue

        options = [
            (opt.get("name") or "", extract_price_value(opt.get("price_text")))
            for opt in group.get("options", [])
        ]
        options = [(name, price) for name, price in options if price is not None]
        if not options:
            continue

        input_types = {opt.get("input_type") for opt in group.get("options", [])}
        expected_type = "radio" if required_count == 1 else "checkbox"
        if input_types != {expected_type}:
            flags.append(
                f"group {group.get('group_name')!r} rule says {group.get('rule_text')!r} "
                f"(implies {expected_type}) but option inputs are {sorted(t for t in input_types if t)}"
            )

        prices = [price for _, price in options]
        group_name = group.get("group_name") or "options"

        if all(price == prices[0] for price in prices):
            total_addon += prices[0]
            names = ", ".join(name for name, _ in options)
            pick_phrase = "choose one" if required_count == 1 else f"choose {required_count}"
            notes.append(f"{group_name}: {pick_phrase} - {names}")
        else:
            cheapest_n = sorted(prices)[:required_count]
            total_addon += sum(cheapest_n)
            floor_price = min(prices)
            pricier = [(name, price) for name, price in options if price > floor_price]
            pricier_text = ", ".join(f"{name} (${price:.2f})" for name, price in pricier)
            notes.append(f"{group_name}: {pricier_text} available for an extra charge")

    return base_price + total_addon, notes, flags


def minimum_configuration(entry):
    """Respect observed option capacities; leave unspecified unit quantities unknown."""
    total = entry['price_cents']
    if entry.get('price_type') == 'PER_UNIT':
        return None, ['minimum price unknown: per-unit item quantity is not specified']
    if 'option_groups' not in entry:
        return None, ['minimum price unknown: option groups were omitted']
    for group in entry['option_groups']:
        # The observed UI hides empty/all-unavailable groups.
        if not group['available']:continue
        choices = [c['price_cents'] for c in group['options'] if c['available']]
        if any(price < 0 for price in choices):
            return None, ['minimum price unknown: negative-price choices require review']
        needed = group['min_selections']
        rules = group.get('quantity_rules')
        cap = rules['maximum_per_option'] if rules else 1
        if cap is None:
            # A missing merchant capability cannot establish whether a cheaper
            # choice may be repeated. A common price still has a unique floor.
            if needed > len(choices) or (needed > 1 and len(set(choices)) > 1):
                return None, ['minimum price unknown: modifier quantity capability is not established']
            cap = 1
        if needed > len(choices)*cap:
            return None, ['minimum price unknown: required selections exceed available choices']
        for price in sorted(choices):
            quantity = min(needed, cap)
            total += quantity*price
            needed -= quantity
            if not needed:break
    return total, ['zero minimum price requires review'] if total == 0 else []


def parse_structured_capture(capture):
    if type(capture.get('schema_version')) is not int or capture['schema_version'] not in SUPPORTED_SCHEMA_VERSIONS:
        raise CatalogError('Unsupported Clover capture schema')
    if capture.get('capture_method') != METHOD or capture.get('inventory_complete') is not True:
        raise CatalogError('Incomplete or unsupported Clover catalog capture')
    include_options = capture.get('options_captured')
    if type(include_options) is not bool:raise CatalogError('Invalid options capture flag')
    entries = normalize_catalog(capture['catalog'], capture['merchant'], capture['menu_url'],
                                include_options=include_options,schema_version=capture['schema_version'])
    if entries != capture.get('items'):
        raise CatalogError('Captured entries differ from the saved Clover catalog')
    merchant = capture['merchant']
    if capture['schema_version'] < SCHEMA_VERSION:
        # Verify historical normalization above, then apply current semantics
        # to parsed output without rewriting its raw capture or old proof.
        if capture.get('raw_artifact'):
            current = prepare_capture(read_json_artifact(capture['raw_artifact']),capture['source_url'],
                                      include_options=include_options)
            if current['catalog'] != capture['catalog']:raise CatalogError('Source catalog changed during parsing')
            merchant, entries = current['merchant'], current['items']
        else:
            entries = normalize_catalog(capture['catalog'],merchant,capture['menu_url'],include_options=include_options)
    sections = {}
    for entry in entries:
        minimum, flags = minimum_configuration(entry)
        item = {'item_id':entry['item_id'], 'section_id':entry['section_id'],
            'category_ids':entry['category_ids'], 'title':entry['name'],
            'ingredients_or_description':entry['description'], 'available':entry['available'],
            'currency':entry['currency'], 'base_price':entry['price'], 'base_price_cents':entry['price_cents'],
            'price':money(minimum, entry['currency']) if minimum is not None else entry['price'],
            'price_basis':'minimum_required_configuration' if minimum is not None else 'base_price',
            'minimum_price':money(minimum, entry['currency']) if minimum is not None else None,
            'minimum_price_cents':minimum}
        if 'variant' in entry:
            item['variant'] = entry['variant']
        if include_options:item['options'] = entry['option_groups']
        if entry.get('price_type') == 'PER_UNIT':
            item.update(price_basis='per_unit', price_type='PER_UNIT',
                        unit_name=entry['unit_name'], unit_price_cents=entry['unit_price_cents'])
        if flags:item['review_flags'] = flags
        sections.setdefault(entry['section'], []).append(item)
    source = {'url':capture['menu_url'], 'requested_url':capture['source_url'],
        'merchant':merchant, 'capture_method':METHOD,
        'capture_schema_version':capture['schema_version'], 'normalization_schema_version':SCHEMA_VERSION,
        'options_captured':include_options, 'options_scope':'flat_catalog',
        'raw_artifact':capture.get('raw_artifact'),
        'fulfillment':capture.get('fulfillment', {'mode':'unknown', 'verified':False})}
    if isinstance(capture.get('ordering_availability'), dict):
        source['ordering_availability'] = capture['ordering_availability']
    return {'source':source,
        'menu_sections':[{'section':name, 'items':items} for name,items in sections.items()]}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path, help="Output of scrape_clover_menu.py")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    if args.input.resolve() == args.output.resolve():
        parser.error('use a separate output path to preserve the raw capture')

    capture = read_clover_capture(args.input)
    if capture is None:raise FileNotFoundError(args.input)
    if capture.get('capture_method') == METHOD:
        output = parse_structured_capture(capture)
        output['source']['response_path'] = str(args.input)
        atomic_json(args.output, output)
        count = sum(len(s['items']) for s in output['menu_sections'])
        print(f'Wrote {args.output} ({len(output["menu_sections"])} sections, {count} item occurrences; '
              f'structured options={capture["options_captured"]})')
        return
    if 'catalog' in capture or 'schema_version' in capture:
        raise CatalogError('Unsupported Clover capture format')
    items = capture.get("items") or []
    modifiers = capture.get("modifiers") or {}

    sections: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    fixed_count = 0
    unresolved_count = 0
    options_captured = capture.get("options_captured", True)
    still_zero_count = 0
    mismatch_count = 0

    for entry in items:
        name = entry.get("name")
        if not name:
            continue
        section_name = entry.get("section") or "Uncategorized"
        if section_name not in sections:
            sections[section_name] = []
            order.append(section_name)

        parsed_item: dict[str, Any] = {
            "title": name,
            "ingredients_or_description": entry.get("description") or "",
            "price": entry.get("price"),
        }

        is_zero = entry.get("price") is None or entry.get("price") == "$0.00"
        href = entry.get("href")
        if is_zero and not options_captured:
            # The scrape never opened this item, so its real price - which on
            # Clover lives in a required modifier group - was never available.
            # Flag it rather than letting "$0.00" pass as a price.
            parsed_item.setdefault("review_flags", []).append(
                "price unresolved: options were not captured (--no-options)"
            )
            unresolved_count += 1
        elif is_zero and href is not None and href in modifiers:
            groups = modifiers[href]
            final_price, notes, flags = resolve_item_price(0.0, groups)
            parsed_item["price"] = f"${final_price:.2f}"
            if notes:
                parsed_item["ingredients_or_description"] = "; ".join(notes)
            if flags:
                parsed_item["review_flags"] = flags
                mismatch_count += 1
            if final_price == 0.0:
                parsed_item.setdefault("review_flags", []).append(
                    "price still $0.00 after checking modifiers - no required priced option found"
                )
                still_zero_count += 1
            else:
                fixed_count += 1

        sections[section_name].append(parsed_item)

    output = {
        "source": {
            "response_path": str(args.input),
            "url": capture.get("final_url") or capture.get("source_url") or "",
            "json_ld_used": capture.get("json_ld_used", False),
            "options_captured": options_captured,
        },
        "menu_sections": [{"section": name, "items": sections[name]} for name in order],
    }
    args.output.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")

    section_count = len(output["menu_sections"])
    item_count = sum(len(section["items"]) for section in output["menu_sections"])
    suffix = ""
    if not options_captured:
        suffix = f"; OPTIONS NOT CAPTURED - {unresolved_count} items left unpriced"
    print(
        f"Wrote {args.output} ({section_count} sections, {item_count} items, "
        f"{fixed_count} $0.00 prices fixed, {still_zero_count} still $0.00 for review, "
        f"{mismatch_count} rule/input-type mismatches flagged{suffix})"
    )


if __name__ == "__main__":
    main()
