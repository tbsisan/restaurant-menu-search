"""Build a deliberately mixed, one-provider-per-branch pickup pilot from accepted registry links."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import random
import re
from urllib.parse import urlsplit

import toast_app
from harvest_location import valid_point
from menu_capture_storage import atomic_write
from plan_downriver_harvest_queue import (
    DEFAULT_REGISTRY, _review_flags, _review_key, _store_id_from_link, extract_toast_slug,
    normalize_provider_url, norm_text,
)
from prepared_food_reviews import on_hold
from restaurant_status_reviews import retired_target

# Allocate scarce providers first. This is a test sample, not a provider market-share estimate.
QUOTAS = {"beyondmenu": 5, "clover": 5, "toast": 7, "grubhub": 9, "ubereats": 10, "doordash": 14}
HOLDOUT = Path(__file__).resolve().parents[1] / "raw-untracked/holdout15-20261222/queue-manifest.jsonl"


def target_for(row, provider):
    """No legacy enrichment or fallback to guessed URLs from other branches."""
    info = row["ordering_channels"].get(provider)
    if not info or not info.get("store_url") or on_hold(row) or on_hold(dict(info, provider=provider)):
        return None
    if retired_target(dict(canonical_id=row["canonical_id"], name=row["canonical_name"],
                           street=row.get("street_address"), city=row.get("city"),
                           provider=provider, store_id=info.get("store_id"))):
        return None
    raw = info["store_url"]
    if provider == "toast" and urlsplit(raw).hostname == "toast.app":
        url = toast_app.order_url(raw)
        derived = "toast_app_order_link" if url != raw else None
    else:
        url, derived, _ = normalize_provider_url(
            provider, raw, venue_name=row["canonical_name"], venue_city=row["city"], store_id=info.get("store_id"))
    if not url:
        return None
    link_id = _store_id_from_link(provider, url)
    if link_id and info.get("store_id") and str(info["store_id"]) != link_id:
        return None
    flags = _review_flags(row, provider)
    if _review_key(provider, url) in flags or _review_key(provider, raw) in flags:
        return None
    if provider == "toast":
        numbers = re.findall(r"-(\d{3,6})-[a-z]", extract_toast_slug(url) or "")
        street = (row.get("street_address") or "").split()
        if numbers and (not street or street[0] not in numbers):
            return None
    return {
        "canonical_id": row["canonical_id"], "name": row["canonical_name"],
        "city": row["city"], "street": row["street_address"],
        "latitude": row["latitude"], "longitude": row["longitude"], "timezone": "America/Detroit",
        "provider": provider, "store_id": info.get("store_id"), "url": url,
        "registry_url": raw, "derivation": derived, "discovered_via": info["discovered_via"],
    }


def build(rows, *, excluded=(), quotas=QUOTAS, seed=20261229):
    rng = random.Random(seed)
    used = set(excluded)
    places, names, links = set(), set(), set()
    plan = []
    eligible = [r for r in rows if r["operating_status"] == "active"
                and "google" in r["sources_present"] and r["street_address"].strip()
                and r["city"] and valid_point(r["latitude"], r["longitude"])]
    rng.shuffle(eligible)
    for provider, count in quotas.items():
        # Prefer independent branches with first-party identifiers or direct links.
        choices = []
        for row in eligible:
            if row["canonical_id"] in used:
                continue
            target = target_for(row, provider)
            if target:
                priority = (urlsplit(target["url"]).hostname.endswith(".cloveronline.com"),
                            bool(row.get("is_chain")), bool(row.get("co_located_peer_count")),
                            not bool(target["store_id"]), bool(target["derivation"]))
                choices.append((priority, target))
        remaining = count
        for _, t in sorted(choices, key=lambda x: x[0]):
            place = (norm_text(t["street"]), norm_text(t["city"]))
            name = norm_text(t["name"])
            link = (provider, t["store_id"] or _review_key(provider, t["url"]))
            if place in places or name in names or link in links:
                continue
            plan.append(t)
            places.add(place)
            names.add(name)
            links.add(link)
            used.add(t["canonical_id"])
            remaining -= 1
            if not remaining:
                break
        if remaining:
            raise ValueError(f"Short by {remaining} eligible {provider} branches")
    rng.shuffle(plan)
    return plan


def read_rows(path):
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    p.add_argument("--seed", type=int, default=20261229)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if args.output.exists():
        p.error("Manifest already exists. Use a fresh path to avoid changing a running roster.")
    if not HOLDOUT.is_file():
        p.error("Missing blind-test roster. Restore its queue manifest before sampling.")
    excluded = {r["canonical_id"] for r in read_rows(HOLDOUT)}
    plan = build(read_rows(args.registry), excluded=excluded, seed=args.seed)
    atomic_write(args.output, "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in plan).encode())
    print(len(plan), "branches", dict(Counter(t["provider"] for t in plan)))


if __name__ == "__main__":
    main()
