#!/usr/bin/env python3
"""Parse Uber Eats menu JSON-LD with separately captured card ratings.

The sampled JSON-LD contains names/descriptions/prices but no item IDs.
New DOM captures preserve item_id and section_name. Ratings from repeated
cards merge only within one ID. Use an explicit schema identifier when
available; otherwise require a unique ID consistent with the name, known
price and captured category. Ambiguous candidates remain unlinked.

Featured carousel membership/rank, thumbs-up percentage/count and Popular
badges remain separate signals. Physical category and carousel copies of
one item may contribute different signals without implying different IDs.

Historical captures without IDs retain the previous name-only behavior;
those artifacts cannot establish identity between same-name listings.
"""

from __future__ import annotations

import argparse
import html
import json
from pathlib import Path
from decimal import Decimal, InvalidOperation
from typing import Any

from menu_capture_storage import atomic_json


def flatten_sections(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        sections: list[dict[str, Any]] = []
        for item in value:
            sections.extend(flatten_sections(item))
        return sections
    return []


def parse_price(item: dict[str, Any]) -> str | None:
    offers = item.get("offers")
    if isinstance(offers, dict):
        price = offers.get("price")
        return str(price) if price is not None else None
    return None


def price_key(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        price = Decimal(str(value).strip().removeprefix('$').replace(',', '').removesuffix('+'))
        return price if price.is_finite() else None
    except InvalidOperation:
        return None


def merge_id_ratings(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine copies of one known ID, retaining category and carousel signals."""
    merged = dict(entries[0])
    rated = [e for e in entries if e.get('like_percent') is not None]
    if rated:
        chosen = max(rated, key=lambda e: e.get('like_review_count') or 0)
        for key in ('like_percent', 'like_review_count', 'like_review_count_text', 'like_review_count_kind'):
            merged[key] = chosen.get(key)
    for key in ('feedback_source', 'feedback_observed_at'):
        if value := next((e[key] for e in entries if e.get(key)), None):
            merged[key] = value
    merged['in_featured_carousel'] = any(e.get('in_featured_carousel') for e in entries)
    merged['is_popular'] = any(e.get('is_popular') for e in entries)
    ranked = [e for e in entries if e.get('featured_rank') is not None]
    if ranked:
        merged['featured_rank'] = next((e['featured_rank'] for e in ranked
                                        if e.get('in_featured_carousel')), ranked[0]['featured_rank'])
    return merged


def link_id_rating(item: dict[str, Any], section_name: str,
                   entries: list[dict[str, Any]]) -> tuple[dict | None, dict]:
    """Bridge ID-less JSON-LD conservatively; never combine different card IDs."""
    identified = [e for e in entries if isinstance(e.get('item_id'), str) and e['item_id']]
    source_id = item.get('identifier') or item.get('@id')
    if isinstance(source_id, dict):
        source_id = source_id.get('value')
    if isinstance(source_id, str) and source_id:
        copies = [e for e in identified if e['item_id'] == source_id]
        metadata = {'platform_item_id': source_id}
        if copies:
            return merge_id_ratings(copies), {**metadata, 'ratings_link_method': 'item_id'}
        return None, {**metadata, 'ratings_link_status': 'unmatched'}

    name = html.unescape(item['name']).strip()
    copies = [e for e in identified if html.unescape(e.get('name') or '').strip() == name]
    price = price_key(parse_price(item))
    if price is not None:
        copies = [e for e in copies if price_key(e.get('price')) == price]
    candidates = copies
    has_sections = any(e.get('section_name') for e in copies)
    if has_sections:
        candidates = [e for e in copies if (e.get('section_name') or '').strip() == section_name
                      and not e.get('in_featured_carousel')]
    ids = sorted({e['item_id'] for e in candidates})
    if len(ids) != 1:
        if ids:
            return None, {'ratings_link_status': 'ambiguous', 'ratings_candidate_item_ids': ids}
        return None, {'ratings_link_status': 'unmatched'}
    matched = [e for e in copies if e['item_id'] == ids[0]]
    method = 'name'
    if price is not None:
        method += '_price'
    if has_sections:
        method += '_section'
    return merge_id_ratings(matched), {'platform_item_id': ids[0], 'ratings_link_method': method + '_unique_id'}


def parse_menu(menu: dict[str, Any], ratings_by_name: dict[str, dict[str, Any]],
               ratings_entries: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    parsed_sections: list[dict[str, Any]] = []
    for section in flatten_sections(menu.get("hasMenuSection", [])):
        # Skip the "Featured items" rollup section itself: it duplicates items
        # that already live under their real category (Tacos, Burritos, ...),
        # and its entries carry no description here, only a name.
        if section.get("name") == "Featured items":
            continue
        items = []
        for item in flatten_sections(section.get("hasMenuItem", [])):
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            # Uber Eats' JSON-LD HTML-escapes text (e.g. "Chips &amp; Salsa"),
            # unlike the carousel DOM extraction, which is already decoded.
            name = html.unescape(name)
            parsed_item: dict[str, Any] = {
                "title": name,
                "ingredients_or_description": html.unescape(item.get("description") or ""),
                "price": parse_price(item),
            }
            if ratings_entries is not None:
                rating, linkage = link_id_rating(item, html.unescape(section.get('name') or '').strip(), ratings_entries)
                parsed_item.update(linkage)
            else:
                # Backward compatibility for historical captures without IDs.
                rating = ratings_by_name.get(name)
            if rating is not None:
                if rating.get("in_featured_carousel"):
                    parsed_item["special"] = "featured item"
                    parsed_item["featured_rank"] = rating.get("featured_rank")
                if rating.get("like_percent") is not None:
                    parsed_item["like_percent"] = rating["like_percent"]
                    parsed_item["like_review_count"] = rating.get("like_review_count")
                if rating.get("is_popular"):
                    parsed_item["popular"] = True
                for key in ("featured_rank", "like_review_count_text", "like_review_count_kind",
                            "feedback_source", "feedback_observed_at"):
                    if rating.get(key) is not None:
                        parsed_item[key] = rating[key]
            items.append(parsed_item)
        parsed_sections.append({"section": html.unescape(section.get("name") or ""), "items": items})
    return parsed_sections


def validate_menu_scripts(scripts: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Require usable regular-category items before either capture path succeeds."""
    error = 'Uber Eats menu JSON-LD not found or contains no usable menu items'
    if not isinstance(scripts, list) or not scripts:
        raise ValueError(error)
    parsed_scripts = []
    for script in scripts:
        if not isinstance(script, str):
            raise ValueError('Invalid Uber Eats JSON-LD script: expected a JSON string')
        value = json.loads(script)
        if isinstance(value, dict):
            parsed_scripts.append(value)
    restaurant = next((s for s in parsed_scripts if s.get('@type') == 'Restaurant'), None)
    menu = restaurant.get('hasMenu') if restaurant else None
    if not isinstance(menu, dict) or not any(s['items'] for s in parse_menu(menu, {})):
        raise ValueError(error)
    return parsed_scripts, restaurant


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path, help="Raw JSON-LD response (Camoufox REST eval wrapper: {result: [...]})")
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--ratings",
        type=Path,
        default=None,
        help=(
            "All-item-card DOM extraction, one entry per store-item card including "
            "the featured carousel's duplicates (Camoufox REST eval wrapper: {result: [...]})"
        ),
    )
    args = parser.parse_args()

    try:
        response = json.loads(args.input.read_text())
        if not isinstance(response, dict):
            raise ValueError('Invalid Uber Eats capture: expected a result wrapper')
        parsed_scripts, restaurant = validate_menu_scripts(response.get('result'))
    except ValueError as exc:
        parser.error(str(exc))
    menu = restaurant['hasMenu']
    faq = next((s for s in parsed_scripts if s.get("@type") == "FAQPage"), {})

    ratings_by_name: dict[str, dict[str, Any]] = {}
    ratings_entries = []
    if args.ratings is not None:
        ratings_response = json.loads(args.ratings.read_text())
        ratings_entries = ratings_response.get('result') or []
        for entry in ratings_entries:
            name = entry.get("name")
            if not name:
                continue
            # The carousel re-renders 19 items that also appear in their real
            # category section, so the same name can show up twice in this
            # DOM dump. Prefer the carousel copy since it carries the rank badge.
            existing = ratings_by_name.get(name)
            if existing is None or (entry.get("in_featured_carousel") and not existing.get("in_featured_carousel")):
                ratings_by_name[name] = entry

    output = {
        "source": {
            "response_path": str(args.input),
            "ratings_path": str(args.ratings) if args.ratings is not None else "",
            "url": restaurant.get("url") or "",
        },
        "restaurant": {
            "name": restaurant.get("name") or "",
            "address": restaurant.get("address") or {},
            "telephone": restaurant.get("telephone") or "",
            "serves_cuisine": restaurant.get("servesCuisine") or [],
            "aggregate_rating": restaurant.get("aggregateRating") or {},
            "description": restaurant.get("description") or "",
        },
        "menu_sections": parse_menu(menu, ratings_by_name,
                                    ratings_entries if any(e.get('item_id') for e in ratings_entries) else None),
        "faq": faq.get("mainEntity") or [],
    }
    if isinstance(response.get('capture'), dict):
        output['extraction_notes'] = {
            'requested_order_mode': response['capture'].get('order_mode'),
            'order_mode_verified': False,
            'complete': False,
            'price_source': 'seo_reference_not_authoritative_prices',
            'capture_id': response['capture'].get('capture_id'),
        }
    atomic_json(args.output, output)
    section_count = len(output["menu_sections"])
    item_count = sum(len(section["items"]) for section in output["menu_sections"])
    featured_matched = sum(
        1
        for section in output["menu_sections"]
        for item in section["items"]
        if item.get("special") == "featured item"
    )
    rated_matched = sum(
        1 for section in output["menu_sections"] for item in section["items"] if item.get("like_percent") is not None
    )
    popular_matched = sum(
        1 for section in output["menu_sections"] for item in section["items"] if item.get("popular")
    )
    featured_total = sum(1 for r in ratings_by_name.values() if r.get("in_featured_carousel"))
    if any(e.get('item_id') for e in ratings_entries):
        featured_total = len({e['item_id'] for e in ratings_entries
                              if e.get('item_id') and e.get('in_featured_carousel')})
    print(
        f"Wrote {args.output} ({section_count} sections, {item_count} items, "
        f"{featured_matched}/{featured_total} featured items matched, "
        f"{rated_matched}/{item_count} items have a like rating, "
        f"{popular_matched} popular)"
    )


if __name__ == "__main__":
    main()
