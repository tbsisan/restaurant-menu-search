"""Read verified pickup inventories and separately labeled delivery catalogs."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

from harvest_location import location_flags
from scrape_network_policy import require_resolved_route
from ubereats_capture import store_id_from_url
from ubereats_harvest_state import read_artifact


SCRAPER = Path(__file__).with_name("scrape_ubereats_menu.py")
INVENTORY = Path("pickup/menu-inventory.json")
DELIVERY_CATALOG = Path("evidence/pickup/delivery-catalog.json")


def _pickup_evidence(workdir, target, status):
    """Use only the matching store, mode and route from this attempt."""
    try:
        evidence = json.loads((workdir / "evidence/pickup/notes.json").read_text())
        store_id = store_id_from_url(target["url"])
        if (evidence["status"] == status and evidence["requested_url"] == target["url"]
                and evidence["proxy_egress_verified"] is True and evidence["route"] == "proxy"
                and evidence["backend"] == "official-camoufox" and evidence["order_mode"] == "pickup"
                and store_id_from_url(evidence["page"]["url"]) == store_id
                and target.get("store_id") in (None, store_id)):
            return evidence
    except (OSError, KeyError, AttributeError, TypeError, ValueError):
        pass
    return None


def menu_http_failure(workdir, target):
    """A failed menu read and a visible browser challenge are separate observations."""
    evidence = _pickup_evidence(workdir, target, "failed")
    if (evidence and evidence.get("error_type") == "CaptureReadError"
            and evidence.get("read_error_kind") == "http_error"):
        status = evidence.get("http_status")
        if type(status) is int and 400 <= status <= 599:
            return status
    return None


def scheduled_pickup_failure(workdir, target):
    """A failed scheduled fallback is more specific than the initial missing controls."""
    evidence = _pickup_evidence(workdir, target, "failed")
    if evidence and (evidence.get("error_type") == "ScheduledPickupTimeMismatch"
                     or evidence.get("closed_fallback_error") == "ModeSelectionFailed: Uber Eats pickup summary time mismatch"):
        return "scheduled_pickup_time_mismatch"
    return None


def failed_ordering_notice(workdir, target):
    """Recognize an explicit pickup refusal from the current worker's evidence."""
    evidence = _pickup_evidence(workdir, target, "ordering_unavailable")
    if not evidence:
        return None
    try:
        notice = evidence["ordering_availability"]
        if (notice["order_mode"] == "pickup" and notice["banner"].strip()
                and (notice["availability"] in ("not_accepting_orders", "pickup_unavailable")
                     or (notice["availability"] == "pickup_disabled"
                         and notice.get("evidence") in ("disabled_attribute", "not_allowed_cursor")))):
            return notice
    except (KeyError, AttributeError, TypeError):
        pass
    return None


def _read_inventory(workdir: Path, url: str, store_id: str) -> dict:
    menu = json.loads((workdir / INVENTORY).read_text(encoding="utf-8"))
    notes = menu["extraction_notes"]
    # Egress verification is recorded in the evidence file after publication.
    evidence = json.loads((workdir / "evidence/pickup/notes.json").read_text(encoding="utf-8"))
    if (evidence.get("proxy_egress_verified") is not True or evidence.get("route") != "proxy"
            or not menu.get("capture_id") or evidence.get("capture_id") != menu["capture_id"]):
        raise ValueError("Missing matching Uber Eats proxy verification")

    restaurant = menu["restaurant"]
    context = menu["request_context"]
    request = context["request_body"]
    if (menu.get("source") != "ubereats" or restaurant.get("url") != url
            or restaurant.get("platform_restaurant_id") != store_id
            or context.get("store_uuid") != store_id or request.get("storeUuid") != store_id):
        raise ValueError("Uber Eats store identity mismatch")
    if (menu.get("order_mode_verified") is not True or menu.get("order_mode") != "pickup"
            or context.get("order_mode") != "pickup" or request.get("diningMode") != "PICKUP"):
        raise ValueError("Uber Eats pickup mode mismatch")

    # Weekly hours live in the store response even for single-menu schedules.
    receipt = read_artifact(menu["raw_artifacts"][0])
    store = receipt["response"]["body"]["data"]
    if store.get("uuid") != store_id or receipt.get("request_body") != request:
        raise ValueError("Uber Eats store receipt mismatch")
    try:
        listed_hours = json.loads(store.get("metaJson") or "{}").get("openingHoursSpecification")
    except (ValueError, TypeError, AttributeError):
        listed_hours = None
    hours = store.get("hours") or listed_hours or store.get("workingHoursTagline") or None
    menu_names = {m["uuid"]: m.get("title") for m in store["sections"]}

    items = []
    for section in menu["menu"]["sections"]:
        for item in section["items"]:
            if item.get("order_mode") != "pickup" or item.get("order_mode_verified") is not True:
                raise ValueError("Uber Eats item pickup mode mismatch")
            items.append({**item, "item_id": item["platform_item_id"], "section": section["name"],
                          "menu_name": menu_names.get(section["menu_uuid"])})
    checks = notes["inventory_checks"]
    rows_verified = (
        bool(items) and notes.get("status") == "inventory_only"
        and notes.get("inventory_stable") is True
        and checks.get("complete") is True and checks.get("item_occurrences") == len(items)
        and notes.get("options_attempted") == 0
        and all(i.get("options_capture_status") == "not_requested" for i in items)
    )
    complete = (rows_verified and notes.get("inventory_complete") is True
                and notes["dom_coverage"].get("complete") is True
                and notes["traversal"]["progress"].get("stop_reason") == "bottom_stable")
    return {
        "inventory_complete": complete, "items": items, "restaurant": restaurant,
        **({"partial_items_verified": True} if rows_verified and not complete else {}),
        "hours": hours, "daypart_assessment": notes.get("daypart_assessment"),
        "ordering_availability": notes.get("ordering_availability"), "order_time": request["time"],
        "observed_at": menu["captured_at"], "source_url": url, "raw_path": str(INVENTORY),
    }


def _read_delivery_catalog(workdir, target):
    from ubereats_menu_navigation import menu_coverage

    note = _pickup_evidence(workdir, target, "catalog_only")
    data = json.loads((workdir / DELIVERY_CATALOG).read_text(encoding="utf-8"))
    store = data["restaurant"]
    if (not note or not note.get("capture_id") or note["capture_id"] != data["capture_id"]
            or note.get("delivery_catalog") is not True or note.get("order_mode_verified") is not False
            or store.get("platform_restaurant_id") != store_id_from_url(target["url"])
            or store.get("url") != target["url"] or data["dining_mode"] != "DELIVERY"
            or data["notice"] != "Too far to deliver" or (workdir / INVENTORY).exists()):
        raise ValueError("Missing matching Uber Eats delivery catalog evidence")
    items = [dict(i, item_id=i["platform_item_id"], section=s["name"], order_mode_verified=False,
                  options_capture_status="not_requested")
             for s in data["sections"] for i in s["items"]]
    checks = data["inventory_checks"]
    if (not items or checks.get("complete") is not True or checks["item_occurrences"] != len(items)
            or any(i["order_mode"] != "delivery" for i in items)
            or not menu_coverage(data["sections"], data["cards"])["complete"]):
        raise ValueError("Incomplete Uber Eats delivery catalog")
    return dict(scope="catalog_only", ordering_status="delivery_catalog", ordering_notice=data["notice"],
                fulfillment={"mode": "delivery", "verified": False}, inventory_complete=True,
                items=items, restaurant=store, source_url=target["url"], observed_at=note["captured_at"],
                raw_path=str(DELIVERY_CATALOG))


def capture(target: dict, workdir: Path, profile_id: str) -> dict:
    url = target["url"]
    store_id = store_id_from_url(url)
    if (target["provider"] != "ubereats" or urlsplit(url).scheme != "https"
            or target.get("store_id") not in (None, store_id)):
        raise ValueError("Expected the registered Uber Eats store URL")
    if (workdir / "pickup").exists() or (workdir / DELIVERY_CATALOG).exists():
        raise ValueError("Uber Eats shallow capture requires a fresh attempt directory")
    env = os.environ.copy()
    require_resolved_route(env, "Uber Eats shallow worker")
    command = [
        sys.executable, str(SCRAPER), url, str(workdir / "jsonld.json"), str(workdir / "ratings.json"),
        "--menu-output", str(workdir / "menu.json"), "--evidence-dir", str(workdir / "evidence"),
        "--user", profile_id, "--order-mode", "pickup", "--no-options", "--no-capture-scheduled-dayparts",
        "--allow-delivery-catalog",
        *location_flags(env, "ubereats", SimpleNamespace(**target)),
    ]
    subprocess.run(command, env=env, check=True)
    if (workdir / DELIVERY_CATALOG).is_file():
        return _read_delivery_catalog(workdir, target)
    return _read_inventory(workdir, url, store_id)
