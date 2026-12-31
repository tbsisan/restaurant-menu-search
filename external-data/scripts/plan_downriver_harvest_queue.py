#!/usr/bin/env python3
"""Plan and emit orchestrator-ready harvest queues from the Downriver Master Registry.

Bridges ``downriver-master-registry.jsonl`` directly into ``orchestrate_menu_harvests.py``
(and each provider-specific orchestrator), prioritizing active Downriver venues that
have BOTH a named direct-ordering channel and at least one Big-3 marketplace
(DoorDash, Uber Eats, Grubhub) for cross-channel price comparison and dish search.

Offline only — performs zero network requests. Enriches registry channels using
already-captured local discovery artifacts:
  1. ``external-data/menu-scraping/recent-doordash-pos-comparison-cohort.md``
  2. ``external-data/menu-scraping/*-target-supplements.json``
  3. ``external-data/raw-untracked/google-maps-provider-discovery*/`` (exact Google ID join)
  4. ``external-data/menu-scraping/provider-discovery-state.jsonl``
  5. ``artifacts/provider-discovery-*/**/evidence.json``

Emits a self-contained queue directory containing:
  - ``queue-manifest.jsonl`` & ``queue-manifest.csv`` (all matched venues, ranked)
  - ``summary.json`` & ``summary.md`` (counts, quick wins, and dry-run commands)
  - ``url-resolution-backlog.jsonl`` (supported-direct venues still missing a direct URL)
  - ``orchestrator-inputs/cohort-restaurants.md`` (for ``--restaurants``)
  - ``orchestrator-inputs/discovery-state.jsonl`` (for ``--<provider>-discovery-state``)
  - ``orchestrator-inputs/provider-targets/<provider>-targets.json`` (for ``--<provider>-targets``)
  - ``orchestrator-inputs/sources/<slug>/sources.json`` (for Uber Eats & Grubhub ``--*-sources-root``)
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter, defaultdict
import csv
import datetime as dt
import json
import math
from pathlib import Path
import re
import unicodedata
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import uuid

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REGISTRY = ROOT / "external-data/derived-untracked/master-registry/downriver-master-registry.jsonl"
DEFAULT_OUTPUT_DIR = ROOT / "external-data/derived-untracked/harvest-queues/downriver-direct-plus-big3-447"
DEFAULT_COHORT = ROOT / "external-data/menu-scraping/recent-doordash-pos-comparison-cohort.md"
DEFAULT_PDS = ROOT / "external-data/menu-scraping/provider-discovery-state.jsonl"
DEFAULT_MENU_SCRAPING = ROOT / "external-data/menu-scraping"
DEFAULT_RAW_UNTRACKED = ROOT / "external-data/raw-untracked"
DEFAULT_ARTIFACTS = ROOT / "artifacts"

BIG3_CHANNELS: tuple[str, ...] = ("doordash", "ubereats", "grubhub")
BIG3_SET: frozenset[str] = frozenset(BIG3_CHANNELS)

# All 26 direct-ordering channels supported by orchestrate_menu_harvests.py
SUPPORTED_DIRECT_CHANNELS: frozenset[str] = frozenset({
    "toast",
    "clover",
    "activemenus",
    "slice",
    "square",
    "hungerrush",
    "menufy",
    "beyondmenu",
    "spoton",
    "cashapp",
    "chownow",
    "skytab",
    "eatstreet",
    "paytronix",
    "allset",
    "appfront",
    "fromtherestaurant",
    "mealkeyway",
    "ezordernow",
    "olo",
    "blizzfull",
    "heartland",
    "owner",
    "dinevate",
    "kwickpos",
    "priority_commerce",
})

# First-party POS / white-label direct ordering vs. regional/specialty non-Big-3 platforms
POS_DIRECT_CHANNELS: frozenset[str] = frozenset({
    "toast",
    "clover",
    "square",
    "spoton",
    "skytab",
    "hungerrush",
    "chownow",
    "olo",
    "appfront",
    "paytronix",
    "mealkeyway",
    "heartland",
    "fromtherestaurant",
    "owner",
    "ezordernow",
    "blizzfull",
    "dinevate",
    "kwickpos",
    "priority_commerce",
})

# Providers that accept --<provider>-targets JSON manifests
MANIFEST_TARGET_PROVIDERS: frozenset[str] = frozenset({
    "activemenus",
    "chownow",
    "fromtherestaurant",
    "heartland",
    "mealkeyway",
    "owner",
})

# Providers that accept --<provider>-discovery-state JSONL
DISCOVERY_STATE_PROVIDERS: frozenset[str] = frozenset({
    "allset",
    "appfront",
    "beyondmenu",
    "blizzfull",
    "cashapp",
    "dinevate",
    "eatstreet",
    "ezordernow",
    "hungerrush",
    "kwickpos",
    "menufy",
    "paytronix",
    "priority_commerce",
    "skytab",
    "slice",
    "spoton",
    "square",
})

# Preferred display label for Markdown cohort table column 5 (matched case-insensitively by orchestrators)
COHORT_LABEL_BY_PROVIDER: dict[str, str] = {
    "toast": "Toast",
    "clover": "Clover",
    "activemenus": "ActiveMenus",
    "slice": "Slice",
    "square": "Square",
    "hungerrush": "HungerRush",
    "menufy": "Menufy",
    "beyondmenu": "BeyondMenu",
    "spoton": "SpotOn",
    "cashapp": "CashApp",
    "chownow": "ChowNow",
    "skytab": "SkyTab",
    "eatstreet": "EatStreet",
    "paytronix": "Paytronix",
    "allset": "Allset",
    "appfront": "AppFront",
    "fromtherestaurant": "FromTheRestaurant",
    "mealkeyway": "MealKeyWay",
    "ezordernow": "EzOrderNow",
    "olo": "Olo",
    "blizzfull": "Blizzfull",
    "heartland": "Heartland",
    "owner": "Owner",
    "dinevate": "Dinevate",
    "kwickpos": "KwickPOS",
    "priority_commerce": "Priority Commerce",
}

# Preferred channel ranking when choosing a venue's primary direct provider
DIRECT_PREFERENCE_ORDER: tuple[str, ...] = (
    "toast",
    "clover",
    "square",
    "spoton",
    "skytab",
    "chownow",
    "hungerrush",
    "olo",
    "appfront",
    "paytronix",
    "owner",
    "mealkeyway",
    "heartland",
    "fromtherestaurant",
    "ezordernow",
    "blizzfull",
    "dinevate",
    "kwickpos",
    "priority_commerce",
    "slice",
    "beyondmenu",
    "menufy",
    "activemenus",
    "cashapp",
    "eatstreet",
    "allset",
)
DIRECT_PREFERENCE_RANK = {ch: idx for idx, ch in enumerate(DIRECT_PREFERENCE_ORDER)}

CLOSED_RESULTS = frozenset({"permanently_closed", "temporarily_closed", "resolution_failed"})

HOST_TO_PROVIDER: tuple[tuple[str, str], ...] = (
    ("order.toasttab.com", "toast"),
    ("www.toasttab.com", "toast"),
    ("toasttab.com", "toast"),
    ("toast.app", "toast"),
    ("clover.com", "clover"),
    ("cloveronline.com", "clover"),
    ("fivestar.express", "activemenus"),
    ("slicelife.com", "slice"),
    ("square.site", "square"),
    ("squareup.com", "square"),
    ("hungerrush.com", "hungerrush"),
    ("menufy.com", "menufy"),
    ("beyondmenu.com", "beyondmenu"),
    ("order.spoton.com", "spoton"),
    ("spoton.com", "spoton"),
    ("cash.app", "cashapp"),
    ("chownow.com", "chownow"),
    ("online.skytab.com", "skytab"),
    ("skytab.com", "skytab"),
    ("eatstreet.com", "eatstreet"),
    ("paytronix.com", "paytronix"),
    ("pxsweb.com", "paytronix"),
    ("allsetnow.com", "allset"),
    ("appfront.app", "appfront"),
    ("fromtherestaurant.com", "fromtherestaurant"),
    ("mealkeyway.com", "mealkeyway"),
    ("ezordernow.com", "ezordernow"),
    ("olo.com", "olo"),
    ("blizzfull.com", "blizzfull"),
    ("heartland.us", "heartland"),
    ("owner.com", "owner"),
    ("dinevate.com", "dinevate"),
    ("kwickmenu.com", "kwickpos"),
    ("doordash.com", "doordash"),
    ("ubereats.com", "ubereats"),
    ("grubhub.com", "grubhub"),
)

LABEL_ALIASES: dict[str, str] = {
    "toast": "toast",
    "clover": "clover",
    "order clover": "clover",
    "activemenus": "activemenus",
    "fivestar": "activemenus",
    "five star": "activemenus",
    "slice": "slice",
    "square": "square",
    "hungerrush": "hungerrush",
    "menufy": "menufy",
    "beyondmenu": "beyondmenu",
    "beyond menu": "beyondmenu",
    "spoton": "spoton",
    "cash app": "cashapp",
    "cash.app": "cashapp",
    "cashapp": "cashapp",
    "chownow": "chownow",
    "skytab": "skytab",
    "skytab ordering": "skytab",
    "online.skytab.com": "skytab",
    "eatstreet": "eatstreet",
    "paytronix": "paytronix",
    "allset": "allset",
    "appfront": "appfront",
    "fromtherestaurant": "fromtherestaurant",
    "mealkeyway": "mealkeyway",
    "ezordernow": "ezordernow",
    "olo": "olo",
    "olo direct ordering": "olo",
    "blizzfull": "blizzfull",
    "heartland": "heartland",
    "heartland restaurant": "heartland",
    "owner": "owner",
    "owner.com": "owner",
    "dinevate": "dinevate",
    "kwickpos": "kwickpos",
    "priority commerce": "priority_commerce",
    "priority_commerce": "priority_commerce",
    "priority-commerce": "priority_commerce",
}


def norm_text(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).strip()


def slugify(value: str | None, *, sep: str = "-") -> str:
    raw = (value or "").casefold().replace("&", " and ")
    cleaned = re.sub(r"[^a-z0-9]+", sep, raw).strip(sep)
    return cleaned or "restaurant"


def canonical_label_to_provider(label: str | None) -> str | None:
    raw = (label or "").strip().casefold()
    if not raw:
        return None
    if raw in LABEL_ALIASES:
        return LABEL_ALIASES[raw]
    # Handle annotations like "SkyTab ordering (vendor not independently confirmed)"
    base = re.sub(r"\s*\(.*?\)\s*", "", raw).strip()
    if base in LABEL_ALIASES:
        return LABEL_ALIASES[base]
    return None


def classify_url(url: str | None, *, hint_provider: str | None = None) -> str | None:
    """Identify which ordering provider a URL belongs to, rejecting CDN/media/root noise."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").casefold()
    path = parts.path or ""
    if not host:
        return None
    if any(bad in host for bad in ("cdn.", "media.", "media-cdn.", "static.", "static-content.", "tables.toasttab.com")):
        return None
    for domain, provider in HOST_TO_PROVIDER:
        if host == domain or host.endswith("." + domain):
            if (not path or path == "/") and provider not in ("square", "clover"):
                return None
            return provider
    # Custom-domain direct ordering storefronts (Menufy, Olo, AppFront, Owner, Priority Commerce, etc.)
    if hint_provider in SUPPORTED_DIRECT_CHANNELS:
        return hint_provider
    return None


def _ensure_query_param(url: str, key: str, value: str) -> str:
    parts = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.casefold() != key.casefold()]
    pairs.append((key, value))
    return urlunsplit(parts._replace(query=urlencode(pairs), fragment=""))


def extract_doordash_store_id(url: str | None) -> str | None:
    if not isinstance(url, str):
        return None
    match = re.search(r"/store/(?:[^/?#]*-)?(\d+)(?:/|[?#]|$)", url)
    return match.group(1) if match else None


def extract_ubereats_store_id(url: str | None) -> str | None:
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    if (parts.hostname or "").casefold() not in ("www.ubereats.com", "ubereats.com"):
        return None
    segs = [s for s in parts.path.split("/") if s]
    if len(segs) < 3 or segs[0] != "store":
        return None
    token = segs[2]
    try:
        return str(uuid.UUID(token))
    except ValueError:
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
            return str(uuid.UUID(bytes=raw))
        except (ValueError, TypeError):
            return None


def extract_grubhub_store_id(url: str | None) -> str | None:
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    if (parts.hostname or "").casefold() not in ("www.grubhub.com", "grubhub.com"):
        return None
    match = re.fullmatch(r"/restaurant/[^/]+/(\d+)/?", parts.path)
    return match.group(1) if match else None


_TOAST_SLUG_GENERIC_TOKENS = frozenset({
    "the", "and", "for", "with", "bar", "grill", "grille", "restaurant",
    "cafe", "kitchen", "pizza", "pizzeria", "deli", "bakery", "express",
    "food", "eats", "house", "location", "online", "inc", "llc", "co", "mi",
})


def _fold_ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").casefold()


def _toast_app_slug_matches_venue(slug: str, venue_name: str, venue_city: str = "") -> bool:
    """Guard against co-located wrong-tenant ``toast.app`` derivations (e.g. BBQ Central at Yoshi's address)."""
    folded_slug = _fold_ascii(slug)
    if re.match(r"^\d+-", folded_slug):
        # Address-named Toast storefronts (e.g. 5006-s-wayne-rd-wayne-mi-48184) are valid.
        return True
    slug_compact = re.sub(r"[^a-z0-9]", "", folded_slug)
    city_tokens = set(re.findall(r"[a-z0-9]{3,}", _fold_ascii(venue_city)))
    name_tokens = [
        tok for tok in re.findall(r"[a-z0-9]{3,}", _fold_ascii(venue_name))
        if tok not in _TOAST_SLUG_GENERIC_TOKENS and tok not in city_tokens
    ]
    if not name_tokens:
        return True
    return any(tok in slug_compact for tok in name_tokens)


def extract_toast_slug(url: str | None) -> str | None:
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    host = (parts.hostname or "").casefold()
    segs = [s for s in parts.path.split("/") if s]
    if host == "order.toasttab.com" and len(segs) >= 2 and segs[0] == "online":
        return segs[1].casefold()
    if host in ("www.toasttab.com", "toasttab.com"):
        if len(segs) >= 3 and segs[0] == "local" and segs[1] == "order":
            return segs[2].casefold()
        if len(segs) >= 1 and segs[0] not in ("local", "restaurants", "giftcards"):
            return segs[0].casefold()
    if host == "toast.app" and len(segs) >= 2 and segs[0] == "r":
        return segs[1].casefold()
    return None


def extract_clover_identity(url: str | None) -> tuple[str, str] | None:
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.username or parts.password or parts.port:
        return None
    host = (parts.hostname or "").casefold()
    if host in ("clover.com", "www.clover.com"):
        match = re.fullmatch(r"/online-ordering/([A-Za-z0-9_-]+)/?", parts.path)
        if match and match.group(1).casefold() != "not-found":
            return "id", match.group(1)
    match = re.fullmatch(r"([a-z0-9][a-z0-9-]*)\.cloveronline\.com", host)
    if match and parts.path in ("", "/", "/menu/all", "/menu/all/"):
        return "slug", match.group(1)
    return None


def extract_activemenus_id(url: str | None) -> str | None:
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    if (parts.hostname or "").casefold() not in ("fivestar.express", "www.fivestar.express"):
        return None
    m1 = re.fullmatch(r"/glue/express/([1-9][0-9]*)/?", parts.path)
    if m1:
        return m1.group(1)
    m2 = re.fullmatch(r"/order/restaurant/[^/]+/([1-9][0-9]*)/?", parts.path)
    if m2:
        return m2.group(1)
    return None


def normalize_provider_url(
    provider: str,
    url: str | None,
    *,
    venue_name: str = "",
    venue_city: str = "",
    store_id: str | None = None,
    allow_derived: bool = True,
) -> tuple[str | None, str | None, str | None]:
    """Validate and canonicalize a provider URL against its orchestrator contract.

    Returns ``(canonical_url, derivation_tag_or_None, rejection_reason_or_None)``.
    ``derivation_tag`` is ``None`` when the URL was already contract-valid as observed.
    """
    raw = (url or "").strip()
    if raw.startswith("http://"):
        raw = "https://" + raw[len("http://"):]
    if "..." in raw:
        return None, None, "truncated_url_ellipsis"

    if provider == "doordash":
        sid = extract_doordash_store_id(raw) or (str(store_id) if store_id and str(store_id).isdigit() else None)
        if not sid:
            return None, None, "missing_doordash_store_id"
        if raw and re.search(r"/store/[^/?#]+-\d+(?:/|[?#]|$)", raw):
            return _ensure_query_param(raw, "pickup", "true"), None, None
        slug = slugify(f"{venue_name} {venue_city}") if venue_name else "store"
        return f"https://www.doordash.com/store/{slug}-{sid}/?pickup=true", "normalized_doordash_store_id", None

    if provider == "ubereats":
        if not raw or not raw.startswith("https://"):
            return None, None, "missing_ubereats_url"
        sid = extract_ubereats_store_id(raw)
        if not sid:
            return None, None, "invalid_ubereats_url"
        parts = urlsplit(raw)
        clean = urlunsplit(("https", "www.ubereats.com", parts.path.rstrip("/"), "", ""))
        return clean, None, None

    if provider == "grubhub":
        if not raw or not raw.startswith("https://"):
            return None, None, "missing_grubhub_url"
        sid = extract_grubhub_store_id(raw)
        if not sid:
            return None, None, "invalid_grubhub_url"
        parts = urlsplit(raw)
        clean = urlunsplit(("https", "www.grubhub.com", parts.path.rstrip("/"), "", ""))
        return clean, None, None

    if provider == "toast":
        if not raw:
            return None, None, "missing_toast_url"
        parts = urlsplit(raw)
        host = (parts.hostname or "").casefold()
        if host == "order.toasttab.com":
            segs = [s for s in parts.path.split("/") if s]
            if len(segs) >= 2 and segs[0] == "online" and segs[1]:
                base_path = f"/online/{segs[1]}"
                clean = urlunsplit(("https", "order.toasttab.com", base_path, parts.query if len(segs) == 2 else "", ""))
                tag = None if len(segs) == 2 else "normalized_toast_deep_link"
                return _ensure_query_param(clean, "diningOption", "takeout"), tag, None
        slug = extract_toast_slug(raw)
        if slug:
            if host in ("www.toasttab.com", "toasttab.com"):
                return (
                    f"https://order.toasttab.com/online/{slug}?diningOption=takeout",
                    "normalized_toasttab_order_slug",
                    None,
                )
            if host == "toast.app":
                if not allow_derived:
                    return None, None, "toast_app_derivation_disabled"
                return (
                    f"https://order.toasttab.com/online/{slug}?diningOption=takeout",
                    "derived_from_toast_app_slug",
                    None,
                )
        return None, None, "invalid_toast_url"

    if provider == "activemenus":
        if not raw and store_id and str(store_id).isdigit() and allow_derived:
            return (
                f"https://www.fivestar.express/glue/express/{store_id}?pickup=true",
                "derived_from_activemenus_store_id",
                None,
            )
        if not raw:
            return None, None, "missing_activemenus_url"
        parts = urlsplit(raw)
        host = (parts.hostname or "").casefold()
        if host in ("fivestar.express", "www.fivestar.express"):
            m_glue = re.fullmatch(r"/glue/express/([1-9][0-9]*)/?", parts.path)
            if m_glue:
                return f"https://www.fivestar.express/glue/express/{m_glue.group(1)}?pickup=true", None, None
            m_order = re.fullmatch(r"/order/restaurant/[^/]+/([1-9][0-9]*)/?", parts.path)
            if m_order:
                if not allow_derived:
                    return None, None, "activemenus_derivation_disabled"
                return (
                    f"https://www.fivestar.express/glue/express/{m_order.group(1)}?pickup=true",
                    "derived_from_activemenus_order_id",
                    None,
                )
        return None, None, "invalid_activemenus_url"

    if provider == "clover":
        if not raw:
            return None, None, "missing_clover_url"
        ident = extract_clover_identity(raw)
        if not ident:
            return None, None, "invalid_clover_url"
        parts = urlsplit(raw)
        return urlunsplit(parts._replace(fragment="")), None, None

    if provider == "chownow":
        if not raw:
            return None, None, "missing_chownow_url"
        parts = urlsplit(raw)
        if (parts.hostname or "").casefold() in ("www.chownow.com", "chownow.com", "order.chownow.com") and re.fullmatch(
            r"/order/\d+/locations/\d+/?", parts.path
        ):
            clean = urlunsplit(("https", "www.chownow.com", parts.path.rstrip("/"), "", ""))
            return clean, None, None
        return None, None, "invalid_chownow_url"

    if provider == "slice":
        if not raw:
            return None, None, "missing_slice_url"
        parts = urlsplit(raw)
        if (parts.hostname or "").casefold() in ("slicelife.com", "www.slicelife.com") and "/restaurants/" in parts.path:
            return urlunsplit(("https", "slicelife.com", parts.path.rstrip("/"), "", "")), None, None
        return None, None, "invalid_slice_url"

    if provider == "beyondmenu":
        if not raw:
            return None, None, "missing_beyondmenu_url"
        parts = urlsplit(raw)
        if (parts.hostname or "").casefold() in ("www.beyondmenu.com", "beyondmenu.com") and parts.path.endswith(".aspx"):
            return urlunsplit(("https", "www.beyondmenu.com", parts.path, "", "")), None, None
        return None, None, "invalid_beyondmenu_url"

    if provider == "square":
        if not raw:
            return None, None, "missing_square_url"
        parts = urlsplit(raw)
        host = (parts.hostname or "").casefold()
        if host.endswith(".square.site") or host in ("squareup.com", "www.squareup.com"):
            clean_path = parts.path.rstrip("/") or ""
            return urlunsplit(("https", host, clean_path, parts.query, "")), None, None
        return None, None, "invalid_square_url"

    if provider == "spoton":
        if not raw:
            return None, None, "missing_spoton_url"
        parts = urlsplit(raw)
        host = (parts.hostname or "").casefold()
        if (host == "order.spoton.com" or host.endswith(".spoton.com")) and len([s for s in parts.path.split("/") if s]) >= 1:
            return urlunsplit(parts._replace(fragment="")), None, None
        return None, None, "invalid_spoton_url"

    if provider == "skytab":
        if not raw:
            return None, None, "missing_skytab_url"
        parts = urlsplit(raw)
        host = (parts.hostname or "").casefold()
        if host in ("online.skytab.com", "skytab.com", "www.skytab.com") and len([s for s in parts.path.split("/") if s]) >= 1:
            return urlunsplit(parts._replace(fragment="")), None, None
        return None, None, "invalid_skytab_url"

    if provider == "hungerrush":
        if not raw:
            return None, None, "missing_hungerrush_url"
        parts = urlsplit(raw)
        host = (parts.hostname or "").casefold()
        if host.endswith("hungerrush.com") and parts.path not in ("", "/"):
            return urlunsplit(parts._replace(fragment="")), None, None
        return None, None, "invalid_hungerrush_url"

    if provider == "menufy":
        if not raw or not raw.startswith("https://"):
            return None, None, "missing_menufy_url"
        parts = urlsplit(raw)
        host = (parts.hostname or "").casefold()
        if not host or host in ("restaurant.menufy.com", "www.menufy.com", "menufy.com"):
            return None, None, "invalid_menufy_host"
        if any(bad in parts.path.casefold() for bad in ("accessibility", "privacy", "terms")):
            return None, None, "non_storefront_menufy_path"
        if parts.path not in ("", "/") or host.endswith(".menufy.com"):
            try:
                import menufy_contract  # local script contract check
                return menufy_contract.canonical_url(raw), None, None
            except ImportError:
                return urlunsplit(parts._replace(fragment="")), None, None
            except Exception:
                return None, None, "menufy_contract_rejected"
        return None, None, "invalid_menufy_url"

    if provider == "mealkeyway":
        if not raw or not raw.startswith("https://"):
            return None, None, "missing_mealkeyway_url"
        try:
            import mealkeyway_contract
            scope = mealkeyway_contract.storefront(raw)
            return scope["url"], None, None
        except ImportError:
            parts = urlsplit(raw)
            q = dict(parse_qsl(parts.query))
            if (parts.hostname or "").casefold().endswith("mealkeyway.com") and q.get("mid", "").isdigit():
                return urlunsplit(parts._replace(fragment="")), None, None
            return None, None, "invalid_mealkeyway_url"
        except Exception:
            return None, None, "mealkeyway_contract_rejected"

    # Generic HTTPS check for remaining supported direct providers (eatstreet, olo, cashapp, appfront, etc.)
    if not raw or not raw.startswith("https://"):
        return None, None, f"missing_{provider}_url"
    parts = urlsplit(raw)
    if not parts.hostname:
        return None, None, f"invalid_{provider}_url"
    return urlunsplit(parts._replace(fragment="")), None, None


# ---------------------------------------------------------------------------
# Offline URL Enrichment Sources
# ---------------------------------------------------------------------------

def load_cohort_enrichment(
    cohort_path: Path,
) -> tuple[dict[tuple[str, str], dict[str, tuple[str, str]]], dict[str, dict[str, tuple[str, str]]]]:
    """Load verified URLs from ``recent-doordash-pos-comparison-cohort.md`` by (name, city) and DoorDash store_id."""
    by_nc: dict[tuple[str, str], dict[str, tuple[str, str]]] = defaultdict(dict)
    by_dd_id: dict[str, dict[str, tuple[str, str]]] = defaultdict(dict)
    if not cohort_path.is_file():
        return by_nc, by_dd_id
    for line in cohort_path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("|") or line.startswith("| ---"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 6 or not cells[0].isdigit():
            continue
        key = (norm_text(cells[1]), norm_text(cells[2]))
        dd_url = cells[3]
        dd_sid = extract_doordash_store_id(dd_url)
        if dd_url.startswith("http"):
            by_nc[key]["doordash"] = (dd_url, "cohort_md")
            if dd_sid:
                by_dd_id[dd_sid]["doordash"] = (dd_url, "cohort_md")
        prov = canonical_label_to_provider(cells[4])
        direct_url = cells[5]
        if prov and direct_url.startswith("http"):
            by_nc[key][prov] = (direct_url, "cohort_md")
            if dd_sid:
                by_dd_id[dd_sid][prov] = (direct_url, "cohort_md")
    return by_nc, by_dd_id


def load_supplement_enrichment(menu_scraping_dir: Path) -> dict[tuple[str, str], dict[str, tuple[str, str]]]:
    """Load verified direct URLs from ``*-target-supplements.json`` files."""
    index: dict[tuple[str, str], dict[str, tuple[str, str]]] = defaultdict(dict)
    if not menu_scraping_dir.is_dir():
        return index
    for fp in sorted(menu_scraping_dir.glob("*-target-supplements.json")):
        prov_prefix = fp.name.replace("-target-supplements.json", "").replace("-", "_")
        prov = canonical_label_to_provider(prov_prefix) or prov_prefix
        try:
            doc = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        rows = doc if isinstance(doc, list) else (doc.get("targets") or doc.get("entries") or [])
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            name, city = row.get("name"), row.get("city")
            url = row.get("ordering_url") or row.get("pos_url") or row.get("url")
            if name and city and isinstance(url, str) and url.startswith("http"):
                index[(norm_text(name), norm_text(city))][prov] = (url, f"supplement:{fp.name}")
    return index


def load_maps_fleet_url_enrichment(raw_untracked_dir: Path) -> dict[str, dict[str, list[str]]]:
    """Use resolved picker and organic destinations for the exact Google listing.

    Historical provider-urls.json files contain arbitrary page source URLs,
    including image credits. Never use those or URLs inferred from them.
    """
    by_gid: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for fp in sorted(raw_untracked_dir.glob("google-maps-provider-discovery*/results/*.json")):
        try:
            doc = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        record = doc.get("record") or {}
        gid = (doc.get("listing") or {}).get("source_id") or record.get("source_id")
        if not gid or record.get("result") in CLOSED_RESULTS:
            continue
        if record.get("source_id") and record["source_id"] != gid:
            continue
        for sources in (record.get("provider_sources") or {}).values():
            for row in sources or []:
                if not isinstance(row, dict) or row.get("method") not in {
                    "google_chooser", "google_locations_chooser", "google_organic_result"
                }:
                    continue
                if row.get("identity") == "provider_url_address":
                    continue  # Old parser borrowed an embedded URL from elsewhere in the page.
                url = row.get("target_url")
                provider = classify_url(url)
                if provider and url not in by_gid[gid][provider]:
                    by_gid[gid][provider].append(url)
    return by_gid


def load_pds_enrichment(pds_path: Path) -> dict[tuple[str, str], dict[str, list[str]]]:
    """Load saved URLs from ``provider-discovery-state.jsonl``, skipping closed results."""
    by_nc: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    if not pds_path.is_file():
        return by_nc
    for line in pds_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("result") in CLOSED_RESULTS:
            continue
        key = (norm_text(row.get("name")), norm_text(row.get("city")))
        if not key[0] or not key[1]:
            continue
        dd_url = row.get("doordash_url") or ""
        if isinstance(dd_url, str) and dd_url.startswith("http") and dd_url not in by_nc[key]["doordash"]:
            by_nc[key]["doordash"].append(dd_url)
        pos_url = row.get("pos_url") or ""
        if isinstance(pos_url, str) and pos_url.startswith("http"):
            hint = canonical_label_to_provider(row.get("pos"))
            prov = classify_url(pos_url, hint_provider=hint)
            if prov and pos_url not in by_nc[key][prov]:
                by_nc[key][prov].append(pos_url)
    return by_nc


def load_artifacts_evidence_enrichment(artifacts_dir: Path) -> dict[tuple[str, str], dict[str, list[str]]]:
    """Load verified provider links from ``artifacts/provider-discovery-*/**/evidence.json``."""
    by_nc: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    if not artifacts_dir.is_dir():
        return by_nc
    for fp in sorted(artifacts_dir.glob("provider-discovery-*/**/evidence.json")):
        try:
            doc = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        # Old Google snapshots enumerate every link, including unrelated cards.
        # Direct merchant evidence is independent of the Google search page.
        if doc.get("stage") != "first-party":
            continue
        ent = doc.get("entry") or {}
        key = (norm_text(ent.get("name")), norm_text(ent.get("city")))
        if not key[0] or not key[1]:
            continue
        for lk in doc.get("links") or []:
            if not isinstance(lk, dict):
                continue
            url = lk.get("url")
            if not isinstance(url, str) or not url.startswith("http"):
                continue
            hint = canonical_label_to_provider(lk.get("platform") or lk.get("text"))
            prov = classify_url(url, hint_provider=hint)
            if prov and url not in by_nc[key][prov]:
                by_nc[key][prov].append(url)
    return by_nc


# ---------------------------------------------------------------------------
# Existing Local Capture Scanner (Read-Only)
# ---------------------------------------------------------------------------

def _doordash_capture_mode(doc: dict[str, Any], path: Path) -> str:
    """Detect whether a DoorDash harvest artifact captured ``pickup`` or ``delivery``."""
    su = str(doc.get("source_url") or "").casefold()
    if "pickup=true" in su:
        return "pickup"
    sel = ((doc.get("harvest") or {}).get("selection") or {})
    ft = str(sel.get("fulfillment_type") or "").casefold()
    if ft in ("pickup", "delivery"):
        return ft
    for it in (doc.get("items") or [])[:5]:
        if isinstance(it, dict):
            ift = str(((it.get("item_page_capture") or {}).get("fulfillment_type")) or "").casefold()
            if ift in ("pickup", "delivery"):
                return ift
    low_name = path.name.casefold()
    if "-pickup-" in low_name or low_name.startswith("pickup-"):
        return "pickup"
    return "delivery"


def scan_existing_captures(menu_scraping_dir: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """Scan local menu artifacts and report pickup/takeout capture status separately from delivery.

    - DoorDash, Uber Eats, Grubhub, and Clover record ``pickup`` (primary ``status``) and
      ``delivery`` (``delivery_status``) separately so delivery-only historical harvests are
      never mistaken for pickup-complete captures.
    - Legacy Toast ``*-raw.json`` DOM-only scrapes with ``0`` captured option modals are
      recorded under ``legacy_no_options_items`` instead of resumable ``partial`` progress.
    """
    status: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    if not menu_scraping_dir.is_dir():
        return status

    rank = {"not_started": 0, "partial": 1, "complete": 2}

    def _entry(provider: str, ident: str) -> dict[str, Any]:
        return status[provider].setdefault(
            ident,
            {
                "status": "not_started",
                "items": 0,
                "artifact": None,
                "delivery_status": "not_started",
                "delivery_items": 0,
                "delivery_artifact": None,
            },
        )

    def _rel(artifact: Path) -> str:
        return str(artifact.relative_to(ROOT)) if artifact.is_relative_to(ROOT) else str(artifact)

    def _record_mode(
        provider: str,
        ident: str,
        mode: str,
        state: str,
        artifact: Path,
        item_count: int = 0,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        rec = _entry(provider, ident)
        st_key = "status" if mode in ("pickup", "takeout") else "delivery_status"
        cnt_key = "items" if mode in ("pickup", "takeout") else "delivery_items"
        art_key = "artifact" if mode in ("pickup", "takeout") else "delivery_artifact"
        if rank[state] > rank[rec[st_key]] or (rank[state] == rank[rec[st_key]] and item_count > rec[cnt_key]):
            rec[st_key] = state
            rec[cnt_key] = item_count
            rec[art_key] = _rel(artifact)
            if extra:
                rec.update(extra)

    # 1. DoorDash raw harvests in doordash_spike/ and pickup-recaptures-20261106/orchestrated/
    dd_dirs = [
        menu_scraping_dir / "doordash_spike",
        menu_scraping_dir / "pickup-recaptures-20261106" / "orchestrated",
    ]
    for dd_dir in dd_dirs:
        if not dd_dir.is_dir():
            continue
        for fp in dd_dir.glob("*.json"):
            name = fp.name
            if (
                name.endswith((".parsed.json", "-parsed.json", "-normalized.json", ".discovery.json", ".discovery-history.json"))
                or "jsonld" in name
                or "ratings" in name
            ):
                continue
            try:
                doc = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
                continue
            sid = str(doc.get("store_id") or extract_doordash_store_id(doc.get("source_url")) or "")
            if not sid:
                continue
            items = doc["items"]
            n_items = sum(1 for it in items if isinstance(it, dict) and it.get("item_page")) or len(items)
            if n_items <= 0:
                continue
            is_complete = doc.get("complete") is True or (doc.get("harvest") or {}).get("state") == "complete"
            mode = _doordash_capture_mode(doc, fp)
            _record_mode("doordash", sid, mode, "complete" if is_complete else "partial", fp, n_items)

    # 2. Toast checkpoints in toast_spike/ (ignore 0-option legacy DOM-only *-raw.json for resumable status)
    toast_dir = menu_scraping_dir / "toast_spike"
    if toast_dir.is_dir():
        for fp in toast_dir.glob("*.json"):
            if ".attempts." in fp.name or ".discovery." in fp.name:
                continue
            try:
                doc = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(doc, dict) or not isinstance(doc.get("result"), list):
                continue
            slug = extract_toast_slug(doc.get("source_url")) or extract_toast_slug(doc.get("final_url"))
            if not slug:
                continue
            res = doc["result"]
            n_items = len(res)
            if n_items <= 0:
                continue
            modal_captured = sum(
                1
                for it in res
                if isinstance(it, dict)
                and (
                    it.get("modal_capture_status") == "captured"
                    or (doc.get("options_captured") is True and bool(it.get("option_groups")))
                )
            )
            is_complete = doc.get("complete") is True and doc.get("options_captured") is True
            if is_complete:
                _record_mode("toast", slug, "takeout", "complete", fp, n_items, extra={"modal_captured": modal_captured})
            elif modal_captured > 0:
                _record_mode("toast", slug, "takeout", "partial", fp, modal_captured, extra={"modal_captured": modal_captured, "listed_items": n_items})
            else:
                rec = _entry("toast", slug)
                rec["legacy_no_options_items"] = max(int(rec.get("legacy_no_options_items") or 0), n_items)

    # 3. Clover captures in clover_spike/{pickup,delivery}/
    clover_dir = menu_scraping_dir / "clover_spike"
    if clover_dir.is_dir():
        for fp in clover_dir.rglob("*.json"):
            if ".attempts." in fp.name:
                continue
            try:
                doc = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
                continue
            ident = extract_clover_identity(doc.get("source_url"))
            if not ident:
                continue
            key = f"{ident[0]}:{ident[1]}"
            n_items = len(doc["items"])
            if n_items <= 0:
                continue
            mode = str((doc.get("fulfillment") or {}).get("mode") or fp.parent.name).casefold()
            if mode not in ("pickup", "delivery"):
                mode = "pickup"
            is_complete = doc.get("complete") is True and doc.get("options_captured") is True
            _record_mode("clover", key, mode, "complete" if is_complete else "partial", fp, n_items)

    # 4. Uber Eats harvest states across */menus/{pickup,delivery}/ubereats-harvest-state.json
    for fp in menu_scraping_dir.glob("*/menus/**/ubereats-harvest-state.json"):
        try:
            doc = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        sid = extract_ubereats_store_id(doc.get("source_url"))
        if not sid:
            continue
        mode = str((doc.get("scope") or {}).get("order_mode") or fp.parent.name).casefold()
        if mode not in ("pickup", "delivery"):
            mode = "delivery"
        sel = ((doc.get("harvest") or {}).get("selection") or {})
        n_items = int(sel.get("successful") or 0)
        if n_items <= 0:
            continue
        _record_mode("ubereats", sid, mode, "complete" if doc.get("complete") is True else "partial", fp, n_items)

    # 5. Grubhub harvest states across */**/grubhub-harvest-state.json
    for fp in menu_scraping_dir.glob("*/**/grubhub-harvest-state.json"):
        try:
            doc = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        sid = extract_grubhub_store_id(doc.get("source_url"))
        if not sid:
            continue
        mode = str(doc.get("order_mode") or ("pickup" if "pickup" in fp.parts else "delivery")).casefold()
        if mode not in ("pickup", "delivery"):
            mode = "delivery"
        sel = ((doc.get("harvest") or {}).get("selection") or {})
        n_items = int(sel.get("successful") or 0)
        if n_items <= 0:
            continue
        _record_mode("grubhub", sid, mode, "complete" if doc.get("complete") is True else "partial", fp, n_items)

    return status


def lookup_capture_status(
    captures: dict[str, dict[str, dict[str, Any]]],
    provider: str,
    url: str | None,
    store_id: str | None = None,
) -> dict[str, Any]:
    default = {
        "status": "not_started",
        "items": 0,
        "artifact": None,
        "delivery_status": "not_started",
        "delivery_items": 0,
        "delivery_artifact": None,
    }
    if provider == "doordash":
        sid = extract_doordash_store_id(url) or (str(store_id) if store_id else None)
        return captures.get("doordash", {}).get(sid or "", default)
    if provider == "toast":
        slug = extract_toast_slug(url)
        return captures.get("toast", {}).get(slug or "", default)
    if provider == "clover":
        ident = extract_clover_identity(url)
        key = f"{ident[0]}:{ident[1]}" if ident else ""
        return captures.get("clover", {}).get(key, default)
    if provider == "ubereats":
        sid = extract_ubereats_store_id(url)
        return captures.get("ubereats", {}).get(sid or "", default)
    if provider == "grubhub":
        sid = extract_grubhub_store_id(url) or (str(store_id) if store_id else None)
        return captures.get("grubhub", {}).get(sid or "", default)
    return default


# ---------------------------------------------------------------------------
# Core Planning & Ranking
# ---------------------------------------------------------------------------

def _store_id_from_link(provider: str, url: str) -> str | None:
    """Return only IDs comparable to this provider's catalog IDs (e.g. not Toast slugs)."""
    if provider == "doordash":
        return extract_doordash_store_id(url)
    if provider == "ubereats":
        return extract_ubereats_store_id(url)
    if provider == "grubhub":
        return extract_grubhub_store_id(url)
    if provider == "activemenus":
        return extract_activemenus_id(url)
    if provider == "beyondmenu":
        match = re.match(r"/(\d+)/", urlsplit(url).path)
        return match[1] if match else None
    if provider == "chownow":
        match = re.fullmatch(r"/order/\d+/locations/(\d+)/?", urlsplit(url).path)
        return match[1] if match else None
    return None


def _review_key(provider: str, url: str) -> tuple:
    """Compare destinations across slugs, item deep links and tracking parameters."""
    if sid := _store_id_from_link(provider, url):
        return ("id", sid)
    if provider == "toast" and (slug := extract_toast_slug(url)):
        return ("toast", slug)
    if provider == "clover" and (identity := extract_clover_identity(url)):
        return ("clover", identity)
    parts = urlsplit(url)
    # Do not let tracking/fulfillment parameters hide a match, or conflate
    # separate branches hosted at the same path (notably Square).
    locations = tuple(sorted(
        (k.lower(), v) for k, v in parse_qsl(parts.query)
        if k.lower() in {"location", "location_id", "locationid", "restaurantid",
                         "storeid", "spot_id", "destination", "merchant_id"}
    ))
    return ("path", parts.hostname, parts.path.rstrip("/"), locations)


def _review_flags(venue: dict, provider: str) -> dict[tuple, set[str]]:
    flags = defaultdict(set)
    candidates = venue.get("provider_review_candidates")
    if candidates is None:
        # Registries before grouped review rows still retain per-receipt flags.
        candidates = (
            {"channel": f["channel"], "url": f.get("url") or f.get("review_url"),
             "reasons": [f.get("review") or "unverified_destination"]}
            for check in venue.get("provider_discovery", []) for f in check["findings"]
            if f.get("review") or f.get("review_url")
        )
    for candidate in candidates:
        if candidate["channel"] == provider and candidate.get("url"):
            flags[_review_key(provider, candidate["url"])].update(candidate.get("reasons") or ["needs_review"])
    return flags


def _pick_best_url_for_channel(
    provider: str,
    *,
    venue: dict[str, Any],
    channel_info: dict[str, Any],
    cohort_idx: dict[tuple[str, str], dict[str, tuple[str, str]]],
    cohort_dd_idx: dict[str, dict[str, tuple[str, str]]],
    supp_idx: dict[tuple[str, str], dict[str, tuple[str, str]]],
    maps_idx: dict[str, dict[str, list[str]]],
    pds_idx: dict[tuple[str, str], dict[str, list[str]]],
    ev_idx: dict[tuple[str, str], dict[str, list[str]]],
    allow_derived: bool,
) -> dict[str, Any]:
    """Choose the highest-precedence contract-valid URL for one (venue, provider) pair."""
    name = venue.get("canonical_name") or ""
    city = venue.get("city") or ""
    nc = (norm_text(name), norm_text(city))
    dd_ch = (venue.get("ordering_channels") or {}).get("doordash") or {}
    venue_dd_sid = str(dd_ch.get("store_id") or "")
    if not venue_dd_sid and (dd_url := dd_ch.get("store_url")):
        # A disputed DoorDash link cannot establish the branch for a direct
        # provider by way of the historical DoorDash comparison cohort.
        if _review_key("doordash", dd_url) not in _review_flags(venue, "doordash"):
            venue_dd_sid = extract_doordash_store_id(dd_url) or ""
    gids = [
        sr["source_id"]
        for sr in (venue.get("source_records") or [])
        if sr.get("source") == "google" and sr.get("source_id")
    ]
    store_id = channel_info.get("store_id")
    reg_url = channel_info.get("store_url") or ""
    flags = _review_flags(venue, provider)
    expected_id = str(store_id or _store_id_from_link(provider, reg_url) or "")

    candidates: list[tuple[int, str, str]] = []  # (priority, url, provenance)
    if provider in cohort_idx.get(nc, {}):
        u, src = cohort_idx[nc][provider]
        candidates.append((10, u, src))
    elif venue_dd_sid and provider in cohort_dd_idx.get(venue_dd_sid, {}):
        u, src = cohort_dd_idx[venue_dd_sid][provider]
        candidates.append((12, u, f"{src}_by_dd_id"))
    if provider in supp_idx.get(nc, {}):
        u, src = supp_idx[nc][provider]
        candidates.append((15, u, src))
    def _square_has_location(url: str) -> bool:
        low = url.lower()
        return "location_id=" in low or "location=" in low

    for gid in gids:
        for u in maps_idx.get(gid, {}).get(provider, []):
            # Prefer order.toasttab.com over www.toasttab.com or toast.app, and
            # location-qualified Square URLs over bare multi-location Square hosts.
            if provider == "toast":
                prio = 20 if "order.toasttab.com" in u else 25
            elif provider == "square":
                prio = 18 if _square_has_location(u) else 25
            else:
                prio = 20
            candidates.append((prio, u, "maps_fleet_ordering_sources"))
    for u in pds_idx.get(nc, {}).get(provider, []):
        if provider == "toast":
            prio = 30 if "order.toasttab.com" in u else 35
        elif provider == "square":
            prio = 19 if _square_has_location(u) else 35
        else:
            prio = 30
        candidates.append((prio, u, "provider_discovery_state"))
    for u in ev_idx.get(nc, {}).get(provider, []):
        candidates.append((40, u, "artifacts_evidence"))
    if reg_url:
        # Put direct registry URL ahead of weak candidates unless Toast needs toast.app upgrade
        # or Square has a bare host while another source carries location_id.
        if provider == "toast" and "toast.app" in reg_url:
            prio = 45
        elif provider == "square" and not _square_has_location(reg_url):
            prio = 26
        else:
            prio = 22
        candidates.append((prio, reg_url, f"registry:{channel_info.get('discovered_via') or 'unknown'}"))
    elif store_id and provider in ("doordash", "activemenus"):
        candidates.append((50, "", f"registry_store_id:{channel_info.get('discovered_via') or 'unknown'}"))

    candidates.sort(key=lambda item: item[0])

    best_observed: dict[str, Any] | None = None
    best_derived: dict[str, Any] | None = None
    last_rejection: str | None = None
    held_reasons: set[str] = set()

    for _, raw_u, prov_src in candidates:
        if provider == "doordash" and raw_u and urlsplit(raw_u).hostname not in ("doordash.com", "www.doordash.com"):
            last_rejection = "invalid_doordash_url"
            continue
        canon_u, deriv_tag, rej = normalize_provider_url(
            provider,
            raw_u,
            venue_name=name,
            venue_city=city,
            store_id=store_id,
            allow_derived=allow_derived,
        )
        if not canon_u:
            last_rejection = rej
            continue
        candidate_id = _store_id_from_link(provider, canon_u)
        if expected_id and candidate_id and expected_id != candidate_id:
            last_rejection = f"conflicting_{provider}_store_id"
            continue
        reasons = flags.get(_review_key(provider, canon_u), set())
        if raw_u and raw_u != canon_u:
            reasons = reasons.union(flags.get(_review_key(provider, raw_u), ()))
        if reasons:
            # An exact ID verifies the branch, not whether that listing still exists.
            if "listing_reported_missing" in reasons:
                held_reasons.update(reasons)
                continue
            # Enrichment can replay a held URL from a different file. Only the
            # registry itself can independently identify that store. A Toast
            # slug does not prove a GUID when a street number conflicts.
            trusted = store_id and (
                candidate_id == str(store_id)
                or channel_info.get("discovery_method") == "verified_branch"
                or (channel_info.get("discovered_via") == "marketplace_discovery"
                    and reasons <= {"unverified_search_result", "platform_mention", "historical_label_only"})
            )
            if not (trusted and prov_src.startswith(("registry:", "registry_store_id:"))):
                held_reasons.update(reasons)
                continue
        entry = {
            "channel": provider,
            "url": canon_u,
            "raw_url": raw_u or None,
            "store_id": store_id,
            "url_provenance": f"{prov_src}+{deriv_tag}" if deriv_tag else prov_src,
            "url_derived": deriv_tag is not None,
            "supported_orchestrator": provider in SUPPORTED_DIRECT_CHANNELS or provider in BIG3_SET,
            "is_pos_direct": provider in POS_DIRECT_CHANNELS,
        }
        if reasons:
            entry["review_reasons"] = sorted(reasons)
        if deriv_tag is None:
            best_observed = entry
            break
        if best_derived is None:
            best_derived = entry

    chosen = best_observed or best_derived
    if chosen is not None:
        return chosen
    return {
        "channel": provider,
        "url": None,
        "raw_url": reg_url or None,
        "store_id": store_id,
        "url_provenance": None,
        "url_derived": False,
        "missing_reason": "provider_review_required" if held_reasons else (last_rejection or "no_url_on_disk"),
        "review_reasons": sorted(held_reasons),
        "supported_orchestrator": provider in SUPPORTED_DIRECT_CHANNELS or provider in BIG3_SET,
        "is_pos_direct": provider in POS_DIRECT_CHANNELS,
    }


def _direct_sort_key(ch_entry: dict[str, Any]) -> tuple[int, int, int, int, int, str]:
    ch = ch_entry["channel"]
    has_url = 0 if ch_entry.get("url") else 1
    supported = 0 if ch_entry.get("supported_orchestrator") else 1
    cap_state = (ch_entry.get("capture") or {}).get("status", "not_started")
    has_cap = 0 if cap_state in ("complete", "partial") else 1
    observed = 0 if not ch_entry.get("url_derived") else 1
    pref = DIRECT_PREFERENCE_RANK.get(ch, 999)
    return (supported, has_url, has_cap, observed, pref, ch)


def _big3_sort_key(ch_entry: dict[str, Any]) -> tuple[int, int, str]:
    order = {"doordash": 0, "ubereats": 1, "grubhub": 2}
    has_url = 0 if ch_entry.get("url") else 1
    return (has_url, order.get(ch_entry["channel"], 9), ch_entry["channel"])


def plan_harvest_queue(
    registry_path: Path = DEFAULT_REGISTRY,
    *,
    cohort_path: Path = DEFAULT_COHORT,
    pds_path: Path = DEFAULT_PDS,
    menu_scraping_dir: Path = DEFAULT_MENU_SCRAPING,
    raw_untracked_dir: Path = DEFAULT_RAW_UNTRACKED,
    artifacts_dir: Path = DEFAULT_ARTIFACTS,
    cities: list[str] | None = None,
    direct_providers: list[str] | None = None,
    big3_providers: list[str] | None = None,
    exclude_chains: bool = False,
    only_chains: bool = False,
    only_ready: bool = False,
    exclude_closure_conflicts: bool = False,
    buckets: list[str] | None = None,
    min_big3_count: int | None = None,
    allow_derived_urls: bool = True,
    limit: int | None = None,
) -> dict[str, Any]:
    """Build ranked harvest queue entries and summary stats from the Downriver Master Registry."""
    from prepared_food_reviews import hold_scope, on_hold

    rows = [json.loads(line) for line in registry_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    cohort_idx, cohort_dd_idx = load_cohort_enrichment(cohort_path)
    supp_idx = load_supplement_enrichment(menu_scraping_dir)
    maps_idx = load_maps_fleet_url_enrichment(raw_untracked_dir)
    pds_idx = load_pds_enrichment(pds_path)
    ev_idx = load_artifacts_evidence_enrichment(artifacts_dir)
    captures = scan_existing_captures(menu_scraping_dir)

    city_filter = {norm_text(c) for c in cities} if cities else None
    direct_filter = {c.strip().casefold().replace("-", "_") for c in direct_providers} if direct_providers else None
    big3_filter = {c.strip().casefold() for c in big3_providers} if big3_providers else None
    bucket_filter = {b.strip() for b in buckets} if buckets else None

    planned: list[dict[str, Any]] = []
    for venue in rows:
        if on_hold(venue):
            continue
        tier = str(venue.get("evidence_tier") or "")
        if tier.startswith("tier4"):
            continue
        channels = venue.get("ordering_channels") or {}
        if not isinstance(channels, dict):
            continue

        direct_names = [ch for ch in channels if ch not in BIG3_SET and ch != "merchant_website"]
        big3_names = [ch for ch in channels if ch in BIG3_SET
                      and not on_hold(dict(channels[ch] or {}, provider=ch))]
        if not direct_names or not big3_names:
            continue

        if city_filter and norm_text(venue.get("city")) not in city_filter:
            continue
        if direct_filter and not (set(direct_names) & direct_filter):
            continue
        if big3_filter and not (set(big3_names) & big3_filter):
            continue
        if exclude_chains and venue.get("is_chain"):
            continue
        if only_chains and not venue.get("is_chain"):
            continue
        if exclude_closure_conflicts and venue.get("operating_status") == "active_with_closure_conflict":
            continue

        direct_resolved: list[dict[str, Any]] = []
        for ch in sorted(direct_names):
            if direct_filter and ch not in direct_filter:
                continue
            entry = _pick_best_url_for_channel(
                ch,
                venue=venue,
                channel_info=channels.get(ch) or {},
                cohort_idx=cohort_idx,
                cohort_dd_idx=cohort_dd_idx,
                supp_idx=supp_idx,
                maps_idx=maps_idx,
                pds_idx=pds_idx,
                ev_idx=ev_idx,
                allow_derived=allow_derived_urls,
            )
            entry["capture"] = lookup_capture_status(captures, ch, entry.get("url"), entry.get("store_id"))
            direct_resolved.append(entry)
        direct_resolved.sort(key=_direct_sort_key)

        big3_resolved: list[dict[str, Any]] = []
        for ch in sorted(big3_names):
            if big3_filter and ch not in big3_filter:
                continue
            entry = _pick_best_url_for_channel(
                ch,
                venue=venue,
                channel_info=channels.get(ch) or {},
                cohort_idx=cohort_idx,
                cohort_dd_idx=cohort_dd_idx,
                supp_idx=supp_idx,
                maps_idx=maps_idx,
                pds_idx=pds_idx,
                ev_idx=ev_idx,
                allow_derived=allow_derived_urls,
            )
            entry["capture"] = lookup_capture_status(captures, ch, entry.get("url"), entry.get("store_id"))
            big3_resolved.append(entry)
        big3_resolved.sort(key=_big3_sort_key)

        holds = {e["channel"]: hold_scope(dict(e, provider=e["channel"])) for e in big3_resolved}
        big3_resolved = [e for e in big3_resolved if not holds[e["channel"]]]
        if not big3_resolved or "branch" in holds.values():
            continue
        ready_direct = [d for d in direct_resolved if d["supported_orchestrator"] and d.get("url")]
        supported_direct_any = [d for d in direct_resolved if d["supported_orchestrator"]]
        ready_big3 = [b for b in big3_resolved if b.get("url")]

        direct_has_capture = any(d["capture"]["status"] in ("complete", "partial") for d in ready_direct)
        big3_has_capture = any(b["capture"]["status"] in ("complete", "partial") for b in ready_big3)
        direct_complete = any(d["capture"]["status"] == "complete" for d in ready_direct)
        big3_complete = any(b["capture"]["status"] == "complete" for b in ready_big3)

        if ready_direct and ready_big3:
            if direct_complete and big3_complete:
                bucket = "paired_complete"
            elif direct_has_capture or big3_has_capture:
                bucket = "paired_ready_one_side_captured"
            else:
                bucket = "paired_ready_both_new"
        elif ready_direct and not ready_big3:
            bucket = "needs_big3_url_resolution"
        elif supported_direct_any:
            bucket = "needs_direct_url_resolution"
        else:
            bucket = "unsupported_direct_platform"

        if only_ready and bucket not in ("paired_ready_one_side_captured", "paired_ready_both_new", "paired_complete"):
            continue
        if bucket_filter and bucket not in bucket_filter:
            continue
        if min_big3_count is not None and len(ready_big3) < min_big3_count:
            continue

        primary_direct = direct_resolved[0]
        primary_big3 = big3_resolved[0]

        # Deterministic priority score (higher = schedule earlier)
        bucket_base = {
            "paired_ready_one_side_captured": 1000,
            "paired_ready_both_new": 800,
            "paired_complete": 600,
            "needs_direct_url_resolution": 300,
            "needs_big3_url_resolution": 250,
            "unsupported_direct_platform": 100,
        }[bucket]
        score = bucket_base
        if not venue.get("is_chain"):
            score += 60  # Prioritize local/independent menus for price comparisons
        if primary_direct.get("is_pos_direct"):
            score += 40  # Prefer first-party POS direct ordering over regional aggregators
        if primary_direct.get("url") and not primary_direct.get("url_derived"):
            score += 20  # Observed direct URL already verified on disk
        if any(b["channel"] == "doordash" and b.get("url") for b in big3_resolved):
            score += 15  # DoorDash has full itemPage modifier harvest
        score += 8 * len(ready_big3)  # More Big-3 overlap = richer multi-platform price comparison
        score += 5 * min(3, len(ready_direct))
        if venue.get("operating_status") == "active_with_closure_conflict":
            score -= 50

        google_maps_url = next(
            (sr.get("store_url") for sr in (venue.get("source_records") or []) if sr.get("source") == "google" and sr.get("store_url")),
            None,
        )

        planned.append({
            "canonical_id": venue["canonical_id"],
            "canonical_name": venue["canonical_name"],
            "street_address": venue.get("street_address") or "",
            "city": venue.get("city") or "",
            "state": venue.get("state") or "MI",
            "postal_code": venue.get("postal_code") or "",
            "latitude": venue.get("latitude"),
            "longitude": venue.get("longitude"),
            "is_chain": bool(venue.get("is_chain")),
            "chain_name": venue.get("chain_name"),
            "operating_status": venue.get("operating_status") or "active",
            "closure_conflict": venue.get("operating_status") == "active_with_closure_conflict",
            "readiness_bucket": bucket,
            "priority_score": score,
            "primary_direct_channel": primary_direct["channel"],
            "primary_direct_url": primary_direct.get("url"),
            "primary_direct_provenance": primary_direct.get("url_provenance"),
            "primary_direct_capture_status": primary_direct["capture"]["status"],
            "primary_big3_channel": primary_big3["channel"],
            "primary_big3_url": primary_big3.get("url"),
            "primary_big3_capture_status": primary_big3["capture"]["status"],
            "ready_direct_channels": [d["channel"] for d in ready_direct],
            "ready_big3_channels": [b["channel"] for b in ready_big3],
            "direct_channels": direct_resolved,
            "big3_channels": big3_resolved,
            "websites": venue.get("websites") or [],
            "google_maps_url": google_maps_url,
            "cuisines": venue.get("cuisines") or [],
        })

    planned.sort(
        key=lambda r: (
            -r["priority_score"],
            r["city"].casefold(),
            r["canonical_name"].casefold(),
            r["canonical_id"],
        )
    )
    if limit is not None and limit >= 0:
        planned = planned[:limit]

    for idx, rec in enumerate(planned, 1):
        rec["priority_rank"] = idx

    # Build summary statistics
    buckets = Counter(r["readiness_bucket"] for r in planned)
    cities_all = Counter(r["city"] for r in planned)
    cities_ready = Counter(
        r["city"]
        for r in planned
        if r["readiness_bucket"] in ("paired_ready_one_side_captured", "paired_ready_both_new", "paired_complete")
    )
    direct_all = Counter(d["channel"] for r in planned for d in r["direct_channels"])
    direct_ready = Counter(ch for r in planned for ch in r["ready_direct_channels"])
    direct_observed = Counter(
        d["channel"] for r in planned for d in r["direct_channels"] if d.get("url") and not d.get("url_derived")
    )
    direct_derived = Counter(
        d["channel"] for r in planned for d in r["direct_channels"] if d.get("url") and d.get("url_derived")
    )
    big3_ready = Counter(ch for r in planned for ch in r["ready_big3_channels"])
    provenance_counts = Counter(
        d["url_provenance"]
        for r in planned
        for d in r["direct_channels"]
        if d.get("url_provenance")
    )
    unsupported_counts = Counter(
        d["channel"]
        for r in planned
        if r["readiness_bucket"] == "unsupported_direct_platform"
        for d in r["direct_channels"]
    )
    backlog_providers = Counter(
        d["channel"]
        for r in planned
        if r["readiness_bucket"] == "needs_direct_url_resolution"
        for d in r["direct_channels"]
        if d["supported_orchestrator"] and not d.get("url")
    )

    ready_total = (
        buckets["paired_ready_one_side_captured"]
        + buckets["paired_ready_both_new"]
        + buckets["paired_complete"]
    )
    summary = {
        "generated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "registry_path": str(registry_path.relative_to(ROOT)) if registry_path.is_relative_to(ROOT) else str(registry_path),
        "total_venues": len(planned),
        "ready_paired_venues": ready_total,
        "independent_venues": sum(1 for r in planned if not r["is_chain"]),
        "chain_venues": sum(1 for r in planned if r["is_chain"]),
        "closure_conflict_venues": sum(1 for r in planned if r["closure_conflict"]),
        "readiness_buckets": dict(buckets),
        "cities_total": dict(cities_all.most_common()),
        "cities_ready_paired": dict(cities_ready.most_common()),
        "direct_channels_total": dict(direct_all.most_common()),
        "direct_channels_ready": dict(direct_ready.most_common()),
        "direct_channels_observed_url": dict(direct_observed.most_common()),
        "direct_channels_derived_url": dict(direct_derived.most_common()),
        "big3_channels_ready": dict(big3_ready.most_common()),
        "direct_url_provenance": dict(provenance_counts.most_common()),
        "url_resolution_backlog_by_provider": dict(backlog_providers.most_common()),
        "unsupported_direct_platforms": dict(unsupported_counts.most_common()),
        "filters": {
            "cities": cities,
            "direct_providers": direct_providers,
            "big3_providers": big3_providers,
            "exclude_chains": exclude_chains,
            "only_chains": only_chains,
            "only_ready": only_ready,
            "allow_derived_urls": allow_derived_urls,
            "limit": limit,
        },
    }
    return {"venues": planned, "summary": summary}


# ---------------------------------------------------------------------------
# Output Bundle Writer (Manifest + Orchestrator Inputs)
# ---------------------------------------------------------------------------

def _md_cell(text: str | None) -> str:
    return (text or "").replace("|", "-").replace("\n", " ").strip()


def _valid_coords(lat: Any, lon: Any) -> bool:
    return (
        isinstance(lat, (int, float))
        and isinstance(lon, (int, float))
        and math.isfinite(lat)
        and math.isfinite(lon)
        and -90.0 <= float(lat) <= 90.0
        and -180.0 <= float(lon) <= 180.0
    )


def write_queue_bundle(plan: dict[str, Any], output_dir: Path) -> dict[str, Any]:
    """Write manifests, summary reports, backlog, and native orchestrator input files."""
    venues: list[dict[str, Any]] = plan["venues"]
    summary: dict[str, Any] = dict(plan["summary"])

    output_dir.mkdir(parents=True, exist_ok=True)
    orch_dir = output_dir / "orchestrator-inputs"
    orch_dir.mkdir(parents=True, exist_ok=True)
    targets_dir = orch_dir / "provider-targets"
    targets_dir.mkdir(parents=True, exist_ok=True)
    sources_dir = orch_dir / "sources"
    sources_dir.mkdir(parents=True, exist_ok=True)

    # 1. queue-manifest.jsonl
    manifest_jsonl = output_dir / "queue-manifest.jsonl"
    manifest_jsonl.write_text(
        "".join(json.dumps(v, ensure_ascii=False) + "\n" for v in venues),
        encoding="utf-8",
    )

    # 2. queue-manifest.csv
    manifest_csv = output_dir / "queue-manifest.csv"
    csv_fields = [
        "priority_rank",
        "readiness_bucket",
        "priority_score",
        "canonical_id",
        "canonical_name",
        "city",
        "street_address",
        "postal_code",
        "is_chain",
        "closure_conflict",
        "primary_direct_channel",
        "primary_direct_url",
        "primary_direct_provenance",
        "primary_direct_capture_status",
        "primary_big3_channel",
        "primary_big3_url",
        "primary_big3_capture_status",
        "ready_direct_channels",
        "ready_big3_channels",
    ]
    with manifest_csv.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=csv_fields)
        writer.writeheader()
        for v in venues:
            row = {k: v.get(k) for k in csv_fields}
            row["ready_direct_channels"] = ",".join(v["ready_direct_channels"])
            row["ready_big3_channels"] = ",".join(v["ready_big3_channels"])
            writer.writerow(row)

    # 3. url-resolution-backlog.jsonl
    backlog_rows = []
    for v in venues:
        if v["readiness_bucket"] in ("needs_direct_url_resolution", "needs_big3_url_resolution"):
            backlog_rows.append({
                "priority_rank": v["priority_rank"],
                "readiness_bucket": v["readiness_bucket"],
                "canonical_id": v["canonical_id"],
                "canonical_name": v["canonical_name"],
                "city": v["city"],
                "street_address": v["street_address"],
                "is_chain": v["is_chain"],
                "missing_direct_providers": [
                    d["channel"] for d in v["direct_channels"] if d["supported_orchestrator"] and not d.get("url")
                ],
                "missing_big3_providers": [b["channel"] for b in v["big3_channels"] if not b.get("url")],
                "websites": v["websites"],
                "google_maps_url": v["google_maps_url"],
            })
    backlog_path = output_dir / "url-resolution-backlog.jsonl"
    backlog_path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in backlog_rows),
        encoding="utf-8",
    )

    # Pre-check Square host collisions so the venue whose city matches the subdomain wins (e.g. southgate > detroit)
    def _ds_identity(ch: str, url: str) -> tuple[str, str]:
        sp = urlsplit(url)
        if ch == "square":
            q = dict(parse_qsl(sp.query))
            loc = q.get("location_id") or q.get("location") or ""
            return (ch, f"{(sp.hostname or '').casefold()}|{loc.casefold()}")
        return (ch, url.rstrip("/").casefold())

    square_best_venue_by_key: dict[tuple[str, str], str] = {}
    for v in venues:
        city_slug = slugify(v["city"])
        for d in v["direct_channels"]:
            if d["channel"] != "square" or not d.get("url"):
                continue
            dk = _ds_identity("square", d["url"])
            host = (urlsplit(d["url"]).hostname or "").casefold()
            if dk not in square_best_venue_by_key:
                square_best_venue_by_key[dk] = v["canonical_id"]
            elif city_slug and city_slug in host:
                square_best_venue_by_key[dk] = v["canonical_id"]

    # 4. orchestrator-inputs/cohort-restaurants.md (for --restaurants: DoorDash + primary supported direct channel)
    # Deduplicate DoorDash store_ids and provider keys so strict parsers (e.g. Clover, Square) never see conflicts.
    cohort_lines = [
        "# Downriver Direct-Ordering + Big-3 Harvest Queue Cohort",
        "",
        "Generated automatically by `external-data/scripts/plan_downriver_harvest_queue.py` from `downriver-master-registry.jsonl`.",
        "Every row carries a verified/normalized DoorDash storefront URL and primary direct-ordering URL.",
        "",
        "| # | Restaurant | City | DoorDash | First-party ordering provider | Direct ordering URL |",
        "| ---: | --- | --- | --- | --- | --- |",
    ]
    seen_dd_ids: set[str] = set()
    seen_direct_keys: set[tuple[str, str]] = set()
    cohort_row_count = 0
    cohort_direct_counts: Counter[str] = Counter()
    for v in venues:
        if v["readiness_bucket"] not in ("paired_ready_one_side_captured", "paired_ready_both_new", "paired_complete"):
            continue
        dd_entry = next((b for b in v["big3_channels"] if b["channel"] == "doordash" and b.get("url")), None)
        if not dd_entry:
            continue
        dd_sid = extract_doordash_store_id(dd_entry["url"])
        if not dd_sid or dd_sid in seen_dd_ids:
            continue
        ready_directs = [d for d in v["direct_channels"] if d["supported_orchestrator"] and d.get("url")]
        chosen_direct = None
        for d in ready_directs:
            dkey = _ds_identity(d["channel"], d["url"])
            if d["channel"] == "square" and square_best_venue_by_key.get(dkey) != v["canonical_id"]:
                continue
            if d["channel"] == "clover":
                ident = extract_clover_identity(d["url"])
                if ident:
                    dkey = ("clover", f"{ident[0]}:{ident[1]}".casefold())
            elif d["channel"] == "toast":
                dkey = ("toast", f"{slugify(v['canonical_name'])}:{slugify(v['city'])}")
            if dkey not in seen_direct_keys:
                chosen_direct = d
                seen_direct_keys.add(dkey)
                break
        if chosen_direct is None:
            continue
        seen_dd_ids.add(dd_sid)
        cohort_row_count += 1
        cohort_direct_counts[chosen_direct["channel"]] += 1
        label = COHORT_LABEL_BY_PROVIDER.get(chosen_direct["channel"], chosen_direct["channel"])
        cohort_lines.append(
            f"| {cohort_row_count} | {_md_cell(v['canonical_name'])} | {_md_cell(v['city'])} | "
            f"{dd_entry['url']} | {label} | {chosen_direct['url']} |"
        )
    cohort_md_path = orch_dir / "cohort-restaurants.md"
    cohort_md_path.write_text("\n".join(cohort_lines) + "\n", encoding="utf-8")

    # 5. orchestrator-inputs/discovery-state.jsonl (for all --<provider>-discovery-state flags)
    ds_rows: list[dict[str, Any]] = []
    seen_ds_keys: set[tuple[str, str]] = set()
    for v in venues:
        dd_url = next((b["url"] for b in v["big3_channels"] if b["channel"] == "doordash" and b.get("url")), "")
        for d in v["direct_channels"]:
            if not d["supported_orchestrator"] or not d.get("url"):
                continue
            ch = d["channel"]
            if ch not in DISCOVERY_STATE_PROVIDERS:
                continue
            ds_key = _ds_identity(ch, d["url"])
            if ch == "square" and square_best_venue_by_key.get(ds_key) != v["canonical_id"]:
                continue
            if ds_key in seen_ds_keys:
                continue
            seen_ds_keys.add(ds_key)
            ds_rows.append({
                "canonical_id": v["canonical_id"],
                "name": v["canonical_name"],
                "city": v["city"],
                "street": v["street_address"],
                "postal_code": v["postal_code"],
                "result": "pickup_chooser",
                "pos": COHORT_LABEL_BY_PROVIDER.get(ch, ch),
                "pos_identified": True,
                "pos_url": d["url"],
                "ordering_url": d["url"],
                "doordash": bool(dd_url),
                "doordash_url": dd_url,
                "url_provenance": d.get("url_provenance"),
            })
    ds_jsonl_path = orch_dir / "discovery-state.jsonl"
    ds_jsonl_path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ds_rows),
        encoding="utf-8",
    )

    # 6. orchestrator-inputs/provider-targets/<provider>-targets.json (for --<provider>-targets)
    manifest_targets_by_provider: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_manifest_url: dict[str, set[str]] = defaultdict(set)
    for v in venues:
        for d in v["direct_channels"]:
            ch = d["channel"]
            if ch not in MANIFEST_TARGET_PROVIDERS or not d.get("url"):
                continue
            u_norm = d["url"].casefold()
            if u_norm in seen_manifest_url[ch]:
                continue
            seen_manifest_url[ch].add(u_norm)
            manifest_targets_by_provider[ch].append({
                "canonical_id": v["canonical_id"],
                "name": v["canonical_name"],
                "city": v["city"],
                "street": v["street_address"],
                "postal_code": v["postal_code"],
                "url": d["url"],
                "ordering_url": d["url"],
                "pos_url": d["url"],
                "pos": ch,
                "result": "pickup_chooser",
                "url_provenance": d.get("url_provenance"),
            })
    manifest_file_counts: dict[str, int] = {}
    for stale in targets_dir.glob("*-targets.json"):
        stale.unlink(missing_ok=True)
    for ch, targets in sorted(manifest_targets_by_provider.items()):
        out_p = targets_dir / f"{ch}-targets.json"
        out_p.write_text(
            json.dumps({"schema_version": 1, "provider": ch, "targets": targets}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        manifest_file_counts[ch] = len(targets)

    # 7. orchestrator-inputs/sources/<slug>/sources.json (for --ubereats-sources-root & --grubhub-sources-root)
    # Remove stale subdirectories so re-running with different filters stays clean!
    for child in list(sources_dir.iterdir()):
        if child.is_dir():
            sfile = child / "sources.json"
            if sfile.exists():
                sfile.unlink()
            try:
                child.rmdir()
            except OSError:
                pass

    seen_ue_ids: set[str] = set()
    seen_gh_ids: set[str] = set()
    used_slugs: set[str] = set()
    sources_written = 0
    ue_targets_written = 0
    gh_targets_written = 0
    for v in venues:
        if v["readiness_bucket"] not in ("paired_ready_one_side_captured", "paired_ready_both_new", "paired_complete"):
            continue
        if not _valid_coords(v.get("latitude"), v.get("longitude")):
            continue
        platforms: dict[str, dict[str, Any]] = {}
        ue_entry = next((b for b in v["big3_channels"] if b["channel"] == "ubereats" and b.get("url")), None)
        if ue_entry:
            ue_sid = extract_ubereats_store_id(ue_entry["url"])
            if ue_sid and ue_sid not in seen_ue_ids:
                seen_ue_ids.add(ue_sid)
                platforms["ubereats"] = {
                    "url": ue_entry["url"],
                    "found_via": ue_entry.get("url_provenance") or "master_registry",
                }
                ue_targets_written += 1
        gh_entry = next((b for b in v["big3_channels"] if b["channel"] == "grubhub" and b.get("url")), None)
        if gh_entry:
            gh_sid = extract_grubhub_store_id(gh_entry["url"])
            if gh_sid and gh_sid not in seen_gh_ids:
                seen_gh_ids.add(gh_sid)
                platforms["grubhub"] = {
                    "url": gh_entry["url"],
                    "found_via": gh_entry.get("url_provenance") or "master_registry",
                }
                gh_targets_written += 1
        if not platforms:
            continue

        base_slug = slugify(f"{v['canonical_name']}_{v['city']}", sep="_")
        slug = base_slug
        if slug in used_slugs:
            suffix = v["canonical_id"].split("-")[-1][:6]
            slug = f"{base_slug}_{suffix}"
        used_slugs.add(slug)

        addr_parts = [p for p in (v["street_address"], v["city"], f"{v['state']} {v['postal_code']}".strip()) if p]
        source_doc = {
            "restaurant": {
                "canonical_id": v["canonical_id"],
                "name": v["canonical_name"],
                "slug": slug,
                "city": v["city"],
                "address": ", ".join(addr_parts),
                "latitude": float(v["latitude"]),
                "longitude": float(v["longitude"]),
                "timezone": "America/Detroit",
                "coordinate_provenance": "downriver-master-registry.jsonl",
            },
            "platforms": platforms,
        }
        vdir = sources_dir / slug
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "sources.json").write_text(json.dumps(source_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        sources_written += 1

    # Augment summary with emitted orchestrator-input counts
    summary["orchestrator_inputs"] = {
        "cohort_restaurants_md_rows": cohort_row_count,
        "cohort_direct_provider_breakdown": dict(cohort_direct_counts.most_common()),
        "discovery_state_jsonl_rows": len(ds_rows),
        "provider_target_manifests": manifest_file_counts,
        "sources_json_venues": sources_written,
        "ubereats_targets": ue_targets_written,
        "grubhub_targets": gh_targets_written,
        "url_resolution_backlog_venues": len(backlog_rows),
    }

    # 8. summary.json & summary.md
    summary_json_path = output_dir / "summary.json"
    summary_json_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    rel_out = str(output_dir.relative_to(ROOT)) if output_dir.is_relative_to(ROOT) else str(output_dir)
    md_lines = _render_summary_markdown(summary, venues, rel_out)
    summary_md_path = output_dir / "summary.md"
    summary_md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    return {
        "output_dir": str(output_dir),
        "manifest_jsonl": str(manifest_jsonl),
        "manifest_csv": str(manifest_csv),
        "summary_json": str(summary_json_path),
        "summary_md": str(summary_md_path),
        "backlog_jsonl": str(backlog_path),
        "cohort_md": str(cohort_md_path),
        "discovery_state_jsonl": str(ds_jsonl_path),
        "provider_targets_dir": str(targets_dir),
        "sources_dir": str(sources_dir),
        "summary": summary,
    }


def _render_summary_markdown(summary: dict[str, Any], venues: list[dict[str, Any]], rel_out: str) -> list[str]:
    oi = summary["orchestrator_inputs"]
    lines = [
        "# Downriver Direct-Ordering + Big-3 Harvest Queue Plan",
        "",
        f"- Generated: `{summary['generated_at']}`",
        f"- Source registry: `{summary['registry_path']}`",
        f"- Total matched venues: **{summary['total_venues']}** "
        f"(independent: **{summary['independent_venues']}**, chains: **{summary['chain_venues']}**, "
        f"closure conflicts: **{summary['closure_conflict_venues']}**)",
        f"- **Ready to harvest paired (supported direct URL + Big-3 URL): {summary['ready_paired_venues']}**",
        "",
        "## Readiness Buckets",
        "",
        "| Bucket | Venues | Meaning |",
        "| --- | ---: | --- |",
    ]
    bucket_desc = {
        "paired_ready_one_side_captured": "Quick wins: one side already captured/partial on disk, counterpart URL ready",
        "paired_ready_both_new": "Both a contract-valid direct-ordering URL and a Big-3 URL are ready to schedule",
        "paired_complete": "Both direct and Big-3 captures already complete on disk",
        "needs_direct_url_resolution": "Supported direct platform observed (e.g. Google Maps chooser), needs storefront URL",
        "needs_big3_url_resolution": "Direct URL ready, missing Big-3 storefront URL",
        "unsupported_direct_platform": "Long-tail direct platform without a built-in orchestrator yet",
    }
    for bname in (
        "paired_ready_one_side_captured",
        "paired_ready_both_new",
        "paired_complete",
        "needs_direct_url_resolution",
        "needs_big3_url_resolution",
        "unsupported_direct_platform",
    ):
        cnt = summary["readiness_buckets"].get(bname, 0)
        lines.append(f"| `{bname}` | {cnt} | {bucket_desc[bname]} |")

    lines.extend([
        "",
        "## Top Cities (Total vs Ready Paired)",
        "",
        "| City | Total | Ready Paired |",
        "| --- | ---: | ---: |",
    ])
    for city, tot in list(summary["cities_total"].items())[:15]:
        rdy = summary["cities_ready_paired"].get(city, 0)
        lines.append(f"| {city} | {tot} | {rdy} |")

    lines.extend([
        "",
        "## Direct-Ordering Channels (Ready URLs: Observed vs Derived)",
        "",
        "| Direct Channel | Total Venues | Ready URLs | Observed URLs | Derived URLs |",
        "| --- | ---: | ---: | ---: | ---: |",
    ])
    for ch, tot in list(summary["direct_channels_total"].items())[:22]:
        rdy = summary["direct_channels_ready"].get(ch, 0)
        obs = summary["direct_channels_observed_url"].get(ch, 0)
        der = summary["direct_channels_derived_url"].get(ch, 0)
        lines.append(f"| `{ch}` | {tot} | {rdy} | {obs} | {der} |")

    lines.extend([
        "",
        "## Quick-Win Venues (One Side Already Captured / Partial)",
        "",
        "| Rank | Restaurant | City | Direct Channel | Direct Status | Big-3 Channel | Big-3 Status |",
        "| ---: | --- | --- | --- | --- | --- | --- |",
    ])
    quick_wins = [v for v in venues if v["readiness_bucket"] == "paired_ready_one_side_captured"]
    for v in quick_wins[:25]:
        lines.append(
            f"| {v['priority_rank']} | {_md_cell(v['canonical_name'])} | {_md_cell(v['city'])} | "
            f"`{v['primary_direct_channel']}` | `{v['primary_direct_capture_status']}` | "
            f"`{v['primary_big3_channel']}` | `{v['primary_big3_capture_status']}` |"
        )
    if not quick_wins:
        lines.append("| — | *(none in current filter)* | — | — | — | — | — |")

    lines.extend([
        "",
        "## Emitted Orchestrator Inputs",
        "",
        f"- `orchestrator-inputs/cohort-restaurants.md`: **{oi['cohort_restaurants_md_rows']}** DoorDash + direct rows",
        f"- `orchestrator-inputs/discovery-state.jsonl`: **{oi['discovery_state_jsonl_rows']}** direct targets for `--<provider>-discovery-state`",
        f"- `orchestrator-inputs/provider-targets/`: `{oi['provider_target_manifests']}`",
        f"- `orchestrator-inputs/sources/*/sources.json`: **{oi['sources_json_venues']}** venues "
        f"(Uber Eats: **{oi['ubereats_targets']}**, Grubhub: **{oi['grubhub_targets']}**)",
        f"- `url-resolution-backlog.jsonl`: **{oi['url_resolution_backlog_venues']}** venues needing URL resolution",
        "",
        "## Example Dry-Run Commands (`orchestrate_menu_harvests.py`)",
        "",
        "Dry-run is the default (never navigates without `--run` + verified datacenter proxy routes):",
        "",
        "```bash",
        "# Dry-run DoorDash + Toast + Clover + Uber Eats + Grubhub from this queue:",
        "python3 external-data/scripts/orchestrate_menu_harvests.py \\",
        "  --providers doordash toast clover ubereats grubhub \\",
        f"  --restaurants {rel_out}/orchestrator-inputs/cohort-restaurants.md \\",
        f"  --ubereats-sources-root {rel_out}/orchestrator-inputs/sources \\",
        f"  --grubhub-sources-root {rel_out}/orchestrator-inputs/sources \\",
        "  --mean-per-section 1.9 --average-concurrency 1.0 --once",
        "",
        "# Build a smaller city pilot queue (e.g. Southgate + Wyandotte, independents only):",
        "python3 external-data/scripts/plan_downriver_harvest_queue.py \\",
        "  --cities Southgate Wyandotte --exclude-chains --only-ready \\",
        "  --output-dir external-data/derived-untracked/harvest-queues/pilot-southgate-wyandotte-indies",
        "```",
    ])
    return lines


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY, help="Path to downriver-master-registry.jsonl")
    p.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR, help="Output directory for queue bundle")
    p.add_argument("--cohort", type=Path, default=DEFAULT_COHORT, help="Verified comparison cohort Markdown table")
    p.add_argument("--pds", type=Path, default=DEFAULT_PDS, help="provider-discovery-state.jsonl")
    p.add_argument("--menu-scraping-dir", type=Path, default=DEFAULT_MENU_SCRAPING)
    p.add_argument("--raw-untracked-dir", type=Path, default=DEFAULT_RAW_UNTRACKED)
    p.add_argument("--artifacts-dir", type=Path, default=DEFAULT_ARTIFACTS)
    p.add_argument("--cities", nargs="+", help="Optional city filter (case-insensitive)")
    p.add_argument("--direct-providers", nargs="+", help="Optional direct-ordering provider filter (e.g. toast clover square)")
    p.add_argument("--big3-providers", nargs="+", choices=BIG3_CHANNELS, help="Optional Big-3 marketplace filter")
    p.add_argument("--exclude-chains", action="store_true", help="Exclude chain venues (local/independent venues only)")
    p.add_argument("--only-chains", action="store_true", help="Include chain venues only")
    p.add_argument("--only-ready", action="store_true", help="Keep only paired venues with both direct + Big-3 URLs ready")
    p.add_argument("--exclude-closure-conflicts", action="store_true", help="Exclude venues flagged active_with_closure_conflict")
    p.add_argument("--buckets", nargs="+", help="Restrict output to specific readiness buckets (e.g. paired_ready_one_side_captured)")
    p.add_argument("--min-big3-count", type=int, default=None, help="Require at least N ready Big-3 marketplace URLs (e.g. 3 for all of DD+UE+GH)")
    p.add_argument(
        "--observed-urls-only",
        action="store_true",
        help="Disable deterministic URL derivation (toast.app -> order.toasttab.com, activemenus /order/ -> /glue/express/)",
    )
    p.add_argument("--limit", type=int, help="Cap emitted queue to top N ranked venues")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.exclude_chains and args.only_chains:
        raise SystemExit("Cannot combine --exclude-chains and --only-chains")
    plan = plan_harvest_queue(
        args.registry,
        cohort_path=args.cohort,
        pds_path=args.pds,
        menu_scraping_dir=args.menu_scraping_dir,
        raw_untracked_dir=args.raw_untracked_dir,
        artifacts_dir=args.artifacts_dir,
        cities=args.cities,
        direct_providers=args.direct_providers,
        big3_providers=args.big3_providers,
        exclude_chains=args.exclude_chains,
        only_chains=args.only_chains,
        only_ready=args.only_ready,
        exclude_closure_conflicts=args.exclude_closure_conflicts,
        buckets=args.buckets,
        min_big3_count=args.min_big3_count,
        allow_derived_urls=not args.observed_urls_only,
        limit=args.limit,
    )
    written = write_queue_bundle(plan, args.output_dir)
    s = written["summary"]
    oi = s["orchestrator_inputs"]
    print(
        f"Planned {s['total_venues']} venues -> {written['output_dir']}\n"
        f"  Ready paired: {s['ready_paired_venues']} "
        f"(quick-wins one-side-captured={s['readiness_buckets'].get('paired_ready_one_side_captured', 0)}, "
        f"both-new={s['readiness_buckets'].get('paired_ready_both_new', 0)}, "
        f"complete={s['readiness_buckets'].get('paired_complete', 0)})\n"
        f"  Backlog: needs_direct_url={s['readiness_buckets'].get('needs_direct_url_resolution', 0)}, "
        f"needs_big3_url={s['readiness_buckets'].get('needs_big3_url_resolution', 0)}, "
        f"unsupported_direct={s['readiness_buckets'].get('unsupported_direct_platform', 0)}\n"
        f"  Orchestrator inputs: cohort-restaurants.md={oi['cohort_restaurants_md_rows']} rows, "
        f"discovery-state.jsonl={oi['discovery_state_jsonl_rows']} rows, "
        f"sources.json={oi['sources_json_venues']} venues (UE={oi['ubereats_targets']}, GH={oi['grubhub_targets']}), "
        f"provider-targets={oi['provider_target_manifests']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
