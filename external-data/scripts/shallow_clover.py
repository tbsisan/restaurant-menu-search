"""Read a verified Clover pickup inventory without requesting item details."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import uuid

from clover_capture_storage import read_clover_capture, read_json_artifact
from clover_fulfillment import CATALOG_ONLY_MODE, listed_service_hours, source_merchant
from clover_observation_history import current_observation, source_identity
from shallow_clover_legacy import recover


def capture(target: dict, workdir: Path, profile_id: str) -> dict:
    url = target["url"]
    if target["provider"] != "clover":
        raise ValueError("Expected a Clover target")
    source_identity(url)  # Reject unrelated destinations before launching a browser.
    output = workdir / "clover.json"
    run_id = uuid.uuid4().hex
    command = [
        sys.executable, str(Path(__file__).with_name("scrape_clover_menu.py")), url, str(output),
        "--user", profile_id, "--run-id", run_id, "--order-mode", "pickup", "--no-options", "--keep-unavailable-menu",
        "--latitude", str(target["latitude"]), "--longitude", str(target["longitude"]),
        "--timezone", target["timezone"],
    ]
    mode = "pickup"
    try:
        subprocess.run(command, check=True)
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 2:
            raise
        unavailable = output.with_suffix(".unavailable.json")
        if not unavailable.is_file():
            legacy = recover(target, output, run_id, profile_id)
            if legacy:
                return legacy
            raise
        output = unavailable
        mode = CATALOG_ONLY_MODE

    # This reconstructs the requested merchant, rendered card coverage, stable
    # observations, and pickup evidence from the original hashed Flight files.
    doc = read_clover_capture(output, source_url=url)
    if not doc or (doc.get("capture_run") or {}).get("run_id") != run_id:
        raise ValueError("Missing or stale Clover capture")
    fulfillment = doc["fulfillment"]
    if mode == CATALOG_ONLY_MODE:
        availability = doc.get("ordering_availability") or {}
        if (doc["capture_run"].get("order_mode") != mode or fulfillment.get("verified") is not False
                or availability.get("status") != "not_accepting_orders" or not availability.get("banner")):
            raise ValueError("Clover unavailable catalog lacks an ordering notice")
    elif fulfillment.get("verified") is not True or fulfillment.get("mode") != "pickup":
        raise ValueError("Clover pickup not verified")
    if (doc.get("inventory_complete") is not True or not doc.get("items")
            or doc.get("options_captured") is not False or not doc.get("completion")
            or not current_observation(doc, output=output, mode=mode)):
        raise ValueError("Clover inventory proof is incomplete or superseded")

    merchant = doc["merchant"]
    if target.get("store_id") and target["store_id"] != merchant["id"]:
        raise ValueError("Clover merchant ID differs from requested branch")
    snapshot = read_json_artifact(doc["raw_artifact"])
    source = source_merchant(snapshot, merchant["id"])
    restaurant = {**merchant, "store_id": merchant["id"]}
    restaurant.update({k: source[k] for k in ("address", "timezone", "rating", "ratingCount") if k in source})
    # Preserve every placement. Clover can list a single native item in multiple
    # sections. The embedded catalog in clover.json retains modifier choices.
    badges = {row["id"]: row["markerIds"] for row in doc["catalog"]["items"] if row.get("markerIds")}
    items = [{**item, "price_text": item["price"], "marker_ids": badges.get(item["item_id"], [])}
             for item in doc["items"]]
    return {
        "inventory_complete": True,
        "items": items,
        "markers": doc["catalog"].get("markers", {}),
        "restaurant": restaurant,
        "hours": listed_service_hours(snapshot, "pickup") or None,
        **({"scope": CATALOG_ONLY_MODE, "ordering_notice": availability["banner"]}
           if mode == CATALOG_ONLY_MODE else {"pickup_status": (source.get("serviceHoursInformation") or {}).get("PICKUP")}),
        "fulfillment": fulfillment,
        "captured_at": doc["capture_run"]["captured_at"],
        "source_url": url,
        "final_url": doc["final_url"],
        "raw_path": output.name,
    }
