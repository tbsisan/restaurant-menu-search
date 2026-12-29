#!/usr/bin/env python3
"""Turn a spike_doordash_network_capture.py harvest into project-standard menu JSON.

Input is the `harvest` output (one entry per item, each holding the raw
`data.itemPage` payload from DoorDash's /graphql/itemPage endpoint); a single
raw `{"data": {"itemPage": ...}}` file is also accepted for spot checks.

## Why this parser's `options` shape differs from the other platforms'

Every other parser here emits a flat `options: {group_name: [option, ...]}`,
because those platforms only ever expose one level of modifiers. DoorDash
returns a *tree*: an option can carry its own modifier groups in
`nestedExtrasList`. Confirmed live on Hungry Howie's "Build Your Own" - each
size holds a full set of groups priced for that size:

    Meats            Junior   Small  Medium   Large  X-Large
      Pepperoni        1.37    1.71    1.94    2.29     2.52

Rezku needed a click-per-size to see that; here it's one response.

Flattening it into `price_by_size` (parse_rezku_menu.py's approach) is lossy,
because on DoorDash *availability* varies by size and not just price:

    Styles   Junior  -> Original Round
             Small   -> Original Round, Gluten Free Crust* (+$3.45)
             Medium  -> Original Round, Thin Crust, Stuffed Crust (+$3.44)
             X-Large -> Original Round

Merged into one list, "Stuffed Crust" would hold prices for Medium/Large and
nothing for Junior - indistinguishable from "free in Junior". Since the product
needs to answer "which sizes can I get gluten free?", that distinction is
load-bearing, so the tree is preserved verbatim in `options`.

## The three layers each item gets

- `options`    - the faithful tree. Powers the size/style picker UI.
- `option_index` - every option in the tree flattened to one row each, carrying
  the parent selections it's available under and its price under each. Powers
  search ("show me gluten free") without walking the tree.
- `dietary_badges` - derived, for result-card badges ("Gluten free available"),
  each carrying the same availability detail so the card and the picker agree.

Plus `price_min`/`price_max`, computed over *required* groups only (recursing
into the cheapest/priciest parent), so a search result can show a real range
rather than a bare "from $5.75" that no configuration can actually buy.

## Two DoorDash-specific gotchas this handles

- **Cross-sell groups are not modifiers.** A group with `type == "item"`
  ("Recommended Beverages", "Add Drinks With DoubleDash") lists *other menu
  items* as upsells - left in `options` it would make a six-pack of beer look
  like a taco topping. These are split out into `cross_sell` and excluded from
  `options`, `option_index` and pricing. The `type` field is the reliable
  discriminator; `nextCursor` is not (it's set on only some cross-sell options).
- **`dietaryTagsList` is always empty.** Checked across 1,443 options on two
  restaurants: never populated. So dietary badges are keyword-derived from
  option names, which is a heuristic - see DIETARY_PATTERNS.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Iterator

from menu_options_storage import compact_parsed_menu, expand_doordash_harvest
from menu_ratings import FEEDBACK_FIELDS, card_feedback

# Groups DoorDash marks as `item` are upsells pointing at other menu items,
# not modifiers of this one.
MODIFIER_GROUP_TYPE = "extra_option"
CROSS_SELL_GROUP_TYPE = "item"

# dietaryTagsList is never populated (verified), so these are matched against
# option names. Heuristic by nature: "Gluten Free Crust*" matches, but a
# restaurant that writes "GF crust" would not. Kept deliberately narrow -
# a false positive on a dietary badge is worse than a miss.
DIETARY_PATTERNS: list[tuple[str, str, re.Pattern[str]]] = [
    ("gluten_free", "Gluten free available", re.compile(r"gluten[\s_-]?free|\bGF\b", re.I)),
    ("vegan", "Vegan option available", re.compile(r"\bvegan\b", re.I)),
    ("vegetarian", "Vegetarian option available", re.compile(r"\bvegetarian\b", re.I)),
    ("dairy_free", "Dairy free available", re.compile(r"dairy[\s_-]?free", re.I)),
    ("cauliflower_crust", "Cauliflower crust available", re.compile(r"cauliflower", re.I)),
]


def money(unit_amount: Any) -> float:
    """DoorDash prices are integer cents."""
    try:
        return round(int(unit_amount) / 100.0, 2)
    except (TypeError, ValueError):
        return 0.0


def is_modifier(group: dict[str, Any]) -> bool:
    return (group.get("type") or MODIFIER_GROUP_TYPE) == MODIFIER_GROUP_TYPE


def build_group(group: dict[str, Any]) -> dict[str, Any]:
    """One modifier group, recursing into each option's nested groups."""
    options = []
    for opt in group.get("options") or []:
        entry: dict[str, Any] = {
            "name": opt.get("name") or "",
            "price": money(opt.get("unitAmount")),
            "description": opt.get("description") or "",
        }
        if opt.get("defaultQuantity"):
            entry["default_quantity"] = opt["defaultQuantity"]
        nested = [build_group(g) for g in (opt.get("nestedExtrasList") or []) if is_modifier(g)]
        if nested:
            entry["nested"] = nested
        options.append(entry)
    return {
        "group": group.get("name") or "Options",
        "required": not group.get("isOptional", True),
        "min_select": group.get("minNumOptions"),
        "max_select": group.get("maxNumOptions"),
        "free_count": group.get("numFreeOptions") or 0,
        "selection": group.get("selectionNode"),
        "options": options,
    }


def build_cross_sell(group: dict[str, Any]) -> dict[str, Any]:
    return {
        "group": group.get("name") or "Recommended",
        "items": [
            {"name": o.get("name") or "", "price": money(o.get("unitAmount"))}
            for o in group.get("options") or []
        ],
    }


def required_bounds(groups: list[dict[str, Any]]) -> tuple[float, float]:
    """Cheapest and priciest way to satisfy the *required* groups in `groups`,
    recursing so a required group nested under a size counts too. Optional
    groups are ignored - their max is unbounded and meaningless as a range."""
    low = high = 0.0
    for group in groups:
        if not group.get("required"):
            continue
        options = group.get("options") or []
        if not options:
            continue
        picks = group.get("min_select") or 1
        lows, highs = [], []
        for opt in options:
            nested_low, nested_high = required_bounds(opt.get("nested") or [])
            lows.append(opt["price"] + nested_low)
            highs.append(opt["price"] + nested_high)
        low += sum(sorted(lows)[:picks])
        high += sum(sorted(highs, reverse=True)[:picks])
    return round(low, 2), round(high, 2)


def walk_options(
    groups: list[dict[str, Any]],
    parent_group: str | None = None,
    parent_option: str | None = None,
) -> Iterator[tuple[dict[str, Any], dict[str, Any], str | None, str | None]]:
    """Yield (group, option, parent_group, parent_option) for the whole tree."""
    for group in groups:
        for opt in group.get("options") or []:
            yield group, opt, parent_group, parent_option
            yield from walk_options(opt.get("nested") or [], group["group"], opt["name"])


def build_option_index(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten the tree to one row per (group, option name), recording which
    parent selections it's available under and its price under each. This is
    what search queries hit - it answers "is gluten free available, and in
    which sizes?" without a tree walk."""
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for group, opt, parent_group, parent_option in walk_options(groups):
        key = (group["group"], opt["name"])
        row = index.get(key)
        if row is None:
            row = {
                "name": opt["name"],
                "group": group["group"],
                "required": group["required"],
                "parent_group": parent_group,
            }
            if parent_group is None:
                row["price"] = opt["price"]
            else:
                row["available_when"] = []
                row["price_by_parent"] = {}
            index[key] = row
        if parent_group is not None and parent_option is not None:
            row.setdefault("available_when", []).append(parent_option)
            row.setdefault("price_by_parent", {})[parent_option] = opt["price"]
    return list(index.values())


def build_dietary_badges(option_index: list[dict[str, Any]], item_text: str) -> list[dict[str, Any]]:
    badges = []
    for tag, label, pattern in DIETARY_PATTERNS:
        matches = [
            {
                "option": row["name"],
                "group": row["group"],
                "parent_group": row.get("parent_group"),
                "available_when": row.get("available_when"),
                "price_by_parent": row.get("price_by_parent"),
                "price": row.get("price"),
            }
            for row in option_index
            if pattern.search(row["name"])
        ]
        if matches:
            badges.append({"tag": tag, "label": label, "matches": matches})
        elif pattern.search(item_text):
            badges.append({"tag": tag, "label": label, "matches": []})
    return badges


def section_memberships(entry: dict[str, Any]) -> list[str]:
    """Return every category where DoorDash rendered this item, in order.

    New harvests keep a `sections` list because a virtualized revisit can show
    one item both in its menu category and in a recommendation shelf.  Older
    harvests have only `section`; accepting both keeps the raw-artifact schema
    backward compatible without making collection order choose a category.
    """
    raw = entry.get("sections")
    values = raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []
    memberships: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        section = value.strip()
        if section and section not in memberships:
            memberships.append(section)
    legacy = entry.get("section")
    if isinstance(legacy, str) and legacy.strip() and legacy.strip() not in memberships:
        memberships.append(legacy.strip())
    return memberships or ["Uncategorized"]


def parse_item(entry: dict[str, Any]) -> dict[str, Any] | None:
    page = entry.get("item_page")
    if not page:
        return None
    header = page.get("itemHeader") or {}
    raw_groups = page.get("optionLists") or []

    groups = [build_group(g) for g in raw_groups if is_modifier(g)]
    cross_sell = [build_cross_sell(g) for g in raw_groups if (g.get("type") == CROSS_SELL_GROUP_TYPE)]

    base = money(header.get("unitAmount"))
    low, high = required_bounds(groups)
    option_index = build_option_index(groups)
    description = header.get("description") or entry.get("description") or ""
    title = header.get("name") or entry.get("name") or ""

    item: dict[str, Any] = {
        "title": title,
        "ingredients_or_description": description,
        "price": f"${base + low:.2f}",
        "price_min": round(base + low, 2),
        "price_max": round(base + high, 2),
        "options": groups,
        "option_index": option_index,
        "section_memberships": section_memberships(entry),
    }
    note = " ".join(str(header.get("secondaryDescription") or "").split())
    if note:
        item["description_note"] = note  # DoorDash's own caption, e.g. "Description generated by DoorDash using AI".
    if description and "using ai" in note.lower():
        item["description_ai_generated"] = True
    if entry.get("item_id") is not None:
        item["source_item_id"] = str(entry["item_id"])
    if entry.get("canonical_source_item_id") is not None:
        item["canonical_source_item_id"] = str(entry["canonical_source_item_id"])
    if entry.get("daypart_variant") is True:
        item["daypart_variant"] = True
    if isinstance(entry.get("dayparts"), list) and entry["dayparts"]:
        item["dayparts"] = list(entry["dayparts"])
    if isinstance(entry.get("observed_slices"), list) and entry["observed_slices"]:
        item["observed_slices"] = list(entry["observed_slices"])
    for key in FEEDBACK_FIELDS:
        if entry.get(key) is not None:
            item[key] = entry[key]
    if cross_sell:
        item["cross_sell"] = cross_sell
    badges = build_dietary_badges(option_index, f"{title} {description}")
    if badges:
        item["dietary_badges"] = badges
    # Card-level sentiment is collected separately from itemPage because the
    # GraphQL response contains option trees but not visible item ratings.
    # Preserve null when DoorDash does not display an item score for a store.
    if "like_percent" in entry:
        item["like_percent"] = entry.get("like_percent")
        item["like_review_count"] = entry.get("like_review_count")
    return item


def load_entries(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    if "items" in payload:
        return payload["items"], payload.get("source_url") or ""
    page = (payload.get("data") or {}).get("itemPage")
    if page:
        return [{"item_page": page, "section": "Uncategorized", "name": None}], ""
    return [], ""


def merge_card_ratings(entries: list[dict[str, Any]], ratings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge supplemental card ratings without erasing harvest-inline values.

    A non-null value from the supplemental card collection wins because it is a
    direct card observation. Missing records and null fields mean "no new
    observation" and leave the inline harvest value intact.
    """
    ratings_by_id = {
        str(entry["item_id"]): entry
        for entry in ratings
        if isinstance(entry, dict) and entry.get("item_id") is not None
    }
    merged = [dict(entry) for entry in entries]
    for entry in merged:
        item_id = entry.get("item_id")
        rating = ratings_by_id.get(str(item_id)) if item_id is not None else None
        if not rating:
            continue
        for field in FEEDBACK_FIELDS:
            if rating.get(field) is not None:
                entry[field] = rating[field]
    return merged


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input", type=Path, help="harvest output from spike_doordash_network_capture.py")
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--ratings",
        type=Path,
        help="Optional same-store card array or complete matching .discovery.json, matched by item_id.",
    )
    parser.add_argument(
        "--restaurant-ratings",
        type=Path,
        help="Optional captured restaurant-level rating/review metadata JSON.",
    )
    parser.add_argument(
        "--inline-options",
        action="store_true",
        help="Write legacy expanded inline options per item instead of deduplicated option_groups_table.",
    )
    parser.add_argument(
        "--include-option-index",
        action="store_true",
        help="Include per-item flattened option_index in compacted output (always included with --inline-options).",
    )
    args = parser.parse_args()

    payload = expand_doordash_harvest(json.loads(args.input.read_text()))
    entries, source_url = load_entries(payload)
    feedback = dict(payload.get("item_feedback") or card_feedback(entries))
    restaurant = payload.get("restaurant") or (payload.get("discovery") or {}).get("restaurant")
    if args.ratings:
        ratings = json.loads(args.ratings.read_text(encoding="utf-8"))
        if isinstance(ratings, dict):
            if (not source_url or ratings.get("source_url") != source_url
                    or not payload.get("store_id") or str(ratings.get("store_id")) != str(payload["store_id"])
                    or (ratings.get("discovery") or {}).get("status") != "complete"):
                raise ValueError("Expected complete DoorDash discovery for this store and menu URL")
            restaurant = ratings["discovery"].get("restaurant") or restaurant
            ratings = ratings.get("items")
            # Historical harvests can contain retired or other-daypart details.
            # A complete supplied inventory defines the scope of the card index.
            feedback = {}
        if not isinstance(ratings, list):
            raise ValueError("--ratings must contain a JSON array of item-card observations")
        entries = merge_card_ratings(entries, ratings)
        for key, observation in card_feedback(ratings).items():
            feedback.setdefault(key, {}).update(observation)

    sections: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    skipped = 0
    badge_counts: dict[str, int] = {}

    for entry in entries:
        item = parse_item(entry)
        if item is None:
            skipped += 1
            continue
        for section in item["section_memberships"]:
            if section not in sections:
                sections[section] = []
                order.append(section)
            # One source item is intentionally emitted under every DoorDash
            # category where it appeared.  Its source ID and complete
            # memberships remain on each placement, so this is not a
            # collection-order-dependent duplicate.
            sections[section].append(item)
        for badge in item.get("dietary_badges") or []:
            badge_counts[badge["tag"]] = badge_counts.get(badge["tag"], 0) + 1

    output = {
        "source": {
            "response_path": str(args.input),
            "url": source_url,
            "store_id": payload.get("store_id"),
            "method": "graphql/itemPage",
            "fulfillment_type": ((payload.get("harvest") or {}).get("selection") or {}).get("fulfillment_type")
                or (payload.get("capture_context") or {}).get("itempage_requested_fulfillment_type"),
        },
        "menu_sections": [{"section": name, "items": sections[name]} for name in order],
    }
    if feedback:
        output["item_feedback"] = feedback
    if restaurant:
        output["restaurant"] = restaurant
    if args.restaurant_ratings:
        output["restaurant"] = json.loads(args.restaurant_ratings.read_text(encoding="utf-8"))
    if isinstance(payload.get("daypart_coverage"), dict):
        output["daypart_coverage"] = payload["daypart_coverage"]

    placement_count = sum(len(s["items"]) for s in output["menu_sections"])
    unique_item_count = len({
        item.get("source_item_id") or f"{section['section']}:{index}"
        for section in output["menu_sections"]
        for index, item in enumerate(section["items"])
    })
    nested = sum(
        1
        for s in output["menu_sections"]
        for it in s["items"]
        for g in it["options"]
        for o in g["options"]
        if o.get("nested")
    )
    written_output = (
        output
        if args.inline_options
        else compact_parsed_menu(output, drop_option_index=not args.include_option_index)
    )
    args.output.write_text(json.dumps(written_output, indent=2, ensure_ascii=False), encoding="utf-8")
    badge_text = ", ".join(f"{k}={v}" for k, v in sorted(badge_counts.items())) or "none"
    group_info = (
        f", {len(written_output.get('option_groups_table') or {})} deduplicated option groups"
        if not args.inline_options
        else ""
    )
    print(
        f"Wrote {args.output} ({len(output['menu_sections'])} sections, {unique_item_count} unique items, "
        f"{placement_count} category placements, "
        f"{nested} options with nested groups{group_info}, {skipped} skipped; dietary badges: {badge_text})"
    )


if __name__ == "__main__":
    main()
