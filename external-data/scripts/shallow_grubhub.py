"""Collect Grubhub pickup cards, including dayparts, without opening item details."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit
import uuid

from grubhub_capture_control import restaurant_identity
from harvest_location import location_flags
from orchestrate_grubhub_harvests import SCRAPER
from scrape_network_policy import require_resolved_route


def _section(text: str) -> str:
    return " ".join(text.casefold().split())


def _confirmed_footer(menu: dict, items: list[dict], raw: Path, url: str, store_id: str) -> dict | None:
    """A trailing empty viewport cannot overlap a card. Require independent catalog coverage."""
    notes = menu["extraction_notes"]
    traversal = notes["traversal"]
    trace = traversal["scroll_trace"]
    gaps = [g for g in traversal["overlap_gaps"] if g["status"] != "resolved"]
    if (traversal["stop_reason"] != "bottom_stable" or len(gaps) != 1
            or len(trace) != traversal["frames"] or not trace or not trace[-1]["at_bottom"]):
        return None
    gap, = gaps
    frame = gap["frame"]
    if (gap["status"] != "unresolved" or gap["reason"] not in ("no_overlap_bridge", "frontier_not_restored")
            or (gap["reason"] == "frontier_not_restored" and gap["resume_y"] < gap["forward_y"])
            or gap["forward_keys"] or gap["resume_keys"] or not 1 < frame <= len(trace)):
        return None
    # Recovery may briefly see the previous cards. Require that it reconnects
    # to those cards and finds nothing new before resuming the empty footer.
    anchors = set(gap["previous_keys"])
    if (not anchors or not anchors.issubset(i["item_id"] for i in items)
            or not any(b["anchor_overlap_count"] for b in gap["backtracks"])
            or any(set(b["visible_keys"]) - anchors for b in gap["backtracks"])):
        return None
    for row in trace[frame - 1:]:
        if row["new_items"] or row["updated_items"] or row["observed_item_count"] != traversal["observed_item_count"]:
            return None
        if row["motion"] != "backtrack" and (row["visible_item_count"] or row["extraction"]["mounted_items"]):
            return None

    # The signed-off slice is the CLI's pre-merge inventory, not a second
    # independent API response. Verify its hash and compare exact placements.
    slices = (menu.get("daypart_coverage") or {}).get("slices", [])
    if len(slices) != 1 or slices[0]["kind"] != "full_catalog" or slices[0]["complete"] is not True:
        return None
    receipt = slices[0]["receipt"]
    source_path = raw / "daypart-slices" / Path(receipt["path"]).name
    dom_path = raw / "grubhub-discovery-progress.json"
    catalog_path = raw / "grubhub-full-catalog.json"
    if not all(p.is_file() for p in (source_path, dom_path, catalog_path)):
        return None
    source_bytes = source_path.read_bytes()
    if hashlib.sha256(source_bytes).hexdigest() != receipt["sha256"]:
        return None
    source = json.loads(source_bytes)
    dom = json.loads(dom_path.read_bytes())
    if (source["source"] != "grubhub" or source["restaurant"] != menu["restaurant"]
            or source["extraction_notes"] != notes or dom["source_url"] != url
            or dom["order_mode"] != "pickup" or dom["run_id"] != notes["run_id"]
            or dom["traversal"] != traversal):
        return None

    observed = {(_section(i["category_name"]), i["id"]) for i in dom["items"]}
    captured = {(_section(i["section"]), i["item_id"]) for i in items}
    original = {(_section(s["name"]), i["platform_item_id"]): i
                for s in source["menu"]["sections"] for i in s["items"]}
    if (len(observed) != traversal["observed_item_count"] or not observed <= captured
            or len(captured) != len(items) or captured != original.keys()):
        return None
    # A card missing from the DOM is acceptable only when the supplemental
    # catalog explicitly marked it unavailable, not simply because it was absent.
    for i in items:
        key = (_section(i["section"]), i["item_id"])
        if key not in observed and not all(
            row.get("daypart_unavailable_now") is True
            and (row.get("available") is False or row.get("category_available") is False)
            for row in (i, original[key])
        ):
            return None

    # API category IDs and DOM category IDs can differ. Compare the
    # independently saved category counts by name, including hidden items.
    content = catalog_path.read_bytes()
    catalog = json.loads(content)
    if (catalog["restaurant_id"] != store_id or catalog["source_url"] != url
            or catalog["order_mode"] != "pickup" or catalog["item_count"] != len(items)):
        return None
    counts = Counter(section for section, _ in captured)
    expected = {_section(c["name"]): c["item_count"] for c in catalog["categories"] if c["item_count"]}
    if not counts or "" in counts or counts != expected or sum(expected.values()) != len(items):
        return None
    return {"reason": "empty_footer_confirmed_by_catalog", "frame": frame,
            "original_gap": gap["reason"], "slice_sha256": receipt["sha256"],
            "observed_placements": len(observed), "unavailable_placements": len(captured - observed),
            "category_counts": expected, "catalog_sha256": hashlib.sha256(content).hexdigest()}


def _read_inventory(workdir: Path, url: str, store_id: str, run_id: str) -> dict:
    menus = workdir / "pickup/menus"
    path = menus / f"grubhub-menu-{store_id}.json"
    if not path.exists():
        # The CLI publishes incomplete traversals separately from accepted menus.
        path = menus / "raw" / f"grubhub-candidate-{run_id}-menu.json"
    menu = json.loads(path.read_text(encoding="utf-8"))
    notes = menu["extraction_notes"]
    context = notes["inventory_context"]
    restaurant = menu["restaurant"]
    if (notes.get("backend") != "official-camoufox" or context.get("proxy_egress_verified") is not True
            or notes.get("run_id") != run_id):
        raise ValueError("Missing matching Grubhub proxy verification")
    # The CLI's platform_restaurant_id comes from its input. Also require the
    # browser's actual restaurant ID at the beginning and end of traversal.
    if (menu.get("source") != "grubhub" or restaurant.get("url") != url
            or restaurant.get("platform_restaurant_id") != store_id
            or context.get("header_restaurant_id") != store_id or context.get("final_restaurant_id") != store_id):
        raise ValueError("Grubhub restaurant identity mismatch")
    if (notes.get("order_mode") != "pickup" or context.get("selected_mode") != "pickup"
            or context.get("ui_verified") is not True
            or any(str(context[k]).casefold() != "pickup"
                   for k in ("last_restaurant_request_mode", "final_selected_mode") if context.get(k))):
        raise ValueError("Grubhub pickup mode mismatch")
    items = [
        {**item, "item_id": item["platform_item_id"], "section": section["name"]}
        for section in menu["menu"]["sections"] for item in section["items"]
    ]
    footer = None
    if notes.get("overlap_review_required") is True and notes.get("stop_reason") == "bottom_stable":
        footer = _confirmed_footer(menu, items, menus / "raw", url, store_id)
    complete = (
        bool(items) and len(items) == notes.get("item_count")
        and notes.get("complete") is True and notes.get("menu_complete") is True
        and notes.get("stop_reason") in ("bottom_stable", "closed_store_full_catalog")
        and notes.get("missing_categories") == [] and (notes.get("overlap_review_required") is False or footer is not None)
        and notes.get("options_captured") is False and notes.get("option_items_attempted_this_run") == 0
    )
    return {
        "inventory_complete": complete, "items": items, "restaurant": restaurant,
        "hours": restaurant.get("listed_hours"), "daypart_coverage": menu.get("daypart_coverage"),
        "closed_store_preorder": notes.get("closed_store_preorder"), "stop_reason": notes["stop_reason"],
        "captured_at": menu["captured_at"], "source_url": url, "raw_path": str(path.relative_to(workdir)),
        "overlap_review_required": notes.get("overlap_review_required"), "overlap_resolution": footer,
    }


def capture(target: dict, workdir: Path, profile_id: str) -> dict:
    url = target["url"]
    parsed = urlsplit(url)
    store_id = restaurant_identity(url)
    if (target["provider"] != "grubhub" or not store_id or target.get("store_id") not in (None, store_id)
            or parsed.scheme != "https" or parsed.netloc not in ("grubhub.com", "www.grubhub.com")
            or not re.fullmatch(r"/restaurant/[^/]+/[0-9]+/?", parsed.path)):
        raise ValueError("Expected the registered Grubhub restaurant URL")
    env = os.environ.copy()
    require_resolved_route(env, "Grubhub shallow worker")
    run_id = uuid.uuid4().hex
    command = [
        sys.executable, str(SCRAPER), "--restaurant-slug", store_id, "--restaurant-name", target["name"],
        "--address", ", ".join(filter(None, (target.get("street"), target.get("city")))),
        "--url", url, "--output-dir", str(workdir), "--run-id", run_id,
        "--user", profile_id, "--order-mode", "pickup", "--no-options",
        *location_flags(env, "grubhub", SimpleNamespace(**target)),
    ]
    subprocess.run(command, env=env, check=True)
    return _read_inventory(workdir, url, store_id, run_id)
