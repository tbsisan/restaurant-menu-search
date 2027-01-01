"""Reviewed branch exclusions and retired storefronts. Never match by address alone."""
from datetime import date
from functools import lru_cache
import json
from pathlib import Path
import re

from restaurant_address_matching import parse_street

REVIEWS = Path(__file__).resolve().parents[1] / "derived/restaurant-status-reviews.json"
CLOSED_STATUSES = frozenset({"permanently_closed", "temporarily_closed"})
BRANCH_EXCLUSIONS = CLOSED_STATUSES | {"non_restaurant"}
RETIRED_STATUSES = BRANCH_EXCLUSIONS | {"inactive_on_platform"}


def _name(value):
    return re.sub(r"[^a-z0-9]", "", value.casefold())


@lru_cache(maxsize=1)
def reviews():
    index = {}
    for row in json.loads(REVIEWS.read_text(encoding="utf-8")):
        date.fromisoformat(row["reviewed"])
        if (row["status"] not in RETIRED_STATUSES
                or not row["source_keys"] or not row["evidence"]):
            raise ValueError("Invalid restaurant status review")
        if row.get("reason") == "redundant_listing":
            live = row["duplicate_of"]
            if (row["status"] != "inactive_on_platform" or not live["name"]
                    or live["canonical_id"] == row["canonical_id"]
                    or live["source_key"] in row["source_keys"]):
                raise ValueError("A redundant listing must point to a separate active listing")
        keys = [row["canonical_id"], *row["source_keys"]]
        if row["status"] == "non_restaurant":
            # A new provider can rediscover the same shop under a different ID.
            street = parse_street(row["street"], row["city"])
            if not street.number or not street.name or not _name(row["city"]):
                raise ValueError("Non-restaurant review requires a complete street and city")
            keys.append((_name(row["name"]), street, _name(row["city"])))
        for key in keys:
            if not key or key in index:
                raise ValueError(f"Invalid or duplicate restaurant review identity {key}")
            index[key] = row
    return index


def review_for(canonical_id, name, source_keys, *, street=None, city=None):
    """Require both a known identity and a reviewed name, protecting replacement tenants."""
    index = reviews()
    for key in (canonical_id, *source_keys):
        review = index.get(key)
        if review and _name(name) in {_name(n) for n in [review["name"], *review.get("aliases", [])]}:
            return review
    if street and city:
        return index.get((_name(name), parse_street(street, city), _name(city)))


def retired_target(target):
    """Branch exclusions apply across providers. Retired storefronts have narrower scope."""
    key = f'{target["provider"]}:{target.get("store_id")}'
    review = review_for(target.get("canonical_id"), target["name"], [key],
                        street=target.get("street"), city=target.get("city"))
    if review and (review["status"] in BRANCH_EXCLUSIONS or key in review["source_keys"]):
        return review
