#!/usr/bin/env python3
"""Compare ~10 historical prices per remaining cohort restaurant to live modes.

Preserves historical files, saves raw paired itemPage responses, and separates
mode discrimination from ordinary differences between capture dates.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
from decimal import Decimal, InvalidOperation
import html
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import time
import unicodedata

import requests

from orchestrate_doordash_harvests import parse_cohort, store_id_from_url, order_url
from resolve_proxy_env import DEFAULT_POOL, DEFAULT_SECRETS, load_export_file, resolve_route
from spike_doordash_network_capture import CamoufoxRestClient, proxy_from_environment, collect_items, fetch_item_page, QUERY_PATH, Pacer, dismiss_interstitials
from parse_doordash_itempage import parse_item

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "external-data/menu-scraping"
SCRAPER = Path(__file__).with_name("spike_doordash_network_capture.py")


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def save(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    temporary.replace(path)


def name_key(value):
    return " ".join(unicodedata.normalize("NFKC", html.unescape(value or "")).casefold().split())


def cents(value):
    if isinstance(value, int):
        return value
    try:
        return int(Decimal(str(value).strip().replace("$", "").replace(",", "").rstrip("+")) * 100)
    except (InvalidOperation, ValueError, TypeError):
        return None


def classify(stored, pickup, delivery):
    if stored is None or pickup is None or delivery is None:
        return "not_comparable"
    if pickup == delivery:
        return "matches_both_modes" if stored == pickup else "neither_mode_matches"
    if stored == pickup:
        return "pickup_only_match"
    if stored == delivery:
        return "delivery_only_match"
    return "neither_mode_matches"


def comparison_price(page, source_kind):
    header = page["itemHeader"].get("unitAmount")
    if source_kind == "page_prices" and header == 0:
        parsed = parse_item({"item_page": page})
        minimum = cents(str(parsed["price_min"])) if parsed else None
        if minimum is not None and minimum > 0:
            return minimum, "required_option_minimum_for_zero_header"
    return header, "item_header_unit_amount"


def stratified(items, seed):
    """Round-robin shuffled categories; recommendation rollups do not dominate."""
    rng = random.Random(seed)
    by_section = collections.defaultdict(list)
    for item in items:
        section = item.get("section") or "Uncategorized"
        by_section[section].append(item)
    for values in by_section.values():
        rng.shuffle(values)
    sections = list(by_section)
    rng.shuffle(sections)
    result = []
    while any(by_section.values()):
        for section in sections:
            if by_section[section]:
                result.append(by_section[section].pop())
    return result


def make_plan():
    done = json.loads((BASE / "pickup-recaptures-20261106/manifest.json").read_text())
    excluded = {str(t["store_id"]) for t in done["targets"] if t["status"] == "complete"}
    audit = json.loads((BASE / "doordash-fulfillment-audit-20261029.json").read_text())
    captures = collections.defaultdict(list)
    for source in audit["captures"]:
        captures[str(source["store_id"])].append(source)
    recent = parse_cohort(BASE / "recent-doordash-pos-comparison-cohort.md")
    targets = []
    for restaurant in recent:
        if restaurant.store_id in excluded:
            continue
        sources = captures[restaurant.store_id]
        primary = max(sources, key=lambda s: (s["status"] == "delivery_discovery_legacy_request_mode_unstamped", s["successful_records"]))
        targets.append(dict(restaurant=restaurant.name, city=restaurant.city, store_id=restaurant.store_id,
            batch="newer16", source_kind="item_detail", primary_source=primary["path"],
            historical_sources=sources, pickup_url=order_url(restaurant.doordash_url, "pickup"), status="pending"))
    original = []
    for path in (BASE / "doordash_spike").glob("*-doordash-prices.json"):
        source = json.loads(path.read_text())
        sid = store_id_from_url(source["source_url"])
        if sid in excluded:
            continue
        names = {"237919": ("New Hunan", "Southgate"), "228643": ("El Nacimiento", "Detroit"),
            "448767": ("Detroit Wing Company", "Taylor"), "32505299": ("Brome Modern Eatery", "Dearborn"),
            "31568315": ("China House", "Flat Rock"), "884582": ("Poke Poke", "Dearborn"),
            "28847189": ("Cheezy", "Dearborn")}
        if sid not in names:
            continue
        name, city = names[sid]
        original.append(dict(restaurant=name, city=city, store_id=sid, batch="original12",
            source_kind="page_prices", primary_source=str(path), historical_sources=[{"path": str(path)}],
            pickup_url=order_url(source["source_url"], "pickup"), status="pending"))
    targets += sorted(original, key=lambda t: (t["restaurant"] != "Poke Poke", t["restaurant"]))
    assert len(targets) == 21 and len({t["store_id"] for t in targets}) == 21
    return dict(created_at=now(), scope="Remaining 21 restaurants of the original 12/newer 16 cohorts; seven complete pickup recaptures excluded",
                sample_policy="About 10 unambiguous historical items per restaurant, stratified by category; paired Pickup/Delivery calls for identical IDs on a pickup page",
                caveat="A historical Delivery-only price match supports a wrong-mode hypothesis but snapshot updates can also change prices; equal live modes cannot establish the historic request mode. Base prices only, not modifier parity.", targets=targets)


def detail_candidates(target):
    source = json.loads(Path(target["primary_source"]).read_text())
    extras = collections.defaultdict(list)
    for capture in target["historical_sources"]:
        raw = json.loads(Path(capture["path"]).read_text())
        for item in raw.get("items", []):
            if item.get("item_page"):
                extras[str(item["item_id"])].append(dict(source=capture["path"], provenance=capture.get("status"),
                    price_cents=item["item_page"]["itemHeader"].get("unitAmount")))
    items = []
    for item in source["items"]:
        if not item.get("item_page"):
            continue
        header = item["item_page"]["itemHeader"]
        value = header.get("unitAmount")
        if not isinstance(value, int) or value <= 0:
            continue
        items.append(dict(item_id=str(item["item_id"]), name=header.get("name") or item.get("name"),
            section=item.get("section"), stored_cents=value, historical_observations=extras[str(item["item_id"])],
            link_method="exact_saved_item_id"))
    return stratified(items, int(target["store_id"]))


def page_candidates(target, current):
    saved = json.loads(Path(target["primary_source"]).read_text())
    old = collections.defaultdict(list)
    delivery = collections.defaultdict(set)
    for item in saved["modes"].get("delivery", {}).get("items", []):
        delivery[name_key(item["name"])].add(cents(item.get("price")))
    for item in saved["modes"].get("pickup", {}).get("items", []):
        if cents(item.get("price")) is not None:
            old[name_key(item["name"])].append(item)
    live = collections.defaultdict(dict)
    for item in current:
        live[name_key(item.get("name"))][str(item["item_id"])] = item
    items, unresolved = [], []
    for name, rows in old.items():
        prices = {cents(item.get("price")) for item in rows}
        ids = live.get(name, {})
        if len(prices) != 1 or len(ids) != 1:
            unresolved.append(dict(name=rows[0]["name"], historical_distinct_prices=len(prices), live_distinct_ids=len(ids)))
            continue
        record = next(iter(ids.values()))
        choices = [row for row in rows if row.get("section") != "Most Ordered"] or rows
        primary = choices[0]
        items.append(dict(item_id=str(record["item_id"]), name=primary["name"], section=primary.get("section"),
            stored_cents=next(iter(prices)), stored_pickup_row=primary,
            stored_delivery_cents=list(delivery.get(name, [])), link_method="unambiguous_exact_normalized_name_to_live_id",
            historical_observations=[dict(source=target["primary_source"], provenance="page_pickup_standing_price", price_cents=next(iter(prices)))],
            known_historical_mode_difference=bool(delivery.get(name) and delivery[name] != prices)))
    ordered = stratified(items, int(target["store_id"]))
    # Include informative known mode differences, while retaining category variety.
    informative = [i for i in ordered if i["known_historical_mode_difference"]][:5]
    informative_ids = {i["item_id"] for i in informative}
    return informative + [i for i in ordered if i["item_id"] not in informative_ids], unresolved


def remap_detail_candidates(candidates, current):
    """Renumbered menus: accept only one live ID and one saved price per exact name."""
    live, old = collections.defaultdict(dict), collections.defaultdict(list)
    for item in current:
        live[name_key(item.get("name"))][str(item["item_id"])] = item
    for item in candidates:
        old[name_key(item.get("name"))].append(item)
    remapped = []
    for name, rows in old.items():
        matches = live.get(name, {})
        if len(matches) != 1 or len({r["stored_cents"] for r in rows}) != 1:
            continue
        current_item = next(iter(matches.values()))
        historical = rows[0]
        remapped.append({**historical, "historical_item_id": historical["item_id"],
                         "item_id": str(current_item["item_id"]),
                         "link_method": "renumbered_id_unambiguous_exact_normalized_name"})
    return remapped


def record_page(client, directory, phase):
    tab = client.current_tab()
    if not tab:
        return {"error": "no_live_tab"}
    text = client.evaluate(tab, "document.body.innerText")
    url = client.evaluate(tab, "location.href")
    (directory / f"{phase}-page.txt").write_text(text)
    length = client.evaluate(tab, "document.documentElement.outerHTML.length")
    if isinstance(length, int) and length < 8_000_000:
        (directory / f"{phase}-page.html").write_text(client.evaluate(tab, "document.documentElement.outerHTML"))
    shot = requests.get(f"{client.server}/tabs/{tab}/screenshot", params={"userId": client.user_id}, timeout=35)
    shot.raise_for_status()
    (directory / f"{phase}-page.png").write_bytes(shot.content)
    return dict(url=url, html_characters=length, challenge=any(term in text.lower() for term in
        ("verify you are human", "unusual traffic", "checking your browser", "just a moment", "captcha")))


def summarize(directory, target):
    successful, failed = [], []
    for p in directory.glob("item-*.json"):
        record = json.loads(p.read_text())
        (successful if record.get("pair_succeeded") else failed).append(record)
    counts = collections.Counter(r["classification"] for r in successful)
    result = dict(restaurant=target["restaurant"], store_id=target["store_id"], source_kind=target["source_kind"],
        primary_source=target["primary_source"], sampled_successful_pairs=len(successful), failed_items=len(failed),
        classification_counts=dict(counts), live_mode_differences=sum(r["live_pickup_cents"] != r["live_delivery_cents"] for r in successful),
        item_ids=[r["item_id"] for r in successful], checked_at=now())
    save(directory / "summary.json", result)
    return result, successful


def update_report(root, manifest):
    lines = ["# Remaining DoorDash prices: fulfillment spot checks", "",
        "Ten paired item-detail checks per restaurant where available. Original files are preserved. Matching both live modes is inconclusive about the historical request mode. Differences between snapshot dates may also be ordinary price updates.", "",
        "| Restaurant | Source | Pairs checked | Pickup only | Delivery only | Both modes | Neither | Status |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |"]
    for t in manifest["targets"]:
        s = t.get("summary", {}); c = s.get("classification_counts", {})
        lines.append(f"| {t['restaurant']} | {t['source_kind']} | {s.get('sampled_successful_pairs',0)} | {c.get('pickup_only_match',0)} | {c.get('delivery_only_match',0)} | {c.get('matches_both_modes',0)} | {c.get('neither_mode_matches',0)} | {t['status']} |")
    (root / "README.md").write_text("\n".join(lines) + "\n")
    save(root / "manifest.json", manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=BASE / "pickup-mode-spotchecks-20261106")
    parser.add_argument("--count", type=int, default=10)
    args = parser.parse_args()
    root = args.output_dir; root.mkdir(parents=True, exist_ok=True)
    health = requests.get("http://localhost:9377/health", timeout=5).json()
    assert health["backend"] == "official-camoufox" and not health["headless"]
    path = root / "manifest.json"
    manifest = json.loads(path.read_text()) if path.exists() else make_plan()
    manifest["service"] = health
    update_report(root, manifest)
    pool = json.loads(DEFAULT_POOL.read_text()); secrets = load_export_file(DEFAULT_SECRETS)
    routes = ["webshare-static-" + str(i).zfill(2) for i in (6, 5, 4, 2, 7, 8)]
    query = QUERY_PATH.read_text()
    for index, target in enumerate(manifest["targets"]):
        if target["status"] in {"complete", "checked_fewer_available"}:
            continue
        directory = root / (target["store_id"] + "-" + re.sub(r"[^a-z0-9]+", "-", target["restaurant"].lower()).strip("-"))
        directory.mkdir(exist_ok=True)
        target.update(status="opening", started_at=now(), output_directory=str(directory))
        update_report(root, manifest)
        print(f"[{index+1}/21] {target['restaurant']}: opening pickup page", flush=True)
        route = routes[index % len(routes)]
        env = os.environ.copy(); env.update(resolve_route(pool, route, secrets, None)); env["PYTHONUNBUFFERED"] = "1"
        os.environ.update({k:v for k,v in env.items() if k.startswith("CAMOFOX_PROXY_")})
        os.environ.update({k.replace("CAMOFOX_", "CAMOUFOX_", 1):v for k,v in env.items() if k.startswith("CAMOFOX_PROXY_")})
        user = f"dd-modecheck-{target['store_id']}-{route}-20261106"
        target.update(profile=user, proxy_route=route)
        client = CamoufoxRestClient("http://localhost:9377", user, proxy=proxy_from_environment())
        with (directory / "capture.log").open("a") as log:
            opened = subprocess.run([sys.executable, str(SCRAPER), "--user", user, "open", target["pickup_url"]],
                env=env, stdout=log, stderr=log, timeout=180)
        target["open_exit_code"] = opened.returncode
        if opened.returncode:
            target["status"] = "open_failed_inspect"; update_report(root, manifest)
            print("Open failed; preserving browser state for inspection", flush=True); return 2
        initial = record_page(client, directory, "initial"); target["initial_page"] = initial
        if initial["challenge"]:
            target["status"] = "challenge_needs_manual_input"; update_report(root, manifest)
            print("Challenge: stopped with headed browser retained", flush=True); return 2
        if store_id_from_url(initial["url"]) != target["store_id"] or "pickup=true" not in initial["url"]:
            target["status"] = "store_or_page_mode_mismatch"; update_report(root, manifest)
            print("Unexpected store/page mode; browser retained for inspection", flush=True); return 2
        tab = client.current_tab()
        if target["source_kind"] == "item_detail":
            candidates = detail_candidates(target)
            investigation = directory / "current-id-investigation.json"
            if investigation.exists():
                candidates = remap_detail_candidates(candidates, json.loads(investigation.read_text())["items"])
                target["id_mapping"] = "Current IDs linked by unambiguous exact names; historical IDs preserved"
        else:
            print("  Linking historical page prices to current item IDs", flush=True)
            current, discovery = collect_items(client, tab)
            save(directory / "live-discovery.json", dict(items=current, discovery=discovery))
            candidates, unresolved = page_candidates(target, current)
            save(directory / "unresolved-name-links.json", unresolved)
        save(directory / "sample-candidates.json", candidates)
        target.update(status="checking", available_candidates=len(candidates)); update_report(root, manifest)
        pacer = Pacer("human")
        summary, checked = summarize(directory, target)
        successful_ids = {r["item_id"] for r in checked}
        attempted, failed_in_strategy, remapped = 0, 0, (directory / "current-id-investigation.json").exists()
        pending = list(candidates)
        while pending:
            candidate = pending.pop(0)
            if len(successful_ids) >= args.count:
                break
            if candidate["item_id"] in successful_ids:
                continue
            attempted += 1
            if attempted > args.count + 10:
                break
            record = dict(**candidate, checked_at=now(), store_id=target["store_id"], page_url=initial["url"])
            for mode in ("Pickup", "Delivery"):
                pacer.wait()
                record[mode.lower()] = fetch_item_page(client, tab, target["store_id"], candidate["item_id"], query, fulfillment_type=mode)
            record["pair_succeeded"] = record["pickup"]["ok"] and record["delivery"]["ok"]
            if record["pair_succeeded"]:
                pickup, pickup_basis = comparison_price(record["pickup"]["item_page"], target["source_kind"])
                delivery, delivery_basis = comparison_price(record["delivery"]["item_page"], target["source_kind"])
                record.update(live_pickup_cents=pickup, live_delivery_cents=delivery,
                              comparison_price_basis={"pickup": pickup_basis, "delivery": delivery_basis},
                              classification=classify(candidate["stored_cents"], pickup, delivery))
                for observation in record["historical_observations"]:
                    observation["classification"] = classify(observation["price_cents"], pickup, delivery)
                successful_ids.add(candidate["item_id"])
            else:
                failed_in_strategy += 1
                print("  Item unavailable/failed:", candidate["name"], flush=True)
                if record_page(client, directory, "failure").get("challenge"):
                    save(directory / f"item-{candidate['item_id']}.json", record)
                    target["status"] = "challenge_needs_manual_input";update_report(root, manifest)
                    return 2
            save(directory / f"item-{candidate['item_id']}.json", record)
            summary, checked = summarize(directory, target);target["summary"] = summary;update_report(root, manifest)
            print(f"  {len(successful_ids)}/{args.count} pairs: {candidate['name']} — {record.get('classification','failed')}", flush=True)
            if (target["source_kind"] == "item_detail" and not remapped and not successful_ids
                    and failed_in_strategy >= 3):
                print("  Saved IDs unavailable; checking current menu for exact-name links", flush=True)
                current, discovery = collect_items(client, tab)
                save(directory / "current-id-investigation.json", dict(items=current, discovery=discovery))
                candidates = remap_detail_candidates(detail_candidates(target), current)
                save(directory / "remapped-sample-candidates.json", candidates)
                pending = list(candidates)
                attempted, failed_in_strategy, remapped = 0, 0, True
                target["id_mapping"] = "Current IDs linked by unambiguous exact names; historical IDs preserved"
                update_report(root, manifest)
        target["final_page"] = record_page(client, directory, "final")
        target.update(status="complete" if len(successful_ids) >= args.count else "checked_fewer_available", finished_at=now())
        summary, checked = summarize(directory, target);target["summary"] = summary;update_report(root, manifest)
        client.close_tab(tab)
        print(f"{target['restaurant']}: {summary['sampled_successful_pairs']} pairs; {summary['classification_counts']}", flush=True)
        time.sleep(2)
    manifest["finished_at"] = now(); update_report(root, manifest)
    print("All remaining restaurant spot checks finished", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
