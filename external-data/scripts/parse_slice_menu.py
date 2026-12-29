#!/usr/bin/env python3
"""Parse a Slice capture or offline catalog into canonical menu_matcher JSON.

Accepts validated worker captures produced by ``scrape_slice_menu.py`` (both
compacted captures using ``option_groups_table`` and legacy non-compacted
captures) as well as offline ``slice_data.parse_catalog()`` documents.

Verified worker captures (those containing ``capture_run``) are replayed and
validated via ``slice_capture_storage.validate_capture()`` by default (pass
``--no-validate`` to skip raw-evidence replay).

Recurring modifier and size-variant option groups are content-addressed into a
top-level ``option_groups_table`` (``option_groups_storage_version: 1``,
``og_<10-hex>`` references, and ``nested_group_ids`` for per-size modifiers) so
``menu_matcher.adapters.load_menu()`` transparently resolves categories, prices,
serving sizes, nested toppings/crust options, and verified pickup fulfillment
without duplicating large pizza modifier trees. Pass ``--inline-options`` to
emit expanded inline option trees instead.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from menu_capture_storage import atomic_json
from menu_options_storage import REF_PREFIX, STORAGE_VERSION, TABLE_KEY, VERSION_KEY
from slice_capture_storage import expand_slice_capture, validate_capture
from slice_contract import SliceContractError


def _format_cents(value: int | None) -> str | None:
    if type(value) is not int:
        return None
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value) / 100:.2f}"


def _intern_group(group: dict[str, Any], table: dict[str, dict[str, Any]]) -> str:
    encoded = json.dumps(
        group, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")
    gid = REF_PREFIX + hashlib.sha256(encoded).hexdigest()[:10]
    if gid not in table:
        table[gid] = group
    return gid


def is_slice_capture(payload: Any) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("platform") == "slice"
        and type(payload.get("schema_version")) is int
        and payload.get("schema_version") == 1
        and isinstance(payload.get("result"), list)
        and isinstance(payload.get("sections"), list)
    )


def _convert_modifier_group(
    group: dict[str, Any],
    table: dict[str, dict[str, Any]] | None,
    stats: dict[str, int],
) -> dict[str, Any] | str:
    stats["group_refs"] += 1
    options: list[dict[str, Any]] = []
    is_topping = group.get("kind") == "topping"
    for opt in group.get("options") or []:
        if not isinstance(opt, dict):
            continue
        stats["choices"] += 1
        price_cents = opt.get("price_cents")
        out_opt: dict[str, Any] = {
            "name": opt.get("name") or "",
            "price_cents": price_cents,
            "price": _format_cents(price_cents),
            "price_basis": opt.get("price_basis") or "additive_modifier_charge",
        }
        if opt.get("available") is not None:
            out_opt["available"] = opt["available"]
        if is_topping and isinstance(opt.get("price_records"), list) and opt["price_records"]:
            coverage_prices = {
                rec["coverage"]: rec["price_cents"]
                for rec in opt["price_records"]
                if isinstance(rec, dict) and rec.get("coverage") and type(rec.get("price_cents")) is int
            }
            if coverage_prices:
                out_opt["coverage_prices_cents"] = coverage_prices
        for nested_key in ("nested", "option_groups", "child_option_groups"):
            raw_nested = opt.get(nested_key)
            if isinstance(raw_nested, list) and raw_nested:
                converted_nested = [
                    _convert_modifier_group(ng, table, stats)
                    for ng in raw_nested
                    if isinstance(ng, dict)
                ]
                if converted_nested:
                    if table is not None:
                        out_opt["nested_group_ids"] = converted_nested
                    else:
                        out_opt["nested"] = converted_nested
                break
        options.append(out_opt)

    group_name = group.get("group") or group.get("name") or "Options"
    required = bool(group.get("required", False))
    max_sel = group.get("max_selections")
    min_sel = group.get("min_selections")
    if min_sel is None:
        min_sel = 1 if required else 0
    selection = group.get("selection") or ("single_select" if required and max_sel == 1 else "multi_select")

    out_group: dict[str, Any] = {
        "name": group_name,
        "group": group_name,
        "group_kind": "modifier",
        "kind": group.get("kind") or "choices",
        "required": required,
        "min_selections": min_sel,
        "max_selections": max_sel,
        "selection": selection,
        "price_basis": group.get("price_basis") or "additive_modifier_charge",
        "options": options,
    }
    return _intern_group(out_group, table) if table is not None else out_group


def parse_slice_capture(
    capture: dict[str, Any],
    *,
    response_path: str | None = None,
    validate: bool = True,
    dedup_options: bool = True,
) -> dict[str, Any]:
    """Validate (when requested) and project a Slice capture to canonical menu_matcher JSON."""
    if not isinstance(capture, dict):
        raise ValueError("Expected a JSON object for Slice menu input")
    expanded = expand_slice_capture(capture)
    if not is_slice_capture(expanded):
        raise SliceContractError("unsupported_capture_schema", "expected Slice schema_version=1 capture")
    if validate and isinstance(expanded.get("capture_run"), dict):
        validate_capture(expanded)

    sections_raw = list(expanded.get("sections") or [])
    hidden_raw = list(expanded.get("hidden_sections") or [])
    section_names = {
        s["section_id"]: s["section"]
        for s in sections_raw + hidden_raw
        if isinstance(s, dict) and s.get("section_id") and s.get("section")
    }

    table: dict[str, dict[str, Any]] | None = {} if dedup_options else None
    stats = {"group_refs": 0, "choices": 0, "variants": 0, "options_captured_items": 0}
    raw_mode = expanded.get("order_mode")
    capture_verified = bool(expanded.get("order_mode_verified"))
    capture_fulfillment = raw_mode if (capture_verified and isinstance(raw_mode, str) and raw_mode) else "unknown"

    items: list[dict[str, Any]] = []
    for row in expanded.get("result") or []:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if not name:
            continue
        row_section_ids = list(row.get("section_ids") or [])
        row_sections = [section_names[sid] for sid in row_section_ids if sid in section_names]
        primary_category = row.get("section") or (row_sections[0] if row_sections else "Uncategorized")
        if primary_category and primary_category not in row_sections:
            row_sections = [primary_category, *row_sections]

        raw_variants = [v for v in (row.get("variants") or []) if isinstance(v, dict)]
        stats["variants"] += len(raw_variants)
        if row.get("options_captured") is True:
            stats["options_captured_items"] += 1

        variants_out: list[dict[str, Any]] = []
        size_options: list[dict[str, Any]] = []
        single_variant_groups: list[dict[str, Any] | str] = []

        for variant in raw_variants:
            v_price_cents = variant.get("price_cents")
            v_groups_raw = variant.get("option_groups")
            v_converted: list[dict[str, Any] | str] = []
            if isinstance(v_groups_raw, list) and v_groups_raw:
                v_converted = [
                    _convert_modifier_group(g, table, stats)
                    for g in v_groups_raw
                    if isinstance(g, dict)
                ]
            v_entry: dict[str, Any] = {
                "variant_id": variant.get("variant_id"),
                "name": variant.get("name") or "",
                "price_cents": v_price_cents,
                "price": _format_cents(v_price_cents),
                "price_basis": variant.get("price_basis") or "absolute_item_price",
                "stock_status": variant.get("stock_status"),
                "option_capture_status": variant.get("option_capture_status"),
            }
            if table is not None:
                v_entry["option_group_ids"] = v_converted
            else:
                v_entry["options"] = v_converted
            variants_out.append(v_entry)

            if len(raw_variants) > 1:
                stats["choices"] += 1
                size_opt: dict[str, Any] = {
                    "name": variant.get("name") or "",
                    "price_cents": v_price_cents,
                    "price": _format_cents(v_price_cents),
                    "price_basis": "absolute_item_price",
                }
                if variant.get("stock_status") in ("available", "out_of_stock"):
                    size_opt["available"] = variant["stock_status"] == "available"
                if v_converted:
                    if table is not None:
                        size_opt["nested_group_ids"] = v_converted
                    else:
                        size_opt["nested"] = v_converted
                size_options.append(size_opt)
            else:
                single_variant_groups = v_converted

        item_option_groups: list[dict[str, Any] | str] = []
        if len(raw_variants) > 1:
            stats["group_refs"] += 1
            size_group: dict[str, Any] = {
                "name": "Size",
                "group": "Size",
                "group_kind": "variant",
                "required": True,
                "min_selections": 1,
                "max_selections": 1,
                "selection": "single_select",
                "price_basis": "absolute_item_price",
                "options": size_options,
            }
            item_option_groups.append(_intern_group(size_group, table) if table is not None else size_group)
        else:
            item_option_groups = single_variant_groups

        price_cents = row.get("price_cents")
        currency = row.get("currency") or "USD"
        item_verified = bool(row.get("order_mode_verified", capture_verified))
        item_mode = row.get("order_mode") or raw_mode
        item_fulfillment = item_mode if (item_verified and isinstance(item_mode, str) and item_mode) else "unknown"
        description = row.get("description") or ""
        item_id = row.get("item_id")

        item: dict[str, Any] = {
            "id": item_id,
            "item_id": item_id,
            "name": name,
            "title": name,
            "category": primary_category,
            "sections": row_sections,
            "section_ids": row_section_ids,
            "description": description,
            "ingredients_or_description": description,
            "price": _format_cents(price_cents),
            "price_cents": price_cents,
            "currency": currency,
            "price_basis": "base",
            "source_price_basis": row.get("price_basis"),
            "fulfillment": item_fulfillment,
            "order_mode_verified": item_verified,
            "variants": variants_out,
            "options_captured": bool(row.get("options_captured")),
            "option_capture_status": row.get("option_capture_status"),
            "stock_status": row.get("stock_status"),
            "is_best_seller": row.get("is_best_seller"),
            "is_house_favorite": row.get("is_house_favorite"),
        }
        if table is not None:
            item["option_group_ids"] = item_option_groups
        else:
            item["options"] = item_option_groups
        items.append(item)

    def _export_section(sec: dict[str, Any]) -> dict[str, Any]:
        return {
            "section_id": sec.get("section_id"),
            "section": sec.get("section"),
            "description": sec.get("description") or "",
            "is_displayed": bool(sec.get("is_displayed", True)),
            "item_ids": list(sec.get("item_ids") or []),
            "availabilities": list(sec.get("availabilities") or []),
            "shipping_type": sec.get("shipping_type"),
        }

    source: dict[str, Any] = {
        "platform": "slice",
        "schema_version": expanded.get("schema_version"),
        "source_schema": expanded.get("source_schema"),
        "url": expanded.get("source_url"),
        "restaurant": expanded.get("restaurant"),
        "timezone": expanded.get("timezone"),
        "currency": "USD",
        "order_mode": capture_fulfillment,
        "order_mode_verified": capture_verified,
        "context": expanded.get("context"),
        "status": expanded.get("status"),
        "complete": bool(expanded.get("complete")),
        "completion": expanded.get("completion"),
        "inventory": expanded.get("inventory"),
    }
    if response_path is not None:
        source["response_path"] = response_path

    output: dict[str, Any] = {
        "schema_version": 1,
        "provider": "slice",
        "source": source,
        "restaurant": expanded.get("restaurant"),
        "counts": {
            "categories": len(sections_raw),
            "hidden_categories": len(hidden_raw),
            "items": len(items),
            "hidden_items": len(expanded.get("hidden_result") or []),
            "variants": stats["variants"],
            "options_captured_items": stats["options_captured_items"],
            "option_group_refs": stats["group_refs"],
            "option_groups_unique": len(table) if table is not None else stats["group_refs"],
            "option_choices": stats["choices"],
        },
        "items": items,
        "menu_sections": [_export_section(s) for s in sections_raw if isinstance(s, dict)],
        "hidden_sections": [_export_section(s) for s in hidden_raw if isinstance(s, dict)],
    }
    if table is not None:
        output[VERSION_KEY] = STORAGE_VERSION
        output[TABLE_KEY] = table
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input", type=Path, help="Slice capture JSON (compacted or legacy) or offline catalog JSON")
    parser.add_argument("output", type=Path, help="Canonical parsed menu JSON output path")
    parser.add_argument("--no-validate", action="store_true", help="skip raw evidence replay validation on worker captures")
    parser.add_argument(
        "--inline-options",
        action="store_true",
        help="write expanded inline options per item instead of deduplicated option_groups_table",
    )
    args = parser.parse_args()

    if args.input.resolve() == args.output.resolve():
        parser.error("use a separate output path to preserve the raw capture")

    document = json.loads(args.input.read_text(encoding="utf-8"))
    parsed = parse_slice_capture(
        document,
        response_path=str(args.input),
        validate=not args.no_validate,
        dedup_options=not args.inline_options,
    )
    atomic_json(args.output, parsed)
    extra = f", {len(parsed[TABLE_KEY])} unique option groups" if TABLE_KEY in parsed else " (inline options)"
    print(
        f"Wrote {args.output} ({parsed['counts']['categories']} sections, "
        f"{parsed['counts']['items']} items, {parsed['counts']['variants']} variants{extra}, "
        f"order_mode={parsed['source']['order_mode']}, verified={parsed['source']['order_mode_verified']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
