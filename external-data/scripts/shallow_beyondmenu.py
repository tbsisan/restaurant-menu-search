"""Run a pickup inventory capture and replay its BeyondMenu evidence locally."""
from pathlib import Path
import json
import subprocess
import sys
import uuid

from bs4 import BeautifulSoup

from beyondmenu_capture_storage import read_main, validate_capture, validate_unavailable_inventory
from beyondmenu_catalog import restaurant_id
from menu_capture_storage import read_artifact
from orchestrate_beyondmenu_harvests import SCRAPER, source_url


def _section_details(document):
    """Retain serving windows and popularity attached to groups in the served HTML."""
    soup = BeautifulSoup(read_artifact(document["raw_artifact"]).decode(), "html.parser")
    details = {}
    for group in soup.select(".menu-groupitem-wrapper[data-group-id]"):
        fields = {}
        note = group.select_one(".menu-groupheader-desc")
        if note:
            fields["description"] = " ".join(note.stripped_strings)
        if group.get("data-is-popular-group") == "true":
            fields["is_popular"] = True
        details[group["data-group-id"]] = fields
    return details


def capture(target: dict, workdir: Path, profile_id: str) -> dict:
    url = source_url(target["url"])
    expected = restaurant_id(url)
    if target.get("store_id") is not None and str(target["store_id"]) != expected:
        raise ValueError("BeyondMenu store ID differs from target URL")
    path = workdir / "pickup" / "menu.json"
    run_id = uuid.uuid4().hex
    command = [
        sys.executable, str(SCRAPER), url, str(path), "--user", profile_id,
        "--run-id", run_id, "--keep-unavailable-menu",
        "--order-mode", "pickup", "--no-options", "--latitude", str(target["latitude"]),
        "--longitude", str(target["longitude"]), "--timezone", target["timezone"],
    ]
    try:
        subprocess.run(command, check=True)
    except subprocess.CalledProcessError as exc:
        path = path.with_suffix(".unavailable.json")
        if exc.returncode != 2 or not path.is_file():
            raise
        document = json.loads(path.read_text())
        catalog = validate_unavailable_inventory(document, url, run_id)
        metadata = {"scope": "catalog_only", "ordering_notice": document["ordering_notice"],
                    "captured_at": document["capture_run"]["captured_at"]}
    else:
        document = read_main(path, url, "pickup")
        if not document or document.get("options_capture_status") != "not_requested":
            raise ValueError("Missing BeyondMenu inventory-only capture")
        proof = validate_capture(document, url, "pickup")
        if not proof["runtime_verified"] or proof["items"] or not document.get("catalog_complete"):
            raise ValueError("BeyondMenu pickup inventory did not validate")
        catalog = proof["inventory"]
        metadata = {"pickup_slots": proof["fulfillment"].get("pickup_slots"),
                    "pickup_schedule": proof["fulfillment"]["schedule"]}
    details = _section_details(document)
    return {
        "inventory_complete": catalog["inventory"]["inventory_complete"],
        "items": [{**item, "price_text": item["price"]} for item in catalog["result"]],
        "sections": [{**s, **details[s["section_id"]]} for s in catalog["sections"]],
        "restaurant": catalog["restaurant"],
        "hours": None,
        **metadata,
        "source_url": document["source_url"],
        "raw_path": str(path.relative_to(workdir)),
    }
