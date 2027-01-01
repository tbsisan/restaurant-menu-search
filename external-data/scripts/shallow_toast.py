"""Capture the current Toast takeout menu and its embedded schedule in one visit."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit

import toast_app
import toast_discovery
from menu_ratings import toast_restaurant
from menu_capture_storage import read_artifact
from menu_browser_interactions import page_challenge_signal
from restaurant_address_matching import UNIT, compare_streets, parse_street
from toast_capture_storage import read_toast_checkpoint
from toast_harvest_state import FEATURED_ITEMS, checkpoint_progress
from toast_options_api import menu_page_identity


def _takeout_slug(url: str) -> str:
    if parse_qs(urlsplit(url).query, keep_blank_values=True).get("diningOption") != ["takeout"]:
        raise ValueError("Toast shallow capture requires takeout")
    return menu_page_identity(url)[1]


def _listed_fields(snapshot, guid, slug):
    """Duplicate Toast queries may contain partial data for the same branch."""
    if not guid or not slug:
        return {}
    result = {}
    for row in snapshot.get("restaurants", []):
        if row.get("guid") != guid or row.get("short_url") != slug:
            continue
        for key in ("name", "address"):
            if row.get(key):
                if key in result and result[key] != row[key]:
                    return {}  # Conflicting records are retained in the raw snapshot only.
                result[key] = row[key]
                result[key + "_source"] = "toast.restaurantV2"
    return result


def capture(target: dict, workdir: Path, profile_id: str) -> dict:
    url = target["url"]
    # Planner links are canonical. Toast may then redirect to a branded
    # domain, whose signature and category coverage are verified by the CLI.
    parts = urlsplit(url)
    app_slug = toast_app.order_slug(url)
    if app_slug:
        if toast_app.order_url(target.get("registry_url") or url) != url:
            raise ValueError("Toast app URL differs from the registered branch")
    elif (parts.netloc != "order.toasttab.com"
          or not re.fullmatch(r"/online/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*/?", parts.path)):
        raise ValueError("Expected a single-branch Toast order URL")
    slug = app_slug or _takeout_slug(url)
    output = workdir / "toast.json"
    if output.exists():
        raise ValueError("Toast shallow capture needs a fresh output path")
    progress = workdir / "toast.json.discovery.json"
    if progress.exists():
        raise ValueError("Toast shallow capture needs fresh discovery evidence")
    command = [
        sys.executable, str(Path(__file__).with_name("scrape_toast_menu.py")), url, str(output),
        "--user", profile_id, "--no-options", "--latitude", str(target["latitude"]),
        "--longitude", str(target["longitude"]), "--timezone", target["timezone"],
    ]
    try:
        subprocess.run(command, check=True)
    except subprocess.CalledProcessError as exc:
        if app_slug and exc.returncode == 1 and progress.exists() and not output.exists():
            catalog = _stable_listing(target, progress)
            if catalog:
                return catalog
        raise

    doc = read_toast_checkpoint(output, source_url=url)
    if not doc or doc.get("options_captured") is not False:
        raise ValueError("Expected a Toast inventory-only checkpoint")
    if (toast_app.order_slug(doc["final_url"]) if app_slug else _takeout_slug(doc["final_url"])) != slug:
        raise ValueError("Toast changed branches during capture")
    harvest = doc["harvest"]
    discovery = harvest["discovery"]
    guid = discovery.get("restaurant_guid")
    restaurant = doc.get("restaurant") or {}
    if (discovery.get("final_restaurant_guid") != guid
            or (target.get("store_id") and target["store_id"] != guid)
            or (restaurant and restaurant.get("restaurant_guid") != guid)):
        raise ValueError("Toast restaurant GUID mismatch")
    schedule = harvest.get("ordering_schedule")
    if schedule and (not guid or schedule["restaurant_guid"] != guid or schedule["behavior"] != "TAKE_OUT"):
        raise ValueError("Toast takeout schedule mismatch")

    # Reuse the full worker's receipt and observation checks. Modifier completion
    # is intentionally independent of whether the two inventories matched.
    progress = checkpoint_progress(doc, output=output)
    details = {}
    evidence = json.loads(read_artifact(discovery["artifact"]))["snapshot"]
    restaurant = {**restaurant, **_listed_fields(evidence, guid, slug)}
    if app_slug:
        catalog = toast_app.structure(evidence)
        if catalog["restaurant_guid"] != guid or catalog["issues"]:
            raise ValueError("Unverified Toast app menu")
        details = catalog["details"]
    items = _placements(doc["result"], details, app_slug)
    return {
        "inventory_complete": bool(items and doc["complete"] and progress["inventory_complete"]
                                   and progress["inventory_rechecked"]),
        "items": items,
        "restaurant": restaurant,
        "hours": schedule if schedule and (schedule["daily_schedules"] or schedule["future_schedule_dates"]) else None,
        "daypart_assessment": doc.get("daypart_assessment"),
        "source_url": url,
        "final_url": doc["final_url"],
        "raw_path": output.name,
    }


def _placements(cards, details, app_slug):
    def shelf(card):
        return toast_app.is_shelf(card) if app_slug else card.get("section") == FEATURED_ITEMS

    featured = {card["item_id"] for card in cards if shelf(card)}
    # Retain all regular placements, including different prices in different sections.
    return [
        {**card, **details.get((card.get("section_id"), card["item_id"]), {}),
         "price_text": card.get("price"), "is_featured": card["item_id"] in featured}
        for card in cards if not shelf(card)
    ]


def _listing_flags(target, restaurant):
    """Corroborate a new GUID with the queued restaurant and branch."""
    def words(value):
        return " ".join(re.findall(r"[^\W_]+", value.casefold())) if isinstance(value, str) else ""

    address = restaurant.get("address")
    name, city = words(target.get("name")), words(target.get("city"))
    if (not name or not city or words(restaurant.get("name")) not in (name, name + " " + city)
            or not isinstance(address, dict) or words(address.get("addressLocality")) != city
            or words(address.get("addressRegion")) not in ("mi", "michigan")
            or words(address.get("addressCountry", "US")) not in ("us", "usa", "united states")):
        return None
    expected, listed = target.get("street"), address.get("streetAddress")
    if not isinstance(expected, str) or not isinstance(listed, str):
        return None
    match = compare_streets(expected, listed, city=target["city"])
    if (not {"number", "name"}.issubset(match.agreed)
            or set(match.missing + match.conflicting) - {"unit"}):
        return None
    flags = ["toast_id_from_listing"]
    # Toast can include a suite both in the street and in a separate field.
    # Require the explicit second line to corroborate any conflicting suite.
    suite = parse_street(expected).unit
    line2 = address.get("address2")
    if line2 and (not isinstance(line2, str) or not UNIT.fullmatch(line2.strip())
                  or not suite or parse_street(line2).unit != suite):
        return None
    if (match.missing or match.conflicting) and not line2:
        return None
    if match.conflicting:
        flags.append("provider_unit_conflict")
    return flags


def catalog_branch_verified(doc, target):
    """Check the same branch binding on publication and subsequent reads."""
    restaurant = doc.get("restaurant") or {}
    guid = restaurant.get("restaurant_guid")
    if target.get("store_id"):
        return guid == target["store_id"]
    url = target.get("url")
    slug = toast_app.order_slug(url)
    flags = _listing_flags(target, restaurant)
    return bool(guid and slug and flags and set(flags).issubset(doc.get("review_flags", []))
                and toast_app.order_url(target.get("registry_url")) == url
                and doc.get("source_url") == doc.get("final_url") == url
                and doc.get("toast_branch") == {"slug": slug, "menu_guid": guid})


def unverified_pickup_catalog(target, path):
    """Only return complete catalogs for callers replaying older failed visits."""
    doc = _stable_listing(target, path)
    return doc if doc and doc.get("scope") == "catalog_only" and doc["inventory_complete"] else None


def _stable_snapshot(target, path):
    """Require a completed observation window on the requested Toast page."""
    data = json.loads(path.read_text())
    url = target["url"]
    snapshot = data["snapshot"]
    signature = snapshot.get("signature") or {}
    progress = data["traversal"]
    trace = progress["observation_trace"]
    minimum = toast_discovery.POLICY["stable_frames"]
    if (target["provider"] != "toast" or toast_app.order_url(target.get("registry_url") or url) != url
            or data["method"] != toast_discovery.METHOD or data["complete"] is not False
            or not url == data["requested_source_url"] == data["resolved_source_url"] == snapshot["source_url"]
            or page_challenge_signal(url, signature.get("title"))
            or not signature.get("hasToastAsset") or signature.get("readyState") != "complete"
            or progress["phase"] != "finished"
            or progress["stop_reason"] not in ("time_limit_reached", "observation_limit_reached")
            or progress["stable_frames"] < minimum or len(trace) != progress["frames"]
            or len(trace) < toast_discovery.POLICY["min_observations"]):
        return None
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, allow_nan=False).encode()).hexdigest()
    if any(row["extraction"].get("snapshot_sha256") != digest for row in trace[-(minimum + 1):]):
        return None
    return data


def empty_menu(target, data):
    """Distinguish a stable empty menu from a visible unavailability notice."""
    snapshot = data["snapshot"]
    app = snapshot.get("toast_app") or {}
    if (snapshot.get("cards") != [] or snapshot["signature"].get("hasItemCard") is not False
            or data.get("observed_items") or (app.get("delivery") and app.get("pickup"))):
        return None
    slug = toast_app.order_slug(target["url"])
    guids = {r.get("guid") for r in snapshot.get("restaurants", []) if r.get("short_url") == slug}
    if not slug or len(guids) != 1 or not all(guids) or (target.get("store_id") and target["store_id"] not in guids):
        return None
    notice = app.get("menu_notice")
    if not isinstance(notice, str) or not re.fullmatch(r"menu items unavailable[.!]?", notice, re.I):
        notice = None
    pages = app.get("pages")
    if pages:
        try:
            # Validates branch, offset, availability filters and duplicate queries.
            toast_app.catalog_structure(snapshot)
        except (KeyError, TypeError, AttributeError, ValueError):
            return None
        if any(p.get("count") != 0 or p.get("total") != 0 or p.get("menus") != [] for p in pages):
            return None
    elif not notice:
        return None
    mode = "delivery" if app.get("delivery") else "pickup" if app.get("pickup") else "unknown"
    return dict(mode=mode, notice=notice)


def saved_empty_menu(target, path):
    """Read older snapshots for display without changing their original worker receipts."""
    try:
        if path.resolve() == path and (data := _stable_snapshot(target, path)):
            return empty_menu(target, data)
    except (OSError, TypeError, ValueError, KeyError, AttributeError):
        return None


def _stable_listing(target, path):
    """Salvage a stable catalog or retain partial rows with their actual pickup evidence."""
    data = _stable_snapshot(target, path)
    if not data:
        return None
    url = target["url"]
    snapshot = data["snapshot"]
    signature = snapshot["signature"]
    app = snapshot.get("toast_app") or {}
    if (empty := empty_menu(target, data)) and empty["notice"]:
        return dict(items=[], inventory_complete=False, raw_path=path.name, ordering_status="menu_unavailable",
                    ordering_notice=empty["notice"], toast_menu_mode=empty["mode"])
    reasons = data["coverage"]["reasons"]
    partial = reasons == ["toast_app_partial_catalog"] and app.get("pickup") is True
    unverified = (reasons in (["structured_snapshot_invalid"], ["toast_app_pickup_unverified"])
                  and app.get("pickup") is False)
    if (not (partial or unverified) or app.get("delivery")
            or signature.get("hasFulfillmentPanel") is not False or not signature.get("hasItemCard")):
        return None
    try:
        checks = toast_discovery.coverage(snapshot, url, url, catalog_only=unverified)
    except ValueError:
        # A malformed or ambiguous restaurant/query cannot authorize fallback.
        return None
    if checks["reasons"] != ["toast_app_partial_catalog"] and not (unverified and checks["complete"]):
        return None
    catalog = toast_app.catalog_structure(snapshot)
    guid = catalog["restaurant_guid"]
    infer_guid = unverified and not target.get("store_id")
    if not guid or (not infer_guid and guid != target.get("store_id")):
        return None
    cards = toast_discovery.inventory_cards(snapshot, checks)
    result = {
        "items": _placements(cards, catalog["details"], True),
        "source_url": url, "final_url": url, "raw_path": path.name,
        "restaurant": {**toast_restaurant(guid), **_listed_fields(snapshot, guid, toast_app.order_slug(url))},
    }
    if unverified:
        result.update(scope="catalog_only", ordering_status="pickup_unverified", review_flags=["pickup_unverified"])
        if infer_guid:
            # catalog_structure already bound the one restaurant GUID for
            # this slug to every menu query. Retain that binding for replay.
            flags = _listing_flags(target, result["restaurant"])
            if not flags or not target.get("registry_url"):
                return None
            result["toast_branch"] = {"slug": toast_app.order_slug(url), "menu_guid": guid}
            result["review_flags"].extend(flags)
        if checks["complete"]:
            return dict(result, inventory_complete=True)

    # A featured repeat isn't evidence of a missing placement. Reconcile
    # Toast's independent per-section counts before exporting visible rows.
    page = app["pages"][0]
    rows = result["items"]
    if (not rows or type(page["count"]) is not int or type(page["total"]) is not int
            or page["count"] != len(rows) or page["total"] <= len(rows)):
        return None
    regular = {(c["item_id"], c["name"], c.get("price")) for c in rows}
    featured = [c for c in cards if toast_app.is_shelf(c)]
    repeats = sum((c["item_id"], c["name"], c.get("price")) in regular for c in featured)
    gap = page["total"] - len(rows)
    gaps = toast_app.section_shortfalls(page)
    if any(toast_app.section_shortfalls(other) != gaps for other in app["pages"][1:]):
        gaps = []
    if unverified and not gaps:
        return None
    result.setdefault("review_flags", []).append("toast_partial_catalog")
    return dict(result, inventory_complete=False,
                count_review={"reported_total": page["total"], "ordinary_rows": len(rows),
                              "section_gaps": gaps,
                              "distinct_item_ids": len({i["item_id"] for i in rows}),
                              "featured_repeats": repeats, "gap": gap,
                              "gap_matches_featured_repeats": gap == repeats == len(featured)})
