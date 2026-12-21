#!/usr/bin/env python3
"""Parse a Cash App Local capture, JSON catalog, or legacy DOM extraction.

Produces project-standard parsed menu JSON compatible with
``menu_matcher.adapters.load_menu`` and ``menu_matcher.engine.option_text``.
By default, recurring modifier/variant option trees are deduplicated into a
top-level ``option_groups_table`` (using ``og_<10-hex>`` references and
``nested_group_ids``), matching ``menu_options_storage.py`` and resolved
transparently by ``menu_matcher.adapters.load_menu``.

The legacy fallback reads a DOM pass over ``[data-testid^="item-tile-container-"]``
cards grouped by their enclosing ``[data-testid^="menu-item-grid-"]`` section.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from menu_capture_storage import atomic_json

STORAGE_VERSION = 1
REF_PREFIX = "og_"


def _intern_group(group: dict[str, Any], table: dict[str, dict[str, Any]]) -> str:
    encoded = json.dumps(group, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    gid = REF_PREFIX + hashlib.sha256(encoded).hexdigest()[:10]
    if gid not in table:
        table[gid] = group
    return gid


def _format_money(cents: int | None) -> str | None:
    if cents is None:
        return None
    return f"${cents / 100:.2f}"


def _convert_modifier_group(
    group: dict[str, Any],
    table: dict[str, dict[str, Any]] | None,
    stats: dict[str, int],
) -> dict[str, Any] | str:
    stats["group_refs"] += 1
    options: list[dict[str, Any]] = []
    for choice in group.get("choices") or []:
        stats["choices"] += 1
        money = choice.get("price_money") or {}
        price_cents = money.get("amount") if isinstance(money.get("amount"), int) else None
        out_choice: dict[str, Any] = {
            "id": choice.get("id"),
            "name": choice.get("name") or "",
            "price_cents": price_cents,
            "price": _format_money(price_cents),
            "price_kind": choice.get("price_kind", "additive"),
            "selected_by_default": bool(choice.get("selected_by_default", False)),
        }
        if choice.get("availability"):
            out_choice["availability"] = choice["availability"]
        nested = choice.get("nested_groups") or []
        if nested:
            converted = [_convert_modifier_group(ng, table, stats) for ng in nested]
            if table is not None:
                out_choice["nested_group_ids"] = converted
            else:
                out_choice["nested"] = converted
        options.append(out_choice)

    min_sel = int(group.get("min_selections") or 0)
    max_sel = int(group.get("max_selections") or 0)
    out_group: dict[str, Any] = {
        "id": group.get("id"),
        "name": group.get("name") or "",
        "group_kind": "modifier",
        "type": group.get("type", "select_from_list"),
        "required": min_sel > 0,
        "min_selections": min_sel,
        "max_selections": max_sel,
        "allow_quantities": bool(group.get("allow_quantities", False)),
        "options": options,
    }
    if group.get("quantity_enforcement"):
        out_group["quantity_enforcement"] = group["quantity_enforcement"]
    return _intern_group(out_group, table) if table is not None else out_group


def _convert_variant_groups(
    item: dict[str, Any],
    table: dict[str, dict[str, Any]] | None,
    stats: dict[str, int],
) -> list[dict[str, Any] | str]:
    variant_options = item.get("variant_options") or []
    variants = item.get("variants") or []
    groups: list[dict[str, Any] | str] = []

    if variant_options:
        # When there is a single variant option axis, each choice maps 1:1 to a complete variant price.
        by_option_id: dict[str, dict[str, Any]] = {}
        if len(variant_options) == 1:
            for variant in variants:
                ids = variant.get("option_value_ids") or []
                if len(ids) == 1:
                    by_option_id[ids[0]] = variant
        for opt_set in variant_options:
            stats["group_refs"] += 1
            choices: list[dict[str, Any]] = []
            for choice in opt_set.get("choices") or []:
                stats["choices"] += 1
                matched = by_option_id.get(choice.get("id"))
                money = (matched or {}).get("price_money") or {}
                price_cents = money.get("amount") if isinstance(money.get("amount"), int) else None
                entry: dict[str, Any] = {
                    "id": choice.get("id"),
                    "name": choice.get("name") or "",
                }
                if matched is not None:
                    entry["variant_id"] = matched.get("id")
                    entry["price_cents"] = price_cents
                    entry["price"] = _format_money(price_cents)
                    entry["price_kind"] = matched.get("price_kind", "complete")
                    if matched.get("availability"):
                        entry["availability"] = matched["availability"]
                choices.append(entry)
            out_group: dict[str, Any] = {
                "name": opt_set.get("name") or "Variant",
                "group_kind": "variant",
                "renderer": opt_set.get("renderer"),
                "required": True,
                "min_selections": 1,
                "max_selections": 1,
                "options": choices,
            }
            groups.append(_intern_group(out_group, table) if table is not None else out_group)
    elif len(variants) > 1:
        stats["group_refs"] += 1
        choices = []
        for variant in variants:
            stats["choices"] += 1
            money = variant.get("price_money") or {}
            price_cents = money.get("amount") if isinstance(money.get("amount"), int) else None
            choices.append(
                {
                    "id": variant.get("id"),
                    "name": variant.get("name") or "",
                    "price_cents": price_cents,
                    "price": _format_money(price_cents),
                    "price_kind": variant.get("price_kind", "complete"),
                }
            )
        out_group = {
            "name": "Variant",
            "group_kind": "variant",
            "required": True,
            "min_selections": 1,
            "max_selections": 1,
            "options": choices,
        }
        groups.append(_intern_group(out_group, table) if table is not None else out_group)

    return groups


def _item_min_price_cents(item: dict[str, Any]) -> tuple[int | None, str]:
    variants = item.get("variants") or []
    amounts = [
        v["price_money"]["amount"]
        for v in variants
        if isinstance(v.get("price_money"), dict) and isinstance(v["price_money"].get("amount"), int)
    ]
    currencies = [
        v["price_money"].get("currency_code")
        for v in variants
        if isinstance(v.get("price_money"), dict) and v["price_money"].get("currency_code")
    ]
    if amounts:
        return min(amounts), currencies[0] if currencies else "USD"
    price_money = item.get("price_money")
    if isinstance(price_money, dict) and isinstance(price_money.get("amount"), int):
        return price_money["amount"], price_money.get("currency_code") or "USD"
    return None, "USD"


def parse_cashapp_document(
    response: dict[str, Any],
    *,
    response_path: str | None = None,
    dedup_options: bool = True,
) -> dict[str, Any]:
    """Parse a Cash App worker capture, catalog JSON/packet, or legacy DOM dump."""
    if not isinstance(response, dict):
        raise ValueError("Expected a JSON object for Cash App menu input")

    # 1. Worker capture publication or extracted catalog (`cashapp-local-catalog-v1`)
    is_worker_capture = response.get("platform") == "cashapp" and isinstance(response.get("menu_sections"), list)
    is_extracted_catalog = response.get("source_schema") == "cashapp-local-catalog-v1" and isinstance(
        response.get("menu_sections"), list
    )
    is_raw_catalog = "catalog" in response or "body" in response

    if is_worker_capture or is_extracted_catalog or is_raw_catalog:
        if is_raw_catalog and not (is_worker_capture or is_extracted_catalog):
            from cashapp_data import decode_packet, extract_catalog

            source_catalog = {"catalog": decode_packet(response)} if "body" in response else response
            extracted = extract_catalog(source_catalog)
            raw_sections = extracted["menu_sections"]
            source_meta: dict[str, Any] = {
                "platform": "cashapp",
                "source_schema": extracted["source_schema"],
                "terminal": extracted["terminal"],
                "warnings": extracted["warnings"],
            }
            order_mode = "pickup"
        else:
            raw_sections = response["menu_sections"]
            context = response.get("context") or {}
            fulfillment = response.get("fulfillment") or {}
            order_mode = context.get("order_mode") or fulfillment.get("order_mode") or "pickup"
            source_meta = {
                "platform": "cashapp",
                "source_schema": response.get("source_schema", "cashapp-local-catalog-v1"),
            }
            for key in ("source_url", "run_id", "identity", "context", "status", "complete", "completion", "fulfillment", "published_at", "warnings"):
                if key in response:
                    source_meta[key] = response[key]
        if response_path is not None:
            source_meta["response_path"] = response_path

        table: dict[str, dict[str, Any]] | None = {} if dedup_options else None
        stats = {"group_refs": 0, "choices": 0}
        sections: list[dict[str, Any]] = []
        unique_item_ids: set[str] = set()
        total_entries = 0
        total_variations = 0

        for sec in raw_sections:
            sec_name = sec.get("section") or "Uncategorized"
            out_items: list[dict[str, Any]] = []
            for item in sec.get("items") or []:
                total_entries += 1
                item_id = item.get("id")
                if item_id is not None:
                    unique_item_ids.add(str(item_id))
                variants = item.get("variants") or []
                total_variations += len(variants)
                price_cents, currency = _item_min_price_cents(item)
                option_groups = _convert_variant_groups(item, table, stats) + [
                    _convert_modifier_group(mg, table, stats) for mg in (item.get("modifier_groups") or [])
                ]
                parsed_item: dict[str, Any] = {
                    "id": item_id,
                    "title": item.get("title") or "",
                    "ingredients_or_description": item.get("ingredients_or_description") or "",
                    "category": sec_name,
                    "category_ids": list(item.get("category_ids") or []),
                    "price": _format_money(price_cents),
                    "price_cents": price_cents,
                    "currency": currency,
                    "price_basis": "base",
                    "price_money": item.get("price_money"),
                    "fulfillment": order_mode,
                    "variants": variants,
                    "variant_options": item.get("variant_options") or [],
                    "availability": item.get("availability"),
                    "catalog_hours": item.get("catalog_hours"),
                    "fulfillment_configs": item.get("fulfillment_configs"),
                    "images": item.get("images"),
                    "options_state": item.get("options_state"),
                    "variant_default": item.get("variant_default"),
                }
                if table is not None:
                    parsed_item["option_group_ids"] = option_groups
                else:
                    parsed_item["options"] = option_groups
                out_items.append(parsed_item)

            sec_out: dict[str, Any] = {"section": sec_name, "items": out_items}
            if sec.get("id") is not None:
                sec_out["id"] = sec["id"]
            if sec.get("ordinal") is not None:
                sec_out["ordinal"] = sec["ordinal"]
            sections.append(sec_out)

        output: dict[str, Any] = {
            "source": source_meta,
            "counts": {
                "categories": len(sections),
                "items": len(unique_item_ids) if unique_item_ids else total_entries,
                "entries": total_entries,
                "variations": total_variations,
                "option_group_refs": stats["group_refs"],
                "option_groups_unique": len(table) if table is not None else stats["group_refs"],
                "option_choices": stats["choices"],
            },
            "menu_sections": sections,
        }
        if table is not None:
            output["option_groups_storage_version"] = STORAGE_VERSION
            output["option_groups_table"] = table
        return output

    # 2. Legacy DOM extraction fallback
    entries = response.get("result") or []
    sections_map: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for entry in entries:
        name = entry.get("name")
        if not name:
            continue
        section_name = entry.get("section") or "Uncategorized"
        if section_name not in sections_map:
            sections_map[section_name] = []
            order.append(section_name)
        parsed_item = {
            "title": name,
            "ingredients_or_description": entry.get("description") or "",
            "price": entry.get("price"),
        }
        sections_map[section_name].append(parsed_item)

    return {
        "source": {"response_path": response_path or ""},
        "menu_sections": [{"section": name, "items": sections_map[name]} for name in order],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "input",
        type=Path,
        help="Cash App worker capture JSON, raw catalog JSON/packet, or legacy DOM extraction",
    )
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--inline-options",
        action="store_true",
        help="Write expanded inline options per item instead of deduplicated option_groups_table.",
    )
    args = parser.parse_args()

    if args.input.resolve() == args.output.resolve():
        parser.error("use a separate output path to preserve the raw capture")

    response = json.loads(args.input.read_text(encoding="utf-8"))
    output = parse_cashapp_document(
        response,
        response_path=str(args.input),
        dedup_options=not args.inline_options,
    )
    atomic_json(args.output, output)
    section_count = len(output["menu_sections"])
    item_count = sum(len(section["items"]) for section in output["menu_sections"])
    extra = ""
    if "option_groups_table" in output:
        extra = f", {len(output['option_groups_table'])} deduplicated option groups"
    print(f"Wrote {args.output} ({section_count} sections, {item_count} items{extra})")


if __name__ == "__main__":
    main()
