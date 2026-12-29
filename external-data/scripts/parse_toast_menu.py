#!/usr/bin/env python3
"""Parse a Toast Online Ordering menu DOM extraction and tag "Featured Items".

Restaurant scores come from Toast Local discovery. The ordering page has
a "Featured Items" rollup section at the top of the menu.

Unlike Grubhub's badge, Toast doesn't mark the item card itself when it's
featured; the only signal is which items appear inside the
`div.menu.paddedContent.featuredItems` container. But each item carries a
durable UUID in its "add-to-cart-<uuid>" testid/href
(`/order/<restaurant-slug>/item-<name-slug>_<uuid>`), and that same UUID is
reused on the duplicate card in the item's real category - so matching is
still id-based, not name-based.

Toast mounts the menu cards at once (no item virtualization/lazy scrolling
observed on the checked large menus). The companion scraper records nested
`option_groups` through browser-context GraphQL, with an explicit legacy DOM
fallback. Preserve method/receipt metadata when parsing new API captures.

Availability (sold-out) isn't handled here - only relevant once we add
ordering, not for a menu scrape - but see
external-data/menu-scraping/sold-out-detection-notes.md for how to detect
it when that's needed: a `[data-testid="menu-item-tags"] .itemTag` reading
"OUT OF STOCK", and the price `<span>` gets an extra `outOfStock` class
(price is still shown, unlike Cash App which omits it entirely).
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from menu_capture_storage import atomic_json, CheckpointError
from menu_ratings import toast_restaurant
from toast_capture_storage import read_toast_checkpoint

FEATURED_ITEMS = "Featured Items"


def restaurant_metadata(response):
    """Preserve the original observation. Older captures can have GUIDs on detail receipts."""
    if response.get("restaurant"):
        return response["restaurant"]
    sources = {response.get("source_url"), response.get("final_url")} - {None}
    guids = {context["restaurant_guid"] for item in response.get("result", [])
             if isinstance(context := item.get("request_context"), dict)
             and context.get("source_url") in sources and isinstance(context.get("restaurant_guid"), str)}
    return toast_restaurant(guids.pop()) if len(guids) == 1 else {}


def captured_options(entry: dict[str, Any], options_captured: bool) -> list[dict[str, Any]] | None:
    """Return options only when this individual card has a modal outcome.

    Incremental raw artifacts contain every currently visible card but only a
    small subset has had its configuration modal opened. Treating an unvisited
    card as ``options: []`` falsely says the item has no modifiers. New
    artifacts make success explicit; the ``option_groups`` fallback preserves
    older full captures that predate per-item status fields.
    """
    if not options_captured:
        return None
    status = entry.get("modal_capture_status")
    if status in {"captured", "confirmed_optionless"}:
        return entry.get("option_groups") or []
    if status is None and "option_groups" in entry:
        return entry.get("option_groups") or []
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path, help="DOM extraction: {result: [{item_id, section, name, description, price}, ...]}")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    if args.input.resolve() == args.output.resolve():
        parser.error('use a separate output path to preserve the raw capture')
    try:
        response = read_toast_checkpoint(args.input)
    except CheckpointError as exc:
        parser.exit(2, f'{exc}\n')
    if response is None:
        parser.error(f'capture not found: {args.input}')
    entries = response.get("result") or []
    # Older artifacts predate the flag and always captured options, so absent
    # means True.  When False, `options` is omitted entirely rather than
    # emitted empty - an empty list would claim the item has no modifiers.
    options_captured = response.get("options_captured", True)

    featured_ids = {e["item_id"] for e in entries if e.get("section") == FEATURED_ITEMS and e.get("item_id")}

    sections: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for entry in entries:
        if entry.get("section") == FEATURED_ITEMS:
            continue
        section_name = entry.get("section") or ""
        if section_name not in sections:
            sections[section_name] = []
            order.append(section_name)
        parsed_item: dict[str, Any] = {
            "title": entry.get("name") or "",
            "ingredients_or_description": entry.get("description") or "",
            "price": entry.get("price"),
        }
        if entry.get("item_id") is not None:
            parsed_item["item_id"] = str(entry["item_id"])
        for dp_key in ("dayparts", "observed_slices", "daypart_variant", "canonical_source_item_id"):
            if entry.get(dp_key) is not None:
                parsed_item[dp_key] = entry[dp_key]
        options = captured_options(entry, options_captured)
        if options is not None:
            parsed_item["options"] = options
            if entry.get('option_capture_method'):
                parsed_item['option_capture'] = {key: entry[key] for key in (
                    'option_capture_method', 'options_schema_version', 'option_tree_complete',
                    'options_scope', 'option_raw_artifact', 'request_context',
                    'toast_modifier_references', 'api_item_metadata') if key in entry}
        if entry.get("item_id") in featured_ids:
            parsed_item["special"] = "featured item"
        if entry.get("modal_error"):
            parsed_item["configuration_error"] = entry["modal_error"]
        sections[section_name].append(parsed_item)

    output = {
        "source": {"response_path": str(args.input), "options_captured": options_captured},
        "menu_sections": [{"section": name, "items": sections[name]} for name in order],
    }
    restaurant = restaurant_metadata(response)
    if restaurant:
        output["restaurant"] = restaurant
    for key in ('option_capture_methods', 'option_trees_complete'):
        if key in response:
            output['source'][key] = response[key]
    for dp_top in ('daypart_coverage', 'daypart_assessment'):
        if dp_top in response:
            output[dp_top] = response[dp_top]
    atomic_json(args.output, output)
    section_count = len(output["menu_sections"])
    item_count = sum(len(section["items"]) for section in output["menu_sections"])
    featured_count = sum(
        1 for section in output["menu_sections"] for item in section["items"] if item.get("special") == "featured item"
    )
    print(f"Wrote {args.output} ({section_count} sections, {item_count} items, {featured_count} featured)")


if __name__ == "__main__":
    main()
