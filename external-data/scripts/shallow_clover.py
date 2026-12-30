"""Read Clover shallow inventories, distinguishing pickup from catalog evidence."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import uuid

from clover_capture_storage import (DISCOVERY_METHOD, read_clover_capture, read_json_artifact,
                                    rebuild, validate_stable_observations)
from clover_discovery import legacy_menu_url, verify_legacy_menu
from clover_fulfillment import CATALOG_ONLY_MODE, listed_service_hours, ordering_banner, source_merchant
from clover_observation_history import current_observation, history_path, project_inventory, scope, source_identity
from menu_capture_storage import load_checkpoint
from menu_observation_history import inventory_for, normalize_inventory, read_history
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
            catalog = bootstrap_catalog(target, output, run_id) or recover(target, output, run_id, profile_id)
            if catalog:
                return catalog
            raise
        output = unavailable
        mode = CATALOG_ONLY_MODE

    return read_inventory(target, output, run_id, mode=mode, require_notice=mode == CATALOG_ONLY_MODE)


def read_inventory(target, output, run_id, *, mode, require_notice=False):
    # This reconstructs the requested merchant, rendered card coverage, stable
    # observations, and pickup evidence from the original hashed Flight files.
    url = target["url"]
    doc = read_clover_capture(output, source_url=url)
    if not doc or (doc.get("capture_run") or {}).get("run_id") != run_id:
        raise ValueError("Missing or stale Clover capture")
    fulfillment = doc["fulfillment"]
    notice = None
    if mode == CATALOG_ONLY_MODE:
        availability = doc.get("ordering_availability") or {}
        notice = availability.get("banner")
        if (doc["capture_run"].get("order_mode") != mode or fulfillment.get("verified") is not False
                or (require_notice and not notice)
                or bool(notice) != (availability.get("status") == "not_accepting_orders")):
            raise ValueError("Clover unavailable catalog lacks an ordering notice")
    elif mode != "pickup" or fulfillment.get("verified") is not True or fulfillment.get("mode") != "pickup":
        raise ValueError("Clover pickup not verified")
    if (doc.get("inventory_complete") is not True or not doc.get("items")
            or doc.get("options_captured") is not False or not doc.get("completion")
            or not current_observation(doc, output=output, mode=mode)):
        raise ValueError("Clover inventory proof is incomplete or superseded")

    return project(target, doc, read_json_artifact(doc["raw_artifact"]), output.name,
                   doc["capture_run"]["captured_at"], notice=notice)


def bootstrap_catalog(target, output, run_id):
    """Keep a complete cart-free menu if a subsequent pickup UI step failed."""
    report = load_checkpoint(str(output) + ".attempts.json")
    url = target["url"]
    if (not report or report.get("run_id") != run_id or report.get("source_url") != url
            or report.get("order_mode") != "pickup" or not report.get("attempts")
            or report.get("status") not in ("attempt_limit", "not_retryable")):
        return None
    last = report["attempts"][-1]
    if last.get("attempt") != len(report["attempts"]) or not last.get("evidence"):
        return None
    if last.get("kind") != "fulfillment_unverified" and not (
            last.get("kind") == "browser_transport_error" and last.get("http_status") == 504):
        return None
    label = f"{run_id}-attempt-{last['attempt']}"
    evidence = last["evidence"]
    proof = read_json_artifact(evidence)
    if (proof.get("attempt_label") != label + "-bootstrap" or proof.get("source_url") != url
            or proof.get("method") != DISCOVERY_METHOD or proof.get("schema_version") != 1
            or proof.get("traversal", {}).get("stop_reason") != "inventory_stable"):
        return None

    # The before-cart discovery includes options for choosing a temporary
    # item. Replay that exact signature before projecting the shallow menu.
    raw = proof["observations"][-1]["artifact"]
    snapshot = read_json_artifact(raw)
    expected = rebuild(snapshot, url, True)
    validate_stable_observations(expected, proof, raw)
    for frame in proof["observations"]:
        if frame["status"] == "legacy_storefront":
            legacy = read_json_artifact(frame["artifact"])
            if not frame.get("alternate_url") or legacy_menu_url(legacy, url) != frame["alternate_url"]:
                raise ValueError("Clover storefront handoff mismatch")
            verify_legacy_menu(legacy, expected)

    directory = output.resolve().parent / (output.stem + "-raw") / "clover"
    cleanup = list(directory.glob(label + "-mode-cleanup-*.json"))
    if len(cleanup) != 1 or expected["fulfillment"]["verified"] or ordering_banner(snapshot):
        return None
    after = read_json_artifact({"path": str(cleanup[0]), "sha256": cleanup[0].stem.rsplit("-", 1)[1]})
    for state in (snapshot["fulfillment_state"], after):
        if state.get("cart_items") != [] or state.get("cart_open") is not False or state.get("ordering_banner"):
            return None

    history = read_history(history_path(output), scope=scope(url, "pickup"))
    row = history["snapshots"][-1]
    pointer = report.get("observation") or {}
    if (pointer.get("history_path") != str(history_path(output))
            or any(pointer.get(k) != row[k] for k in ("observation_id", "inventory_id"))
            or row["diagnostics"]["run_id"] != run_id or row["diagnostics"]["attempt_label"] != label + "-bootstrap"
            or row["diagnostics"]["source_artifact"] != raw or row["stop_reason"] != "inventory_stable"
            or row["complete"] or row["context"]["fulfillment_verified"]
            or normalize_inventory(*project_inventory(expected)) != inventory_for(history, row)):
        raise ValueError("Clover pre-cart observation mismatch")
    raw_path = Path(evidence["path"]).resolve().relative_to(output.resolve().parent)
    result = project(target, rebuild(snapshot, url, False), snapshot, str(raw_path), row["finished_at"])
    result["review_flags"].append(last["kind"])
    return result


def project(target, doc, snapshot, raw_path, captured_at, *, notice=None):
    merchant = doc["merchant"]
    if target.get("store_id") and target["store_id"] != merchant["id"]:
        raise ValueError("Clover merchant ID differs from requested branch")
    source = source_merchant(snapshot, merchant["id"])
    restaurant = {**merchant, "store_id": merchant["id"]}
    restaurant.update({k: source[k] for k in ("address", "timezone", "rating", "ratingCount") if k in source})
    # Preserve every placement. Clover can list a single native item in multiple
    # sections. The embedded catalog in clover.json retains modifier choices.
    badges = {row["id"]: row["markerIds"] for row in doc["catalog"]["items"] if row.get("markerIds")}
    items = [{**item, "price_text": item["price"], "marker_ids": badges.get(item["item_id"], [])}
             for item in doc["items"]]
    if doc["fulfillment"]["verified"]:
        service = {"pickup_status": (source.get("serviceHoursInformation") or {}).get("PICKUP")}
    elif notice:
        service = {"scope": CATALOG_ONLY_MODE, "ordering_notice": notice}
    else:
        service = {"scope": CATALOG_ONLY_MODE, "ordering_status": "pickup_unverified",
                   "review_flags": ["pickup_unverified"]}
    return {
        "inventory_complete": True,
        "items": items,
        "markers": doc["catalog"].get("markers", {}),
        "restaurant": restaurant,
        "hours": listed_service_hours(snapshot, "pickup") or None,
        **service,
        "fulfillment": doc["fulfillment"],
        "captured_at": captured_at,
        "source_url": doc["source_url"],
        "final_url": doc["final_url"],
        "raw_path": raw_path,
    }
