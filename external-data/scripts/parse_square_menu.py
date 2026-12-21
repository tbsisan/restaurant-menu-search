#!/usr/bin/env python3
"""Parse a Square Online v28 structured capture or a legacy DOM extraction.

For v28 captures produced by ``scrape_square_menu.py`` (``platform == 'square'``,
``schema_version == 1`` with ``inventory``), validates verified worker captures
with ``validate_capture`` when ``capture_run`` is present, deduplicates
identical modifier groups into ``option_groups_table`` (keyed by platform group
ID plus content hash so product-specific rule differences stay separate), and
emits ``items`` + ``menu_sections`` directly consumable by
``menu_matcher.adapters.load_menu``.

Legacy DOM extractions (``{result: [{category, name, description, price, badge}, ...]}``)
remain supported through the original fallback path.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any


def _format_cents(value: int | None) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return f"${value / 100:.2f}"
    return None


def _normalize_option_group(group: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Square v28 modifier group for deduplication and menu_matcher."""
    choices = []
    for choice in group.get("choices") or []:
        choices.append({
            "id": choice.get("platform_choice_id"),
            "platform_choice_id": choice.get("platform_choice_id"),
            "name": choice.get("name") or "",
            "label": choice.get("label") or "",
            "display_name": choice.get("display_name") or "",
            "price_cents": choice.get("price_cents"),
            "price_basis": choice.get("price_basis"),
            "selected_by_default": bool(choice.get("selected_by_default")),
            "hidden": bool(choice.get("hidden")),
            "sold_out": bool(choice.get("sold_out")),
            "display_order": choice.get("display_order"),
        })
    normalized: dict[str, Any] = {
        "platform_group_id": group.get("platform_group_id"),
        "name": group.get("name") or "",
        "type": group.get("type") or "choice",
        "required": bool(group.get("required")),
        "display_order": group.get("display_order"),
        "min_choices": group.get("min_choices"),
        "max_choices": group.get("max_choices"),
        "maximum_semantics": group.get("maximum_semantics"),
        "source_rules": group.get("source_rules"),
        "hidden": bool(group.get("hidden")),
        "options": choices,
    }
    for extra in ("max_length", "quantity_rules", "source_conversational"):
        if extra in group:
            normalized[extra] = group[extra]
    return normalized


def _group_table_key(normalized_group: dict[str, Any]) -> str:
    raw = json.dumps(normalized_group, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:12]
    gid = normalized_group.get("platform_group_id") or "group"
    return f"{gid}:{digest}"


def is_v28_capture(payload: Any) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("platform") == "square"
        and type(payload.get("schema_version")) is int
        and payload.get("schema_version") == 1
        and isinstance(payload.get("result"), list)
        and isinstance(payload.get("inventory"), dict)
    )


def parse_v28_capture(capture: dict[str, Any], *, response_path: str | None = None, validate: bool = True) -> dict[str, Any]:
    if not is_v28_capture(capture):
        raise ValueError("Expected Square v28 schema_version=1 capture")
    if validate and isinstance(capture.get("capture_run"), dict):
        from square_capture_storage import validate_capture
        validate_capture(capture)

    sections_raw = list(capture.get("sections") or [])
    hidden_raw = list(capture.get("hidden_sections") or [])
    section_names = {s["section_id"]: s["name"] for s in sections_raw + hidden_raw if isinstance(s, dict) and s.get("section_id")}

    option_table: dict[str, dict[str, Any]] = {}
    items: list[dict[str, Any]] = []
    currency = capture.get("currency") or "USD"
    capture_mode = capture.get("order_mode") or "unknown"
    capture_verified = bool(capture.get("order_mode_verified"))

    for row in capture.get("result") or []:
        name = row.get("name")
        if not name:
            continue
        row_sections = [s["name"] for s in (row.get("sections") or []) if isinstance(s, dict) and s.get("name")]
        primary = row.get("source_primary_category")
        primary_name = None
        if isinstance(primary, dict):
            if primary.get("id") in section_names:
                primary_name = section_names[primary["id"]]
            elif primary.get("name") in row_sections:
                primary_name = primary["name"]
        category = primary_name or (row_sections[0] if row_sections else "Uncategorized")

        group_ids: list[str] = []
        for group in row.get("option_groups") or []:
            normalized = _normalize_option_group(group)
            key = _group_table_key(normalized)
            option_table.setdefault(key, normalized)
            group_ids.append(key)

        price_cents = row.get("price_cents")
        item_mode = row.get("order_mode") or capture_mode
        item: dict[str, Any] = {
            "item_id": row.get("item_id"),
            "source_product_id": row.get("source_product_id"),
            "title": name,
            "name": name,
            "category": category,
            "sections": row_sections,
            "section_ids": list(row.get("section_ids") or []),
            "ingredients_or_description": row.get("description") or "",
            "description": row.get("description") or "",
            "price": _format_cents(price_cents),
            "price_cents": price_cents,
            "price_range_cents": row.get("price_range_cents"),
            "currency": currency,
            "price_basis": "base",
            "source_price_basis": row.get("price_basis"),
            "fulfillment": item_mode,
            "order_mode_verified": bool(row.get("order_mode_verified", capture_verified)),
            "option_group_ids": group_ids,
            "variants": list(row.get("variants") or []),
            "variant_options": list(row.get("variant_options") or []),
            "option_capture_status": row.get("option_capture_status"),
            "options_captured": bool(row.get("options_captured")),
            "contextual_availability": row.get("contextual_availability"),
            "source_visibility": row.get("source_visibility"),
        }
        if "source_preparation" in row:
            item["source_preparation"] = row["source_preparation"]
        items.append(item)

    def _export_section(sec: dict[str, Any]) -> dict[str, Any]:
        return {
            "section_id": sec.get("section_id"),
            "section": sec.get("name"),
            "parent_id": sec.get("parent_id"),
            "hidden": bool(sec.get("hidden")),
            "item_ids": list(sec.get("item_ids") or []),
            "declared_hours": sec.get("declared_hours"),
            "contextual_availability": sec.get("contextual_availability"),
        }

    source: dict[str, Any] = {
        "platform": "square",
        "schema_version": capture.get("schema_version"),
        "source_schema": capture.get("source_schema"),
        "url": capture.get("source_url"),
        "restaurant": capture.get("restaurant"),
        "currency": currency,
        "order_mode": capture_mode,
        "order_mode_verified": capture_verified,
        "context": capture.get("context"),
        "effective_ready_at": capture.get("effective_ready_at"),
        "status": capture.get("status"),
        "complete": bool(capture.get("complete")),
        "completion": capture.get("completion"),
        "coverage": capture.get("coverage"),
        "inventory": capture.get("inventory"),
    }
    if response_path is not None:
        source["response_path"] = response_path

    return {
        "source": source,
        "option_groups_table": option_table,
        "items": items,
        "menu_sections": [_export_section(s) for s in sections_raw],
        "hidden_sections": [_export_section(s) for s in hidden_raw],
    }


def parse_legacy_dom(response: dict[str, Any], *, response_path: str) -> dict[str, Any]:
    entries = response.get("result") or []
    sections: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for entry in entries:
        name = entry.get("name")
        if not name:
            continue
        section_name = entry.get("category") or "Uncategorized"
        if section_name not in sections:
            sections[section_name] = []
            order.append(section_name)
        parsed_item: dict[str, Any] = {
            "title": name,
            "ingredients_or_description": entry.get("description") or "",
            "price": entry.get("price"),
        }
        if entry.get("badge"):
            parsed_item["special"] = entry["badge"]
        sections[section_name].append(parsed_item)
    return {
        "source": {"response_path": response_path},
        "menu_sections": [{"section": name, "items": sections[name]} for name in order],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Square v28 capture JSON or legacy DOM extraction JSON")
    parser.add_argument("output", type=Path)
    parser.add_argument("--no-validate", action="store_true", help="skip raw evidence replay validation on v28 captures")
    args = parser.parse_args()

    if args.input.resolve() == args.output.resolve():
        parser.error("use a separate output path to preserve the raw capture")

    response = json.loads(args.input.read_text(encoding="utf-8"))
    if is_v28_capture(response):
        output = parse_v28_capture(response, response_path=str(args.input), validate=not args.no_validate)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")
        print(
            f"Wrote {args.output} ({len(output['menu_sections'])} sections, "
            f"{len(output['items'])} items, {len(output['option_groups_table'])} unique option groups, "
            f"order_mode={output['source']['order_mode']}, verified={output['source']['order_mode_verified']})"
        )
        return

    output = parse_legacy_dom(response, response_path=str(args.input))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")
    section_count = len(output["menu_sections"])
    item_count = sum(len(section["items"]) for section in output["menu_sections"])
    badged_count = sum(1 for section in output["menu_sections"] for item in section["items"] if item.get("special"))
    print(f"Wrote {args.output} ({section_count} sections, {item_count} items, {badged_count} badged)")


if __name__ == "__main__":
    main()
