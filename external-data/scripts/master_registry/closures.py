"""Per-catalog closure and lifecycle status extraction across all spatial sources.

Each spatial catalog encodes closures differently (and often in multiple ways):
- OSM: lifecycle key prefixes (`disused:*`, `abandoned:*`, `was:*`, `closed:*`,
  `demolished:*`, `razed:*`, `removed:*`, `destroyed:*`), bare flags
  (`disused=yes`, `abandoned=yes`, `closed=yes`), `end_date`, and `opening_hours=off/closed`.
  Carefully distinguishes a *renamed* active restaurant (active `amenity=restaurant` +
  `was:name=Old Name`) from a genuinely disused/closed site.
- Overture: `properties.operating_status` (`open`, `permanently_closed`, `temporarily_closed`).
- Foursquare: explicit `date_closed` (plus `date_refreshed` freshness).
- Google Maps + provider-discovery fleet: `permanently_closed`, `temporarily_closed`,
  `resolution_failed`, or live outcomes (`pickup_chooser`, `order_online_chooser`,
  `no_chooser`, `organic_links_only`).
"""
from __future__ import annotations

import re
from typing import Any


OSM_CLOSURE_PREFIXES: tuple[str, ...] = (
    "disused:",
    "abandoned:",
    "was:",
    "closed:",
    "demolished:",
    "razed:",
    "removed:",
    "destroyed:",
    "historic:",
    "old:",
    "former:",
)

OSM_ACTIVE_FOOD_AMENITIES: frozenset[str] = frozenset(
    {
        "restaurant",
        "fast_food",
        "cafe",
        "bar",
        "pub",
        "ice_cream",
        "food_court",
        "biergarten",
        "bakery",
        "juice_bar",
    }
)

OSM_ACTIVE_FOOD_SHOPS: frozenset[str] = frozenset(
    {
        "bakery",
        "pastry",
        "coffee",
        "tea",
        "ice_cream",
        "deli",
        "butcher",
        "seafood",
        "confectionery",
        "chocolate",
        "cheese",
        "bagel",
        "doughnut",
        "donut",
        "bubble_tea",
    }
)

# Lifecycle keys that record a historical name/brand/operator on an OTHERWISE OPEN venue.
OSM_RENAME_ONLY_SUFFIXES: frozenset[str] = frozenset({"name", "brand", "operator", "alt_name", "cuisine"})

_CLOSED_HOURS_RE = re.compile(r"^\s*(?:off|closed|permanently\s+closed)\s*$", re.I)


def classify_osm_closure(tags: dict[str, Any] | None) -> tuple[str, list[str]]:
    """Classify an OSM object's closure/lifecycle status from its raw tag dict.

    Returns ``(status, signals)`` where status is one of:
    ``"open"``, ``"permanently_closed"``, ``"temporarily_closed"``,
    ``"disused_or_historical"``, or ``"unknown"``.
    """
    if not isinstance(tags, dict) or not tags:
        return "unknown", []

    lower_tags = {str(k).strip().lower(): str(v).strip() for k, v in tags.items() if v is not None}

    has_active_food = (
        lower_tags.get("amenity", "").lower() in OSM_ACTIVE_FOOD_AMENITIES
        or lower_tags.get("shop", "").lower() in OSM_ACTIVE_FOOD_SHOPS
        or lower_tags.get("craft", "").lower() in {"bakery", "brewery", "winery", "distillery"}
    )

    hard_closed_signals: list[str] = []
    disused_signals: list[str] = []
    temp_closed_signals: list[str] = []
    historical_note_signals: list[str] = []

    for k, v in sorted(lower_tags.items()):
        vl = v.lower()
        # Bare boolean flags
        if k in ("disused", "abandoned", "demolished", "razed") and vl in ("yes", "true", "1"):
            disused_signals.append(f"osm:{k}={v}")
            continue
        if k == "closed" and vl in ("yes", "true", "1", "permanently"):
            hard_closed_signals.append(f"osm:{k}={v}")
            continue
        if k == "end_date" and v:
            hard_closed_signals.append(f"osm:end_date={v}")
            continue
        if k == "opening_hours" and _CLOSED_HOURS_RE.match(v):
            temp_closed_signals.append(f"osm:opening_hours={v}")
            continue
        if k == "temporary:closed" or (k == "closed" and "temp" in vl):
            temp_closed_signals.append(f"osm:{k}={v}")
            continue

        # Lifecycle prefixes (`disused:amenity=restaurant`, `was:shop=bakery`, etc.)
        for pref in OSM_CLOSURE_PREFIXES:
            if k.startswith(pref):
                suffix = k[len(pref) :]
                if suffix in OSM_RENAME_ONLY_SUFFIXES and has_active_food:
                    # e.g., active amenity=restaurant with was:name=Old Diner -> renamed, still open!
                    historical_note_signals.append(f"osm_rename_note:{k}={v}")
                elif pref in ("demolished:", "razed:", "removed:", "destroyed:", "closed:"):
                    hard_closed_signals.append(f"osm:{k}={v}")
                else:
                    disused_signals.append(f"osm:{k}={v}")
                break

    if hard_closed_signals:
        return "permanently_closed", hard_closed_signals + disused_signals
    if disused_signals:
        # If an OSM node has BOTH disused:amenity=... AND no active food tag, it's closed/disused.
        # Even if an active amenity tag wasn't removed yet, disused:amenity / abandoned:amenity is a strong closure flag.
        return "disused_or_historical", disused_signals
    if temp_closed_signals:
        return "temporarily_closed", temp_closed_signals
    if has_active_food:
        return "open", historical_note_signals
    return "unknown", historical_note_signals


def classify_overture_closure(props: dict[str, Any] | None) -> tuple[str, list[str]]:
    """Classify an Overture Places record from ``properties.operating_status``."""
    if not isinstance(props, dict):
        return "unknown", []
    raw = str(props.get("operating_status") or "").strip().lower()
    if not raw:
        return "unknown", []
    if raw in ("permanently_closed", "closed", "permanently closed"):
        return "permanently_closed", [f"overture:operating_status={raw}"]
    if raw in ("temporarily_closed", "temporarily closed"):
        return "temporarily_closed", [f"overture:operating_status={raw}"]
    if raw == "open":
        return "open", ["overture:operating_status=open"]
    return "unknown", [f"overture:operating_status={raw}"]


def classify_foursquare_closure(row: dict[str, Any] | None) -> tuple[str, list[str]]:
    """Classify a Foursquare OS Places row from ``date_closed`` and ``date_refreshed``."""
    if not isinstance(row, dict):
        return "unknown", []
    date_closed = str(row.get("date_closed") or "").strip()
    if date_closed:
        return "permanently_closed", [f"foursquare:date_closed={date_closed}"]
    unresolved = str(row.get("unresolved_flags") or "").strip()
    if unresolved and "closed" in unresolved.lower():
        return "disused_or_historical", [f"foursquare:unresolved_flags={unresolved}"]
    return "unknown", []


def classify_google_closure(
    *,
    fleet_result: str | None = None,
    historical_result: str | None = None,
) -> tuple[str, list[str]]:
    """Classify a Google Maps listing from provider-discovery fleet & historical outcomes."""
    signals: list[str] = []
    fr = str(fleet_result or "").strip().lower()
    hr = str(historical_result or "").strip().lower()

    if fr:
        signals.append(f"maps_fleet:{fr}")
    if hr and hr != fr:
        signals.append(f"historical_discovery:{hr}")

    # Latest Maps fleet result takes precedence when present.
    if fr == "permanently_closed":
        return "permanently_closed", signals
    if fr == "temporarily_closed":
        return "temporarily_closed", signals
    if fr == "resolution_failed":
        return "resolution_failed", signals
    if fr in ("pickup_chooser", "order_online_chooser", "no_chooser", "organic_links_only"):
        return "open", signals

    # Fallback to historical provider-discovery state if not checked in Maps fleet.
    if hr == "permanently_closed":
        return "permanently_closed", signals
    if hr == "temporarily_closed":
        return "temporarily_closed", signals
    if hr == "resolution_failed":
        return "resolution_failed", signals
    if hr:
        return "open", signals

    return "unknown", signals


def classify_marketplace_closure(
    platform: str,
    *,
    availability_states: set[str] | frozenset[str] | None = None,
    any_eta: bool = False,
    any_currently_available: bool = False,
    any_opening_soon: bool = False,
    any_next_open: bool = False,
) -> tuple[str, list[str]]:
    """Classify whether a marketplace storefront is active vs strictly inactive on the platform.

    On Uber Eats, a storefront that ONLY ever appears with
    ``availability_state == "NOT_ACCEPTING_ORDERS"`` and zero active-availability evidence
    (no ``eta_str``, never ``is_currently_available=True``, never ``is_store_opening_soon=True``,
    and no ``next_open_time`` — e.g. confirmed-closed *Luke & Lulu's Cafe* or *Bobcat Bonnie's*)
    is NOT proof of an open venue and is marked ``inactive_on_platform``.
    """
    plat = (platform or "").strip().lower()
    states = {str(s).strip().upper() for s in (availability_states or ()) if s}
    if (
        plat == "ubereats"
        and states == {"NOT_ACCEPTING_ORDERS"}
        and not (any_eta or any_currently_available or any_opening_soon or any_next_open)
    ):
        return "inactive_on_platform", ["ubereats:NOT_ACCEPTING_ORDERS_no_eta"]
    return "open", [f"{plat}:listed_active"]
