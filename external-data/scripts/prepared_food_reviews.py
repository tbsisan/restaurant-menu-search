"""Operator decisions about online prepared menus, independent of business closure."""
from __future__ import annotations

import argparse
import csv
from datetime import date
from functools import lru_cache
import io
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

from menu_capture_storage import atomic_write
from plan_downriver_harvest_queue import DEFAULT_REGISTRY, _store_id_from_link
from restaurant_address_matching import parse_street

DATA = Path(__file__).resolve().parents[1]
REVIEWS = DATA / "derived/prepared-food-reviews.json"
LOCAL = DATA / "derived-untracked"
REPORT = LOCAL / "prepared-food-reviews.csv"
REASON = "no_online_prepared_menu"


def _address(row):
    city = (row.get("city") or "").strip().casefold()
    name = re.sub("[^a-z0-9]", "", (row.get("canonical_name") or row.get("name") or "").casefold())
    street = parse_street(row.get("street_address") or row.get("street") or "", city)
    if name and city and street.number and street.name:
        return name, street, city


def _listing(provider, url):
    if not url:
        return None
    parts = urlsplit(url)
    if provider == "doordash" and parts.hostname not in ("doordash.com", "www.doordash.com"):
        return None
    sid = _store_id_from_link(provider, url)
    return (provider, sid) if sid else None


@lru_cache(maxsize=1)
def reviews():
    rows = json.loads(REVIEWS.read_text(encoding="utf-8"))
    by_id, by_address, by_listing = {}, {}, {}
    for r in rows:
        if r["decision"] not in {"hold", "listed", "layout_note"} or not r["evidence"] or not r["listings"]:
            raise ValueError("Invalid prepared-food review")
        reviewed = date.fromisoformat(r["reviewed"])
        if r["decision"] == "hold" and date.fromisoformat(r["next_review"]) <= reviewed:
            raise ValueError("Next prepared-food review must follow the last check")
        scope = r.get("scope", "branch")
        if scope not in ("branch", "listing") or not _address(r):
            raise ValueError("Invalid prepared-food scope or address")
        # Different storefronts at a single address can sell different inventories.
        keys = [(by_address, _address(r))] if scope == "branch" else []
        if scope == "branch" and r.get("canonical_id"):
            keys.append((by_id, r["canonical_id"]))
        for provider, url in r["listings"].items():
            keys.append((by_listing, _listing(provider, url)))
        for index, key in keys:
            if not key or key in index:
                raise ValueError(f"Invalid or duplicated prepared-food identity for {r['name']}")
            index[key] = r
    return rows, by_id, by_address, by_listing


def review_for(row):
    """Match branch, exact marketplace identity or full name and address, never a chain alone."""
    _, by_id, by_address, by_listing = reviews()
    found = by_id.get(row.get("canonical_id")) or by_address.get(_address(row))
    if found and found["decision"] == "hold":
        return found
    channels = row.get("ordering_channels") or {}
    sources = list(channels.items()) if isinstance(channels, dict) else []
    if row.get("provider"):
        sources.append((row["provider"], row))
    for provider, info in sources:
        if not isinstance(info, dict):
            continue
        key = provider, str(info.get("store_id") or "")
        link = _listing(provider, info.get("store_url") or info.get("url"))
        for match in (by_listing.get(key), by_listing.get(link)):
            if match and match.get("scope") == "listing" and provider != row.get("provider"):
                # A registry row can include multiple channels. Only a specific
                # target may match a listing-only decision.
                continue
            if match and match["decision"] == "hold":
                return match
            found = found or match
    return found


def hold_scope(row):
    review = review_for(row)
    if review and review["decision"] == "hold":
        return review.get("scope", "branch")


def on_hold(row):
    return hold_scope(row) is not None


def held_branches(targets):
    """Only branch-wide holds propagate to other providers."""
    return {t["canonical_id"] for t in targets if hold_scope(t) == "branch"}


def recheck_rows(today, registry=DEFAULT_REGISTRY, discovery=LOCAL / "marketplace-discovery"):
    """Compare the review list to local data without inferring a menu from a new URL."""
    rows, _, _, by_listing = reviews()
    holds = [r for r in rows if r["decision"] == "hold"]
    links = {}

    def add(r, provider, url, source, observation=None):
        if not url:
            return
        key = _address(r), _listing(provider, url) or (provider, url)
        entry = links.setdefault(key, dict(name=r["name"], street=r["street"], city=r["city"],
            reviewed=r["reviewed"], next_review=r["next_review"],
            due=today >= date.fromisoformat(r["next_review"]), provider=provider, url=url,
            source=source, last_seen="", featured_items="", evidence=r["evidence"]))
        if observation and (observation.get("last_seen_at") or "") > entry["last_seen"]:
            entry["last_seen"] = observation["last_seen_at"]
            items = observation.get("featured_items") or []
            entry["featured_items"] = " | ".join(i["name"] for i in items if isinstance(i, dict) and i.get("name"))

    for r in holds:
        for provider, url in r["listings"].items():
            add(r, provider, url, "reviewed")
    if registry.is_file():
        with registry.open(encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                r = review_for(row)
                if r and r["decision"] == "hold":
                    for provider, info in (row.get("ordering_channels") or {}).items():
                        add(r, provider, info.get("store_url"), "new registry listing")
    # A business outside the current registry boundary can still appear in discovery.
    for provider in sorted({p for r in holds for p in r["listings"]}):
        for path in sorted(discovery.glob(f"{provider}-*-all-stores.jsonl")):
            with path.open(encoding="utf-8") as f:
                for line in f:
                    row = json.loads(line)
                    key = provider, str(row.get("store_id"))
                    r = by_listing.get(key)
                    if r and r["decision"] == "hold":
                        add(r, provider, r["listings"][provider], "reviewed", row)
    return list(links.values())


def write_report(rows, path=REPORT, *, notify=False):
    buf = io.StringIO()
    out = csv.DictWriter(buf, fieldnames=["name", "street", "city", "reviewed", "next_review", "due",
                                         "provider", "url", "source", "last_seen", "featured_items", "evidence"])
    out.writeheader()
    for row in rows:
        out.writerow({k: "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                      else v for k, v in row.items()})
    atomic_write(path, buf.getvalue().encode("utf-8-sig"))
    due = sorted({row["name"] for row in rows if row["due"]})
    print(f"{len(rows)} listings, {len(due)} stores due for review. {path}")
    if notify and due:
        subprocess.run(["notify-send", "--app-name=Nommmm", "--", "Check online prepared menus",
                        f"{', '.join(due)}\n{path}"], timeout=5, check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Refresh the local prepared-menu recheck list.")
    parser.add_argument("--notify", action="store_true", help="Show a desktop reminder for due reviews")
    args = parser.parse_args()
    write_report(recheck_rows(date.today()), notify=args.notify)
