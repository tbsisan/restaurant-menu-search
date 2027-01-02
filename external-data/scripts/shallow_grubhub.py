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
from grubhub_control_evidence import TRANSIENT_CONTROLS, delivery_only, read_failure
from grubhub_inventory import price_disputes, retail_counts
from grubhub_observation_history import missing_category_tabs
from harvest_location import location_flags
from orchestrate_grubhub_harvests import SCRAPER
from scrape_network_policy import require_resolved_route


def _section(text: str) -> str:
    return " ".join(text.casefold().split())


def _empty_footer(gap, traversal, items, dom_ids=()):
    """Only the final stretch is empty. Older captures lack catalog item IDs."""
    trace = traversal["scroll_trace"]
    frame = gap["frame"]
    if ((gap["reason"] == "frontier_not_restored" and gap["resume_y"] < gap["forward_y"])
            or gap["forward_keys"] or gap["resume_keys"]):
        return False
    anchors = set(gap["previous_keys"])
    backtracks = gap["backtracks"]
    if not anchors or not anchors.issubset(i["item_id"] for i in items) or not backtracks:
        return False
    # Large blank footers can keep every backtrack below the last item.
    # In that case require a completely empty tail, even off screen.
    rejoined = any(b["anchor_overlap_count"] for b in backtracks)
    for step in backtracks:
        visible = set(step["visible_keys"])
        if not rejoined and visible:
            return False
        if visible - anchors:
            # A native wheel can overshoot *upwards* past the last shelf.
            # Extra cards must be the immediately preceding, already recorded
            # cards. Only a uniquely identified, fully visible suffix counts.
            if (not dom_ids or len(dom_ids) != len(set(dom_ids))
                    or step["y"] >= gap["previous_y"] or not anchors < visible
                    or set(dom_ids[-len(anchors):]) != anchors
                    or set(dom_ids[-len(visible):]) != visible
                    or trace[step["frame"] - 1]["extraction"]["mounted_items"] != len(visible)):
                return False
    for row in trace[frame - 1:]:
        if row["new_items"] or row["updated_items"] or row["observed_item_count"] != traversal["observed_item_count"]:
            return False
        if (not rejoined or row["motion"] != "backtrack") and (
                row["visible_item_count"] or row["extraction"]["mounted_items"]):
            return False
    return True


def _covered_overshoot(gap, trace, dom_ids):
    """Replay a wheel overshoot using the actual cards shared between windows."""
    # Old captures stored visible IDs in each gap but only counts in the
    # independent catalog. Require unambiguous IDs across the rendered menu.
    if (gap["reason"] != "frontier_not_restored" or len(gap["backtracks"]) != 1
            or len(dom_ids) != len(set(dom_ids))):
        return False
    frame = gap["frame"]
    if frame + 2 >= len(trace):
        return False
    prev, forward, back, resume = trace[frame - 2:frame + 2]
    step = gap["backtracks"][0]
    windows = [gap["previous_keys"], gap["forward_keys"], step["visible_keys"], gap["resume_keys"]]
    before, ahead, bridge, after = map(set, windows)
    if (step.get("frame") != frame + 1 or forward["motion"] != "forward"
            or back["motion"] != "backtrack" or resume["motion"] != "resume"
            or any(len(set(ids)) != row["visible_item_count"]
                   or not set(ids) <= set(dom_ids[:row["observed_item_count"]])
                   for ids, row in zip(windows, (prev, forward, back, resume)))
            or not before & bridge or len(before & bridge) != step["anchor_overlap_count"]
            or before & ahead or not (before | ahead | bridge | after) <= set(dom_ids)
            or resume["new_items"] or resume["updated_items"] or back["updated_items"]):
        return False
    # The backtrack must land between the original positions, and resuming
    # must still overlap the area already examined. Reject jumps and reversals.
    if (not prev["scroll_y"] < back["scroll_y"] < forward["scroll_y"] < resume["scroll_y"]
            or prev["scroll_y"] != gap["previous_y"] or back["scroll_y"] != step["y"]
            or forward["scroll_y"] != gap["forward_y"] or resume["scroll_y"] != gap["resume_y"]
            or resume["scroll_y"] >= forward["scroll_y"] + forward["viewport_height"]):
        return False
    if ahead:
        # A mid-menu jump needs a direct bridge in both directions. A later
        # window can only be a subset of the known forward cards.
        return (bool(bridge & ahead) and bool(after & bridge) and after <= ahead
                and bridge <= before | ahead and not back["new_items"])

    # A backtrack can discover the last few cards before the blank footer.
    # Match the complete suffix of first-seen IDs, then require an empty tail.
    start = forward["observed_item_count"]
    return (not after and not forward["extraction"]["mounted_items"]
            and not forward["new_items"] and not forward["updated_items"]
            and 0 < back["new_items"] == len(dom_ids) - start
            and bridge - before == set(dom_ids[start:])
            and back["observed_item_count"] == len(dom_ids)
            and all(not row["extraction"]["mounted_items"] and not row["visible_item_count"]
                    and not row["new_items"] and not row["updated_items"]
                    and row["observed_item_count"] == len(dom_ids) for row in trace[frame + 1:]))


def _footer_only(gaps, traversal, items, dom_ids=()):
    """Require continuous viewport coverage from the last cards to the bottom."""
    if len(gaps) != 1 or not _empty_footer(gaps[0], traversal, items, dom_ids):
        return False
    gap = gaps[0]
    tail = traversal["scroll_trace"][gap["frame"] - 2:]
    previous, forward = tail[:2]
    backtracks = gap["backtracks"]
    resume = len(backtracks) + 2
    if (len(tail) <= resume or tail[resume]["motion"] != "resume"
            or previous["scroll_y"] != gap["previous_y"] or forward["scroll_y"] != gap["forward_y"]
            or tail[resume]["scroll_y"] != gap["resume_y"] or forward["motion"] != "forward"
            or len(set(gap["previous_keys"])) != previous["visible_item_count"]
            or previous["observed_item_count"] != traversal["observed_item_count"]):
        return False
    for step, row in zip(backtracks, tail[2:resume]):
        visible = set(step["visible_keys"])
        if (row["motion"] != "backtrack" or row["frame"] != step["frame"]
                or row["scroll_y"] != step["y"] or len(visible) != row["visible_item_count"]
                or len(visible.intersection(gap["previous_keys"])) != step["anchor_overlap_count"]):
            return False
    return all(abs(a["scroll_y"] - b["scroll_y"]) < min(a["viewport_height"], b["viewport_height"])
               for a, b in zip(tail, tail[1:]))


def _rendered_prices(rows):
    return Counter((_section(i["category_name"]), i["id"], i.get("price")) for i in rows)


def _price_conflicts(items):
    return len(price_disputes(items))


def _confirmed_overlap(menu: dict, items: list[dict], raw: Path, url: str, store_id: str) -> dict | None:
    """Cross-check a scroll warning against evidence from this pickup visit only."""
    notes = menu["extraction_notes"]
    traversal = notes["traversal"]
    trace = traversal["scroll_trace"]
    gaps = [g for g in traversal["overlap_gaps"] if g["status"] != "resolved"]
    capped = notes["stop_reason"] == "max_scrolls" and traversal["stop_reason"] == "scroll_limit_reached"
    if ((not capped and traversal["stop_reason"] != "bottom_stable") or not gaps
            or len(trace) != traversal["frames"] or not trace or not trace[-1]["at_bottom"]
            or any(g["status"] != "unresolved" or not 1 < g["frame"] <= len(trace)
                   or g["reason"] not in ("no_overlap_bridge", "frontier_not_restored") for g in gaps)):
        return None

    dom_path = raw / "grubhub-discovery-progress.json"
    catalog_path = raw / "grubhub-full-catalog.json"
    if not dom_path.is_file():
        return None
    dom = json.loads(dom_path.read_bytes())
    if (dom["source_url"] != url or dom["order_mode"] != "pickup"
            or dom["run_id"] != notes["run_id"] or dom["traversal"] != traversal):
        return None

    observed = {(_section(i["category_name"]), i["id"]) for i in dom["items"]}
    captured = {(_section(i["section"]), i["item_id"]) for i in items}
    if (len(observed) != traversal["observed_item_count"] or len(observed) != len(dom["items"])
            or not observed <= captured or len(captured) != len(items)):
        return None

    # Capped runs have a raw candidate instead of a published daypart slice.
    # A cap only qualifies at an empty footer, with an exact pickup catalog below.
    slices = (menu.get("daypart_coverage") or {}).get("slices", [])
    prices = Counter((_section(i["section"]), i["item_id"], i.get("price_text")) for i in items)
    if capped:
        candidate = raw / f"grubhub-candidate-{notes['run_id']}-raw.json"
        if (slices or not candidate.is_file() or not catalog_path.is_file()
                or not trace[-1].get("stable_bottom_frames")
                or notes["inventory_context"].get("final_selected_mode") != "PICKUP"
                or not _footer_only(gaps, traversal, items)):
            return None
        source_bytes = candidate.read_bytes()
        source = json.loads(source_bytes)
        if (any(notes.get(k) != value for k, value in source["capture"].items())
                or source["capture"].get("run_id") != notes["run_id"]
                or source["capture"].get("traversal") != traversal
                or _rendered_prices(source["items"]) != prices
                or _rendered_prices(dom["items"]) != Counter(
                    (_section(i["section"]), i["item_id"], i.get("price_text"))
                    for i in items if not i.get("daypart_unavailable_now"))):
            return None
        original = {(_section(i["category_name"]), i["id"]): i for i in source["items"]}
        proof = {"candidate_sha256": hashlib.sha256(source_bytes).hexdigest()}
    else:
        if len(slices) != 1 or slices[0]["kind"] not in ("live", "full_catalog") or slices[0]["complete"] is not True:
            return None
        receipt = slices[0]["receipt"]
        source_path = raw / "daypart-slices" / Path(receipt["path"]).name
        if not source_path.is_file():
            return None
        source_bytes = source_path.read_bytes()
        if hashlib.sha256(source_bytes).hexdigest() != receipt["sha256"]:
            return None
        source = json.loads(source_bytes)
        if (source["source"] != "grubhub" or source["restaurant"] != menu["restaurant"]
                or source["extraction_notes"] != notes):
            return None
        original = {(_section(s["name"]), i["platform_item_id"]): i
                    for s in source["menu"]["sections"] for i in s["items"]}
        if captured != original.keys():
            return None
        proof = {"slice_sha256": receipt["sha256"]}
        if slices[0]["kind"] == "live":
            # When no independent catalog was available, accept only the
            # rendered menu. Never use this to override a conflicting catalog.
            if (catalog_path.exists() or notes.get("catalog_reads") != [
                    {"phase": phase, "result": "no_restaurant_api_template"}
                    for phase in ("initial", "after_scroll")]
                    or notes["inventory_context"].get("final_selected_mode") != "PICKUP"
                    or not dom.get("category_tabs") or missing_category_tabs(dom["category_tabs"], dom["items"])
                    or not trace[-1].get("stable_bottom_frames") or _rendered_prices(dom["items"]) != prices
                    or any(original[section, item_id].get("price_text") != price
                           for section, item_id, price in prices)
                    or not _footer_only(gaps, traversal, items, [i["id"] for i in dom["items"]])):
                return None
            revisited = any(set(b["visible_keys"]) - set(gaps[0]["previous_keys"]) for b in gaps[0]["backtracks"])
            return {**proof, "reason": "known_footer_cards" if revisited else "empty_footer_live_menu",
                    "frame": gaps[0]["frame"],
                    "observed_placements": len(observed)}
    if not catalog_path.is_file():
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
    # A merchant can have distinct categories with the same display name.
    expected = Counter()
    for category in catalog["categories"]:
        if category["item_count"]:
            expected[_section(category["name"])] += category["item_count"]
    if not counts or "" in counts or counts != expected:
        return None
    if catalog.get("schema_version") == 2:
        placements = catalog.get("placements")
        if (catalog.get("run_id") != notes["run_id"] or not isinstance(placements, list)
                or len(placements) != len(items)
                or any(not isinstance(pair, list) or len(pair) != 2
                       or not all(isinstance(v, str) and v.strip() for v in pair) for pair in placements)
                or {(_section(section), item) for section, item in placements} != captured):
            return None
        resolution = {"reason": "catalog_at_scroll_limit" if capped else "exact_catalog_placements",
                      "gap_frames": [g["frame"] for g in gaps]}
    elif capped:
        return None
    elif (catalog.get("schema_version") == 1 and "placements" not in catalog
          and len(gaps) == 1 and _empty_footer(gaps[0], traversal, items)):
        resolution = {"reason": "empty_footer_confirmed_by_catalog", "frame": gaps[0]["frame"],
                      "original_gap": gaps[0]["reason"]}
    elif catalog.get("schema_version") == 1 and "placements" not in catalog:
        dom_ids = [i["id"] for i in dom["items"]]
        frames = [g["frame"] for g in gaps]
        if (frames != sorted(set(frames)) or not all(
                _covered_overshoot(gap, trace, dom_ids)
                or (gap is gaps[-1] and _empty_footer(gap, traversal, items)) for gap in gaps)):
            return None
        resolution = {"reason": "connected_cards_confirmed_by_catalog", "gap_frames": frames}
    else:
        return None
    return {**resolution, **proof,
            "observed_placements": len(observed), "unavailable_placements": len(captured - observed),
            "category_counts": expected, "catalog_sha256": hashlib.sha256(content).hexdigest()}


def _read_inventory(workdir: Path, url: str, store_id: str, run_id: str) -> dict:
    menus = workdir / "pickup/menus"
    delivery = workdir / "pickup/delivery-catalog/menus"
    catalog = delivery.is_dir()
    if catalog:
        if (menus / f"grubhub-menu-{store_id}.json").exists():
            raise ValueError("Conflicting Grubhub pickup and delivery inventories")
        menus = delivery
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
    mode = "delivery" if catalog else "pickup"
    if (notes.get("order_mode") != mode or context.get("selected_mode") != mode
            or context.get("ui_verified") is not True
            or any(str(context[k]).casefold() != mode
                   for k in ("last_restaurant_request_mode", "final_selected_mode") if context.get(k))):
        raise ValueError(f"Grubhub {mode} mode mismatch")
    if catalog:
        proof = notes.get("delivery_only_evidence") or {}
        if (proof.get("restaurant_id") != store_id or not delivery_only(proof)
                or (proof.get("delivery_only") and not proof.get("delivery_prompt_dismissed"))
                or context.get("delivery_request_matches_branch") is not True
                or context.get("last_restaurant_request_mode") != "DELIVERY" or notes.get("pickup_observation")):
            raise ValueError("Missing Grubhub delivery-only evidence")
    items = [
        {**item, "item_id": item["platform_item_id"], "section": section["name"]}
        for section in menu["menu"]["sections"] for item in section["items"]
    ]
    if catalog:
        for item in items:
            item.update(order_mode="delivery", order_mode_verified=False)
    resolution = None
    disputes = price_disputes(items)
    conflicts = len(disputes)
    retail = retail_counts(items)
    if (not catalog and not conflicts and notes.get("overlap_review_required") is True
            and notes.get("stop_reason") in ("bottom_stable", "max_scrolls")):
        resolution = _confirmed_overlap(menu, items, menus / "raw", url, store_id)
    capped_catalog = (resolution or {}).get("reason") == "catalog_at_scroll_limit"
    unverified = 0 if notes.get("full_catalog_closed_fallback") else sum(
        1 for i in items if i.get("daypart_unavailable_now") and i.get("available") is True
        and i.get("category_available") is True)
    issue = None
    if not items:
        issue = "empty_inventory"
    elif conflicts:
        issue = "conflicting_delivery_prices" if catalog else "conflicting_pickup_prices"
    elif retail and (unverified or notes.get("missing_categories") or notes.get("stop_reason") == "max_scrolls"
                     or (notes.get("overlap_review_required") and not resolution)):
        issue = "oversized_retail_inventory"
    elif unverified:
        issue = "unverified_catalog_items"
    elif notes.get("missing_categories") != []:
        issue = "missing_menu_sections"
    elif notes.get("stop_reason") == "max_scrolls" and not capped_catalog:
        issue = "menu_scroll_limit"
    elif notes.get("overlap_review_required") is not False and not resolution:
        issue = "unresolved_scroll_gap"
    elif (len(items) != notes.get("item_count") or notes.get("options_captured") is not False
          or notes.get("option_items_attempted_this_run") != 0
          or (not capped_catalog and (notes.get("complete") is not True
              or notes.get("menu_complete") is not True
              or notes.get("stop_reason") not in ("bottom_stable", "closed_store_full_catalog")))):
        issue = "incomplete_inventory"
    return {
        "inventory_complete": issue is None, "inventory_issue": issue,
        **(dict(scope="catalog_only", ordering_status="delivery_catalog", ordering_notice="Delivery only",
                fulfillment={"mode": "delivery", "verified": False}) if catalog else {}),
        **({"control_reload": context["control_reload"]} if context.get("control_reload") in TRANSIENT_CONTROLS else {}),
        **({"pickup_reset": context["pickup_reset"]}
           if context.get("pickup_reset") in ("pickup_mode_mismatch", "grubhub_branch_mismatch") else {}),
        **({"public_pin_applied": True} if context.get("public_pin_applied") is True else {}),
        **({"branch_recovery": context["branch_recovery"], "redirected_from": context["redirected_from"]}
           if context.get("branch_recovery") in ("switch_location", "public_address", "fresh_session")
           and re.fullmatch(r"[0-9]{1,24}", str(context.get("redirected_from"))) else {}),
        **({"pickup_closed_at_observation": True} if context.get("pickup_closed_at_observation") is True else {}),
        "conflicting_prices": conflicts, "unverified_catalog_items": unverified,
        **({"price_disputes": disputes, "price_observations": notes.get("price_observations", [])} if disputes else {}),
        **({"retail_inventory": retail, "review_flags": ["retail_inventory_review"]} if retail else {}),
        **({"scroll_budget": notes["scroll_budget"]} if "scroll_budget" in notes else {}),
        "items": items, "restaurant": restaurant,
        "hours": restaurant.get("listed_hours"), "daypart_coverage": menu.get("daypart_coverage"),
        "closed_store_preorder": notes.get("closed_store_preorder"), "stop_reason": notes["stop_reason"],
        "captured_at": menu["captured_at"], "source_url": url, "raw_path": str(path.relative_to(workdir)),
        "overlap_review_required": notes.get("overlap_review_required"), "overlap_resolution": resolution,
        "category_recovery": notes.get("traversal", {}).get("category_recovery", []),
    }


def rendered_subset(target, attempt, saved, raw):
    """Verify each placement against the cards mounted during this pickup visit."""
    from shallow_harvest import evidence, prepare_publication
    from shallow_partial import select_rows

    notes = json.loads(raw.read_bytes())["extraction_notes"]
    url = target["url"]
    store_id = restaurant_identity(url)
    run = notes["run_id"]
    if (not store_id or target.get("store_id") not in (None, store_id)
            or not re.fullmatch("[0-9a-f]{32}", run)
            or notes.get("options_captured") is not False or notes.get("option_items_attempted_this_run") != 0
            or notes.get("stop_reason") not in ("bottom_stable", "max_scrolls", "scroll_stalled")):
        return None
    doc = _read_inventory(attempt, url, store_id, run)
    # A changed completeness decision does not rewrite an archived partial
    # receipt on import. Keep its original status and verify the cards below.
    if (doc.get("overlap_resolution") or {}).get("reason") == "known_footer_cards" and doc["inventory_complete"]:
        doc.update(inventory_complete=False, inventory_issue="unresolved_scroll_gap", overlap_resolution=None)
    if (doc["inventory_issue"] not in {"unresolved_scroll_gap", "unverified_catalog_items",
            "conflicting_pickup_prices", "oversized_retail_inventory", "missing_menu_sections",
            "menu_scroll_limit", "incomplete_inventory"}
            or attempt / doc["raw_path"] != raw or doc["items"] != saved["items"]
            or len(doc["items"]) != notes["item_count"]):
        return None
    path = Path("pickup/menus/raw/grubhub-discovery-progress.json")
    digest = evidence(attempt, path)
    dom = json.loads((attempt / path).read_bytes())
    if (dom["run_id"] != run or dom["traversal"] != notes["traversal"]
            or dom["order_mode"] != "pickup" or dom["source_url"] != url
            or len(dom["items"]) != notes["traversal"]["observed_item_count"]):
        return None
    cards = {(c["category_id"], _section(c["category_name"]), c["id"], c["name"], c.get("price"))
             for c in dom["items"]}

    def rendered(item):
        return (not item.get("daypart_unavailable_now") and bool(item.get("source_category_id"))
                and (item["source_category_id"], _section(item["section"]), item["item_id"],
                     item["name"], item["price_text"]) in cards)

    if prepare_publication(attempt, target, doc, saved["duration_seconds"], saved["finished_at"]):
        return None
    doc["observed_cards_sha256"] = digest
    doc.setdefault("review_flags", []).extend(["partial_inventory", doc["inventory_issue"]])
    subset = select_rows(doc, rendered)
    if subset and any(_section(i["section"]) in ("grocery", "groceries") for i in subset["items"]):
        subset["review_flags"].append("grocery_section_review")
    return subset


def capture(target: dict, workdir: Path, profile_id: str, *, lookahead=False) -> dict:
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
        "--user", profile_id, "--order-mode", "pickup", "--no-options", "--revisit-categories", "--adaptive-inventory",
        "--allow-delivery-catalog",
        *(["--lookahead"] if lookahead else []),
        *location_flags(env, "grubhub", SimpleNamespace(**target)),
    ]
    try:
        subprocess.run(command, env=env, check=True)
    except subprocess.CalledProcessError as error:
        failure = read_failure(workdir, run_id, store_id)
        if failure and error.returncode in (1, 2):
            raise failure from error
        raise
    return _read_inventory(workdir, url, store_id, run_id)
