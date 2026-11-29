#!/usr/bin/env python3
"""Run fresh full pickup replacements through the official Camoufox REST service.

One headed browser at a time, with existing CLI discovery/harvesting/parsing.
Credentials are resolved privately; old captures are only read for comparison.
Rerunning this runner resumes only the new, mode-verified checkpoints.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import requests

from resolve_proxy_env import DEFAULT_POOL, DEFAULT_PROFILE_MAP, DEFAULT_SECRETS, load_export_file, resolve_profile
from spike_doordash_network_capture import CamoufoxRestClient, proxy_from_environment, canonical_store_url

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = Path(__file__).resolve().parent
TARGETS = [
    ("2473989", "Pita To Go", "Lincoln Park"),
    ("238132", "Lucky Dragon", "Wyandotte"),
    ("32278243", "Bangkok 96", "Dearborn"),
    ("24669724", "Benito's Pizza", "New Boston"),
    ("31290777", "Avenue American Bistro", "Wayne"),
    ("228677", "Ford's Garage", "Dearborn"),
    ("24687927", "La Pita", "Dearborn"),
]


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def write_json(path, document):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(document, indent=2, ensure_ascii=False))
    temp.replace(path)


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def evidence(client, directory, phase):
    tab = client.current_tab()
    if not tab:
        return {"error": "no_live_tab"}
    try:
        text = client.evaluate(tab, "document.body.innerText")
        (directory / f"{phase}-page.txt").write_text(text)
        url = client.evaluate(tab, "location.href")
        length = client.evaluate(tab, "document.documentElement.outerHTML.length")
        if isinstance(length, int) and length < 8_000_000:
            html = client.evaluate(tab, "document.documentElement.outerHTML")
            (directory / f"{phase}-page.html").write_text(html)
        shot = requests.get(f"{client.server}/tabs/{tab}/screenshot", params={"userId": client.user_id}, timeout=35)
        shot.raise_for_status()
        (directory / f"{phase}-page.png").write_bytes(shot.content)
        lower = text.lower()
        challenge = any(term in lower for term in ("verify you are human", "unusual traffic", "checking your browser", "just a moment", "captcha"))
        return {"url": url, "html_characters": length, "challenge_detected": challenge}
    except Exception as exc:
        return {"error": type(exc).__name__}


def validate(raw_path, parsed_path, old_path):
    raw, parsed, old = [json.loads(p.read_text()) for p in (raw_path, parsed_path, old_path)]
    harvest = raw["harvest"]
    records = [i for i in raw["items"] if i.get("item_page")]
    ids = {str(i["item_id"]) for i in records}
    parsed_ids = {str(i["source_item_id"]) for s in parsed["menu_sections"] for i in s["items"]}
    mode_errors = [str(i["item_id"]) for i in records if i.get("item_page_capture", {}).get("fulfillment_type") != "Pickup"]
    id_errors = [str(i["item_id"]) for i in records if str(i["item_page"]["itemHeader"]["id"]) != str(i["item_id"])]
    checks = {
        "complete_harvest": harvest["state"] == "complete" and raw.get("complete") is True,
        "pickup_url": "pickup=true" in raw["source_url"],
        "pickup_selection": harvest["selection"].get("fulfillment_type") == "Pickup",
        "pickup_parser": parsed["source"].get("fulfillment_type") == "Pickup",
        "every_success_record_is_pickup": not mode_errors,
        "every_response_id_matches": not id_errors,
        "unique_raw_records": len(ids) == len(records),
        "parsed_ids_match_raw": ids == parsed_ids,
        "all_discovered_items_captured": len(ids) == harvest["discovery"]["observed_item_count"],
        "no_failed_or_pending_items": harvest["counts"]["failed_item_pages"] == 0 and harvest["counts"]["pending_item_pages"] == 0,
    }
    before = {str(i["item_id"]): i for i in old["items"] if i.get("item_page")}
    changed = []
    for item in records:
        previous = before.get(str(item["item_id"]))
        if not previous:
            continue
        a = previous["item_page"]["itemHeader"].get("unitAmount")
        b = item["item_page"]["itemHeader"].get("unitAmount")
        if a != b:
            changed.append({"item_id": str(item["item_id"]), "name": item.get("name"),
                            "historical_detail_cents": a, "fresh_pickup_detail_cents": b})
    return dict(checked_at=now(), checks=checks, passed=all(checks.values()),
                successful_items=len(ids), parsed_unique_items=len(parsed_ids),
                parsed_sections=len(parsed["menu_sections"]), harvest_reasons=harvest.get("reasons", []),
                historical_capture=str(old_path), historical_matching_ids=len(ids & before.keys()),
                historical_ids_not_on_current_menu=sorted(before.keys() - ids),
                new_ids=sorted(ids - before.keys()), base_price_changes=changed,
                comparison_caveat="Historical detail versus fresh pickup prices; snapshot differences may also include ordinary menu/price changes. Not proof of fulfillment-caused differences.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "external-data/menu-scraping/pickup-recaptures-20261106")
    parser.add_argument("--route-profile", default="doordash-warmup-newjersey-20260911")
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = args.output_dir / "manifest.json"
    health = requests.get("http://localhost:9377/health", timeout=5).json()
    if health.get("backend") != "official-camoufox" or health.get("headless") is not False:
        raise RuntimeError("Expected official Camoufox REST in headed mode")
    audit = json.loads((ROOT / "external-data/menu-scraping/doordash-fulfillment-audit-20261029.json").read_text())
    source_by_id = {c["store_id"]: c for c in audit["captures"]
                    if c["status"].startswith("pickup_") and c["successful_records"] > 5}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
    else:
        targets = []
        for store_id, name, city in TARGETS:
            source = source_by_id[store_id]
            urls = source["discovery_urls"]
            url = next((u for u in urls if "pickup=true" in u), urls[-1].rstrip("/") + "/?pickup=true")
            targets.append(dict(store_id=store_id, restaurant=name, city=city, url=canonical_store_url(url),
                                source_capture=source["path"], status="pending"))
        manifest = dict(started_at=now(), service=health, route_profile=args.route_profile,
                        scraper_sha256=hashlib.sha256((SCRIPTS / "spike_doordash_network_capture.py").read_bytes()).hexdigest(),
                        scope="Fresh full live-menu pickup replacements; no historical checkpoints reused", targets=targets)
    write_json(manifest_path, manifest)
    env = os.environ.copy()
    env.update(resolve_profile(json.loads(DEFAULT_POOL.read_text()), json.loads(DEFAULT_PROFILE_MAP.read_text()),
                               args.route_profile, load_export_file(DEFAULT_SECRETS)))
    env["PYTHONUNBUFFERED"] = "1"
    os.environ.update({k: v for k, v in env.items() if k.startswith("CAMOFOX_PROXY_")})
    os.environ.update({k.replace("CAMOFOX_", "CAMOUFOX_", 1): v for k, v in env.items() if k.startswith("CAMOFOX_PROXY_")})
    for target in manifest["targets"]:
        if target["status"] == "complete":
            continue
        directory = args.output_dir / slug(target["restaurant"] + "-" + target["city"])
        directory.mkdir(exist_ok=True)
        raw_path, parsed_path = directory / "pickup-harvest.json", directory / "pickup-parsed.json"
        user = f"dd-pickup-{target['store_id']}-20261106"
        target.update(status="opening", started_at=now(), profile=user, output_directory=str(directory))
        write_json(manifest_path, manifest)
        print(f"{target['restaurant']}: opening headed Pickup menu", flush=True)
        client = CamoufoxRestClient("http://localhost:9377", user, proxy=proxy_from_environment())
        common = [sys.executable, str(SCRIPTS / "spike_doordash_network_capture.py"), "--user", user]
        with (directory / "capture.log").open("a") as log:
            opened = subprocess.run(common + ["open", target["url"]], env=env, stdout=log, stderr=log, timeout=180)
            target["open_exit_code"] = opened.returncode
            initial = evidence(client, directory, "initial")
            target["initial_evidence"] = initial
            if opened.returncode or initial.get("challenge_detected") or initial.get("error"):
                target["status"] = "needs_inspection"
                write_json(manifest_path, manifest)
                print(f"{target['restaurant']}: stopped for inspection; browser retained", flush=True)
                return 2
            target.update(status="harvesting", proxy_egress="Existing client verified browser egress before DoorDash navigation")
            write_json(manifest_path, manifest)
            harvested = subprocess.run(common + ["harvest", target["store_id"], str(raw_path),
                                      "--order-mode", "pickup", "--pacing", "human"],
                                      env=env, stdout=log, stderr=log, timeout=7200)
            target["harvest_exit_code"] = harvested.returncode
            target["final_evidence"] = evidence(client, directory, "final")
            if raw_path.exists():
                parsed = subprocess.run([sys.executable, str(SCRIPTS / "parse_doordash_itempage.py"), str(raw_path), str(parsed_path)],
                                        stdout=log, stderr=log, timeout=120)
                target["parse_exit_code"] = parsed.returncode
                if parsed.returncode == 0:
                    result = validate(raw_path, parsed_path, Path(target["source_capture"]))
                    write_json(directory / "validation.json", result)
                    target.update(successful_items=result["successful_items"], parsed_unique_items=result["parsed_unique_items"],
                                  validation_passed=result["passed"], historical_base_price_changes=len(result["base_price_changes"]))
            good = harvested.returncode == 0 and target.get("validation_passed") is True
            target.update(status="complete" if good else "needs_inspection", finished_at=now())
            write_json(manifest_path, manifest)
            if not good:
                print(f"{target['restaurant']}: incomplete; browser retained for inspection", flush=True)
                return 2
            tab = client.current_tab()
            if tab:
                client.close_tab(tab)
            print(f"{target['restaurant']}: complete, {target['successful_items']} items; all validation checks passed", flush=True)
        time.sleep(3)
    manifest["finished_at"] = now()
    write_json(manifest_path, manifest)
    print("All seven pickup replacements complete", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
