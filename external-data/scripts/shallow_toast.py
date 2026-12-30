"""Capture the current Toast takeout menu and its embedded schedule in one visit."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit

import toast_app
from menu_capture_storage import read_artifact
from toast_capture_storage import read_toast_checkpoint
from toast_harvest_state import FEATURED_ITEMS, checkpoint_progress
from toast_options_api import menu_page_identity


def _takeout_slug(url: str) -> str:
    if parse_qs(urlsplit(url).query, keep_blank_values=True).get("diningOption") != ["takeout"]:
        raise ValueError("Toast shallow capture requires takeout")
    return menu_page_identity(url)[1]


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
    subprocess.run([
        sys.executable, str(Path(__file__).with_name("scrape_toast_menu.py")), url, str(output),
        "--user", profile_id, "--no-options", "--latitude", str(target["latitude"]),
        "--longitude", str(target["longitude"]), "--timezone", target["timezone"],
    ], check=True)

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
    if app_slug:
        evidence = json.loads(read_artifact(discovery["artifact"]))["snapshot"]
        catalog = toast_app.structure(evidence)
        if catalog["restaurant_guid"] != guid or catalog["issues"]:
            raise ValueError("Unverified Toast app menu")
        details = catalog["details"]
    def shelf(card):
        return toast_app.is_shelf(card) if app_slug else card.get("section") == FEATURED_ITEMS

    featured = {card["item_id"] for card in doc["result"] if shelf(card)}
    # Retain all regular placements, including different prices in different sections.
    items = [
        {**card, **details.get((card.get("section_id"), card["item_id"]), {}),
         "price_text": card.get("price"), "is_featured": card["item_id"] in featured}
        for card in doc["result"] if not shelf(card)
    ]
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
