#!/usr/bin/env python3
"""Parse and validate settled orchestrator checkpoints; maintain a progress report."""
import argparse
import datetime as dt
import json
from pathlib import Path
import subprocess
import sys
import time

from orchestrate_doordash_harvests import batch_path, parse_cohort


def save(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2))
    temporary.replace(path)


def inspect(path):
    raw = json.loads(path.read_text())
    h = raw["harvest"]
    records = [i for i in raw["items"] if i.get("item_page")]
    ids = {str(i["item_id"]) for i in records}
    history_path = path.with_name(path.stem + ".discovery-history.json")
    from spike_doordash_network_capture import read_discovery_history
    from menu_observation_history import inventory_for
    history = read_discovery_history(history_path)
    current = set(inventory_for(history, history["snapshots"][-1])["items"])
    checks = {
        "pickup_url": "pickup=true" in raw["source_url"],
        "pickup_selection": h["selection"].get("fulfillment_type") == "Pickup",
        "every_record_is_pickup": all(i.get("item_page_capture", {}).get("fulfillment_type") == "Pickup" for i in records),
        "every_id_matches": all(str(i["item_page"]["itemHeader"]["id"]) == str(i["item_id"]) for i in records),
        "unique_raw_ids": len(ids) == len(records),
        "all_current_ids_captured": current <= ids,
        "no_failures_or_pending": h["counts"]["failed_item_pages"] == 0 and h["counts"]["pending_item_pages"] == 0,
        "complete_harvest": h["state"] == "complete" and raw.get("complete") is True,
    }
    parsed_path = path.with_name(path.stem + ".parsed.json")
    if h["state"] != "in_progress":
        with path.with_name(path.stem + ".parse.log").open("w") as log:
            p = subprocess.run([sys.executable, str(Path(__file__).with_name("parse_doordash_itempage.py")),
                                str(path), str(parsed_path)], stdout=log, stderr=log, timeout=120)
        checks["parser_succeeded"] = p.returncode == 0
        if p.returncode == 0:
            parsed = json.loads(parsed_path.read_text())
            parsed_ids = {str(i["source_item_id"]) for s in parsed["menu_sections"] for i in s["items"]}
            checks["parsed_ids_match_raw"] = ids == parsed_ids
            checks["pickup_parser"] = parsed["source"].get("fulfillment_type") == "Pickup"
    else:
        checks["parser_succeeded"] = False
    result = dict(checked_at=dt.datetime.now(dt.timezone.utc).isoformat(), artifact=str(path),
                  state=h["state"], current_menu_items=len(current), current_items_captured=len(current & ids),
                  stored_successful_items=len(ids), retained_ids_not_on_latest_menu=sorted(ids - current),
                  counts=h["counts"], checks=checks, verified_complete=all(checks.values()))
    save(path.with_name(path.stem + ".validation.json"), result)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("--once", action="store_true")
    args = p.parse_args()
    targets = parse_cohort(args.root / "replacement-cohort.md")
    seen, validations = {}, {}
    while True:
        rows = []
        for target in targets:
            path = batch_path(args.root / "orchestrated", target, "pickup")
            if path.exists():
                try:
                    stamp = path.stat().st_mtime_ns
                    if seen.get(str(path)) != stamp:
                        validations[str(path)] = inspect(path)
                        seen[str(path)] = stamp
                    result = validations[str(path)]
                    rows.append({"restaurant": target.name, "city": target.city, **result})
                except (ValueError, KeyError, OSError):
                    rows.append({"restaurant": target.name, "state": "checkpoint_being_written", "verified_complete": False})
            else:
                rows.append({"restaurant": target.name, "state": "pending", "verified_complete": False})
        complete = sum(r["verified_complete"] for r in rows)
        report = {"updated_at": dt.datetime.now(dt.timezone.utc).isoformat(), "verified_complete_restaurants": complete,
                  "total_restaurants": len(rows), "restaurants": rows}
        save(args.root / "progress.json", report)
        text = ["# Replacement DoorDash pickup captures", "", f"Verified complete: **{complete}/{len(rows)} restaurants**.", "",
                "Collected through the official Camoufox REST service in headed mode. Incremental batches use distinct configured proxy routes; the 24-hour restaurant cooldown is overridden to zero for this run. One browser runs at a time.", "",
                "| Restaurant | Status | Current menu items captured |", "| --- | --- | ---: |"]
        for row in rows:
            text.append(f"| {row['restaurant']} | {'verified complete' if row['verified_complete'] else row['state']} | {row.get('current_items_captured', 0)}/{row.get('current_menu_items', '?')} |")
        text += ["", "Full capture status refers to the latest observed menu, not all dayparts. Historical captures are preserved. Parser outputs and mode/ID/completeness checks are beside each raw harvest in `orchestrated/`. The initial 23 verified Pickup responses from Pita To Go were carried into the incremental checkpoint.",
                 "", "`orchestrator.log`, `orchestrator-state.json`, `orchestrator-logs/`, and `run-command.json` record scheduling, configured proxy routes, and individual batches. `proxy-echo-preflight.json` records route checks; per-job browser egress is additionally verified before DoorDash navigation."]
        (args.root / "README.md").write_text("\n".join(text) + "\n")
        if complete == len(rows) or args.once:
            print(f"Verified complete: {complete}/{len(rows)}", flush=True)
            return 0
        time.sleep(15)


if __name__ == "__main__":
    raise SystemExit(main())
