"""Load and normalize all 4 spatial catalogs + 11 marketplace platforms into SourceRecords."""
from __future__ import annotations

from collections import defaultdict
import csv
import json
from pathlib import Path
import re
from typing import Any

from branch_probability_data import (
    CHAINS as DEFAULT_CHAINS_DIR,
    SOURCE_FILES,
    chain_aliases,
    page_key,
)
from compare_overture_osm import ROOT, normalized, valid_phones
from marketplace_discovery.models import is_hybrid_food_counter_candidate
from restaurant_discovery_eligibility import canadian_address

from .closures import (
    classify_foursquare_closure,
    classify_google_closure,
    classify_marketplace_closure,
    classify_osm_closure,
    classify_overture_closure,
)
from .models import SourceRecord, in_downriver_bbox, is_ontario_border_city


DEFAULT_PATHS: dict[str, Path] = {
    "google": SOURCE_FILES["google"],
    "google_maps_cleaned": ROOT / "external-data/derived-untracked/ordering-provider-comparison/maps-cleaned.jsonl",
    "google_fleet_results": ROOT / "external-data/raw-untracked/google-maps-provider-discovery/results",
    "overture_food": SOURCE_FILES["overture"],
    "overture_restaurants": ROOT / "external-data/derived/downriver-overture-restaurants.jsonl",
    "osm_comparison": SOURCE_FILES["osm"],
    "osm_restaurants": ROOT / "external-data/derived/downriver-restaurants.jsonl",
    "foursquare": SOURCE_FILES["foursquare"],
    "marketplace_dir": ROOT / "external-data/derived-untracked/marketplace-discovery",
    "chains_dir": DEFAULT_CHAINS_DIR,
    "branch_model": ROOT / "artifacts/restaurant-branch-probabilities/model.json",
}

MAPS_PROVIDER_CANONICAL: dict[str, str] = {
    "doordash": "doordash",
    "caviar": "doordash",
    "uber eats": "ubereats",
    "ubereats": "ubereats",
    "grubhub": "grubhub",
    "seamless": "grubhub",
    "toast": "toast",
    "clover": "clover",
    "activemenus": "activemenus",
    "fivestar": "activemenus",
    "five star": "activemenus",
    "takeoutstar": "activemenus",
    "square": "square",
    "slice": "slice",
    "beyondmenu": "beyondmenu",
    "beyond menu": "beyondmenu",
    "hungerrush": "hungerrush",
    "spoton": "spoton",
    "menufy": "menufy",
    "cash app": "cashapp",
    "cashapp": "cashapp",
    "skytab": "skytab",
    "chownow": "chownow",
    "eatstreet": "eatstreet",
    "paytronix": "paytronix",
    "appfront": "appfront",
    "fromtherestaurant": "fromtherestaurant",
    "allset": "allset",
    "mealkeyway": "mealkeyway",
    "blizzfull": "blizzfull",
    "ezordernow": "ezordernow",
    "olo": "olo",
    "heartland restaurant": "heartland",
    "heartland": "heartland",
    "go halal food": "gohalalfood",
    "gohalalfood": "gohalalfood",
    "owner": "owner",
    "dinevate": "dinevate",
    "kwickpos": "kwickpos",
    "priority commerce": "priority_commerce",
    "rezku": "rezku",
}


def canonical_provider_slug(label: str) -> str:
    low = (label or "").strip().lower()
    if low in MAPS_PROVIDER_CANONICAL:
        return MAPS_PROVIDER_CANONICAL[low]
    return re.sub(r"[^a-z0-9]+", "_", low).strip("_")


# Known Downriver / Metro Detroit locality suffixes that marketplaces append to store names
_TRAILING_CITY_SUFFIX_RE = re.compile(
    r"\s*(?:\(|-|,)\s*(?:dearborn(?:\s+heights|\s+hts\.?)?|southgate|taylor|wyandotte|lincoln\s+park|"
    r"allen\s+park|melvindale|riverview|trenton|woodhaven|flat\s+rock|rockwood|gibraltar|grosse\s+ile|"
    r"romulus|wayne|westland|garden\s+city|inkster|canton|belleville|detroit|ecorse|river\s+rouge|"
    r"brownstown(?:\s+(?:charter\s+)?(?:twp|township))?|huron(?:\s+township)?|van\s+buren|"
    r"downriver|metro\s+detroit|mi)\s*\)?\s*$",
    re.I,
)
_TRAILING_BRACKET_META_RE = re.compile(r"\s*\[(?:parent|pickup|delivery|virtual|ghost)[^\]]*\]\s*$", re.I)
_TRAILING_DASH_ADDR_RE = re.compile(r"^(.*?)\s+[-–]\s+(\d+[A-Za-z]?\s+[A-Za-z0-9 .#-]{3,50})\s*$")
_TRAILING_PAREN_ADDR_RE = re.compile(r"^(.*?)\s*\((\d+[A-Za-z]?\s+[A-Za-z0-9 .#-]{3,70})\)\s*$")
_TRAILING_NON_LATIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9 '&.,/’\-()]{2,}?)\s+[^\x00-\x7F]{2,}.*$")


def clean_marketplace_name_and_street(raw_name: str, existing_street: str = "") -> tuple[str, str]:
    """Strip marketplace-appended address, city, bracket, or non-Latin subtitle decorators.

    When an embedded street address (e.g. ``(2821 Fort St)`` or ``- 251 Inkster Rd``) is
    found and ``existing_street`` is blank, returns it as the extracted street address.
    """
    name = (raw_name or "").strip()
    street = (existing_street or "").strip()
    if not name:
        return "", street

    # 1. Strip trailing "[Parent]" / "[Pickup]" metadata tags
    name = _TRAILING_BRACKET_META_RE.sub("", name).strip()

    # 2. Strip trailing non-Latin translation when a full Latin name precedes it
    m_nl = _TRAILING_NON_LATIN_RE.match(name)
    if m_nl and len(m_nl.group(1).strip()) >= 3:
        name = m_nl.group(1).strip()

    # 3. Extract embedded street address in parentheses or after " - "
    m_pa = _TRAILING_PAREN_ADDR_RE.match(name)
    if m_pa and len(m_pa.group(1).strip()) >= 2:
        name = m_pa.group(1).strip()
        if not street:
            street = m_pa.group(2).strip()
    else:
        m_da = _TRAILING_DASH_ADDR_RE.match(name)
        if m_da and len(m_da.group(1).strip()) >= 2:
            name = m_da.group(1).strip()
            if not street:
                street = m_da.group(2).strip()

    # 4. Strip trailing Downriver municipality suffix ("Al-Ameer Restaurant (Dearborn Heights)", "Las Cazuelas - Melvindale")
    cleaned = _TRAILING_CITY_SUFFIX_RE.sub("", name).strip(" -–,")
    if len(cleaned) >= 3:
        name = cleaned

    return name, street
def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def _extract_city_and_zip_from_us_address(addr: str) -> tuple[str, str, str]:
    """Return ``(street_line, city, postal_code)`` from a US comma-separated address."""
    raw = (addr or "").strip()
    if not raw:
        return "", "", ""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    street = parts[0] if parts else raw
    city = ""
    postal = ""
    for i, part in enumerate(parts):
        m = re.match(r"^(?:MI|Michigan)\s*(\d{5})?(?:-\d{4})?\b", part, re.I)
        if m:
            if m.group(1):
                postal = m.group(1)
            if i >= 2:
                city = parts[i - 1]
            elif i == 1 and not re.match(r"^\d", parts[0]):
                city = parts[0]
            break
    if not postal:
        mz = re.search(r"\b(48\d{3})\b", raw)
        if mz:
            postal = mz.group(1)
    return street, city, postal


def _load_google_fleet_receipts(results_dir: Path) -> dict[str, dict[str, Any]]:
    """Load Maps provider-discovery fleet receipts keyed by Google Maps listing_id."""
    by_id: dict[str, dict[str, Any]] = {}
    if not results_dir.exists():
        return by_id
    for p in results_dir.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        lid = str((data.get("listing") or {}).get("id") or "")
        if not lid:
            continue
        rec = data.get("record") or {}
        urls_by_provider: dict[str, str] = {}
        if rec.get("doordash_url"):
            urls_by_provider["doordash"] = str(rec["doordash_url"])
        if rec.get("pos") and rec.get("pos_url"):
            urls_by_provider[canonical_provider_slug(str(rec["pos"]))] = str(rec["pos_url"])
        for label, sources in (rec.get("provider_sources") or {}).items():
            slug = canonical_provider_slug(str(label))
            if slug in urls_by_provider:
                continue
            if isinstance(sources, list):
                for s in sources:
                    if not isinstance(s, dict):
                        continue
                    u = s.get("target_url") or s.get("link_url") or s.get("url")
                    if u and str(u).startswith("http"):
                        urls_by_provider[slug] = str(u)
                        break
        by_id[lid] = {
            "result": str(rec.get("result") or ""),
            "urls_by_provider": urls_by_provider,
            "pos": str(rec.get("pos") or ""),
            "pos_url": str(rec.get("pos_url") or ""),
            "receipt_file": p.name,
        }
    return by_id


def load_google_records(paths: dict[str, Path] = DEFAULT_PATHS) -> list[SourceRecord]:
    """Load Google Maps sweep catalog enriched with Maps fleet receipts and maps-cleaned providers."""
    fleet_by_id = _load_google_fleet_receipts(paths["google_fleet_results"])
    cleaned_by_id: dict[str, dict[str, Any]] = {}
    for row in _load_jsonl(paths["google_maps_cleaned"]):
        lid = str(row.get("listing_id") or "")
        if lid:
            cleaned_by_id[lid] = row

    records: list[SourceRecord] = []
    for row in _load_jsonl(paths["google"]):
        lid = str(row.get("listing_id") or "")
        pt = row.get("point")
        if not lid or not isinstance(pt, list) or len(pt) != 2:
            continue
        lat, lon = float(pt[0]), float(pt[1])
        addr = str(row.get("address") or row.get("sidebar_address") or "")
        if "canada" in addr.casefold() or not in_downriver_bbox(lat, lon):
            continue
        street, city, postal = _extract_city_and_zip_from_us_address(addr)
        if canadian_address(city=city) or is_ontario_border_city(city):
            continue

        fleet = fleet_by_id.get(lid) or {}
        cleaned = cleaned_by_id.get(lid) or {}
        fleet_result = fleet.get("result") or cleaned.get("outcome") or None
        closure_status, closure_signals = classify_google_closure(fleet_result=fleet_result)

        # Build confirmed Maps-fleet provider map (capturing Clover, Square, SpotOn, etc.)
        fleet_providers: dict[str, dict[str, Any]] = {}
        urls_by_p = fleet.get("urls_by_provider") or {}
        for label in cleaned.get("providers") or []:
            slug = canonical_provider_slug(str(label))
            if not slug:
                continue
            fleet_providers[slug] = {
                "provider_label": str(label),
                "url": urls_by_p.get(slug) or None,
                "source": "maps_provider_fleet",
            }
        # Capture restaurant's own website ordering if present in other_channels and non-empty
        for ch in cleaned.get("other_channels") or []:
            ch_s = str(ch).strip()
            if ch_s and "." in ch_s and "merchant_website" not in fleet_providers:
                fleet_providers["merchant_website"] = {
                    "provider_label": ch_s,
                    "url": f"https://{ch_s}" if not ch_s.startswith("http") else ch_s,
                    "source": "maps_provider_fleet",
                }

        cats = tuple(str(c) for c in (row.get("categories") or []) if c)
        website = str(row.get("website") or "").strip()
        records.append(
            SourceRecord(
                key=f"google:{lid}",
                source="google",
                source_kind="spatial",
                source_id=lid,
                name=str(row.get("name") or "").strip(),
                street=street,
                city=city,
                state="MI",
                postal_code=postal,
                lat=lat,
                lon=lon,
                phones=frozenset(valid_phones([row.get("phone")])),
                pages=frozenset(filter(None, [page_key(website)])),
                store_url=str(row.get("url") or ""),
                categories=cats,
                is_food=True,
                closure_status=closure_status,
                closure_signals=tuple(closure_signals),
                rating=float(row["rating"]) if row.get("rating") is not None else None,
                review_count=int(row["review_count"]) if row.get("review_count") is not None else None,
                maps_fleet_providers=fleet_providers,
                extra={
                    "primary_category": row.get("primary_category"),
                    "website": website or None,
                    "fleet_outcome": fleet_result,
                },
            )
        )
    return records


def load_overture_records(paths: dict[str, Path] = DEFAULT_PATHS) -> list[SourceRecord]:
    """Load Overture Downriver food places (marking restaurant subset & Foursquare upstream lineage)."""
    rest_ids = {str(r.get("id") or "") for r in _load_jsonl(paths["overture_restaurants"]) if r.get("id")}
    records: list[SourceRecord] = []
    for row in _load_jsonl(paths["overture_food"]):
        oid = str(row.get("id") or "")
        props = row.get("properties") or {}
        geom = row.get("geometry") or {}
        coords = geom.get("coordinates")
        if not oid or not isinstance(coords, list) or len(coords) != 2:
            continue
        lon, lat = float(coords[0]), float(coords[1])
        addr = (props.get("addresses") or [{}])[0]
        if addr.get("country") not in (None, "US") or addr.get("region") not in (None, "MI"):
            continue
        if not in_downriver_bbox(lat, lon):
            continue
        city = str(addr.get("locality") or "").strip()
        if canadian_address(city=city) or is_ontario_border_city(city):
            continue

        closure_status, closure_signals = classify_overture_closure(props)
        sources = props.get("sources") or []
        upstream_datasets = sorted({str(s.get("dataset") or "").lower() for s in sources if isinstance(s, dict) and s.get("dataset")})
        upstream_fsq = "foursquare" in upstream_datasets
        brand = str(((props.get("brand") or {}).get("names") or {}).get("primary") or "").strip()
        tax = props.get("taxonomy") or {}
        primary_cat = str(tax.get("primary") or props.get("basic_category") or "").strip()
        cats = tuple(filter(None, [primary_cat] + [str(c) for c in (tax.get("hierarchy") or []) if c]))
        websites = [str(u) for u in (props.get("websites") or []) if u]

        records.append(
            SourceRecord(
                key=f"overture:{oid}",
                source="overture",
                source_kind="spatial",
                source_id=oid,
                name=str((props.get("names") or {}).get("primary") or "").strip(),
                street=str(addr.get("freeform") or "").strip(),
                city=city,
                state=str(addr.get("region") or "MI").strip(),
                postal_code=str(addr.get("postcode") or "").strip(),
                lat=lat,
                lon=lon,
                phones=frozenset(valid_phones(props.get("phones") or [])),
                pages=frozenset(filter(None, map(page_key, websites))),
                categories=cats,
                brand=brand,
                is_food=True,
                closure_status=closure_status,
                closure_signals=tuple(closure_signals),
                upstream_fsq=upstream_fsq,
                extra={
                    "overture_is_restaurant": oid in rest_ids,
                    "confidence": props.get("confidence"),
                    "basic_category": props.get("basic_category"),
                    "upstream_datasets": upstream_datasets,
                    "website": websites[0] if websites else None,
                },
            )
        )
    return records


def load_osm_records(paths: dict[str, Path] = DEFAULT_PATHS) -> list[SourceRecord]:
    """Load OSM food POIs enriched with full raw OSM tags for accurate lifecycle/closure detection."""
    raw_tags_by_id: dict[str, dict[str, Any]] = {}
    raw_rows_by_id: dict[str, dict[str, Any]] = {}
    for row in _load_jsonl(paths["osm_restaurants"]):
        oid = f"{row.get('type')}/{row.get('id')}"
        raw_tags_by_id[oid] = dict(row.get("tags") or {})
        raw_rows_by_id[oid] = row

    seen: set[str] = set()
    records: list[SourceRecord] = []
    for row in _load_jsonl(paths["osm_comparison"]):
        oid = f"{row.get('type')}/{row.get('id')}"
        raw_tags = raw_tags_by_id.get(oid)
        is_food = bool(row.get("food")) or (oid in raw_tags_by_id)
        if not is_food:
            # Skip non-food OSM buildings/offices (e.g. "Dearborn Atrium Office Center")
            continue
        lat, lon = float(row["lat"]), float(row["lon"])
        city = str(row.get("city") or "").strip()
        if canadian_address(city=city) or is_ontario_border_city(city) or not in_downriver_bbox(lat, lon):
            continue
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        seen.add(oid)
        closure_status, closure_signals = classify_osm_closure(raw_tags)
        if closure_status == "unknown" and raw_tags is None:
            # In osm-comparison-pois.jsonl with food=True (no closure tag observed)
            closure_status = "open"
        cuisines = tuple(
            c.strip()
            for c in str((raw_tags or {}).get("cuisine") or "").split(";")
            if c.strip()
        )
        websites = [str(u) for u in (row.get("websites") or []) if u]
        postal = str((raw_tags or {}).get("addr:postcode") or "").strip()
        records.append(
            SourceRecord(
                key=f"osm:{oid}",
                source="osm",
                source_kind="spatial",
                source_id=oid,
                name=name,
                street=str(row.get("street") or "").strip(),
                city=city,
                state="MI",
                postal_code=postal,
                lat=lat,
                lon=lon,
                phones=frozenset(valid_phones(row.get("phones") or [])),
                pages=frozenset(filter(None, map(page_key, websites))),
                cuisines=cuisines,
                is_food=True,
                closure_status=closure_status,
                closure_signals=tuple(closure_signals),
                extra={
                    "osm_amenity": (raw_tags or {}).get("amenity"),
                    "osm_shop": (raw_tags or {}).get("shop"),
                    "website": websites[0] if websites else None,
                },
            )
        )

    # Also include any named record in downriver-restaurants.jsonl missing from osm-comparison-pois.jsonl
    for oid, row in raw_rows_by_id.items():
        if oid in seen:
            continue
        tags = row.get("tags") or {}
        name = str(tags.get("name") or tags.get("old_name") or tags.get("was:name") or "").strip()
        if not name or row.get("lat") is None or row.get("lon") is None:
            continue
        lat, lon = float(row["lat"]), float(row["lon"])
        city = str(tags.get("addr:city") or "").strip()
        if canadian_address(city=city) or is_ontario_border_city(city) or not in_downriver_bbox(lat, lon):
            continue
        hnum = str(tags.get("addr:housenumber") or "").strip()
        st = str(tags.get("addr:street") or "").strip()
        street = f"{hnum} {st}".strip() if hnum and st else (st or hnum)
        closure_status, closure_signals = classify_osm_closure(tags)
        websites = [str(tags[k]) for k in ("website", "contact:website", "url") if tags.get(k)]
        phones = [str(tags[k]) for k in ("phone", "contact:phone") if tags.get(k)]
        records.append(
            SourceRecord(
                key=f"osm:{oid}",
                source="osm",
                source_kind="spatial",
                source_id=oid,
                name=name,
                street=street,
                city=city,
                state="MI",
                postal_code=str(tags.get("addr:postcode") or "").strip(),
                lat=lat,
                lon=lon,
                phones=frozenset(valid_phones(phones)),
                pages=frozenset(filter(None, map(page_key, websites))),
                cuisines=tuple(c.strip() for c in str(tags.get("cuisine") or "").split(";") if c.strip()),
                is_food=True,
                closure_status=closure_status,
                closure_signals=tuple(closure_signals),
                extra={"osm_amenity": tags.get("amenity"), "osm_shop": tags.get("shop")},
            )
        )
    return records


def load_foursquare_records(paths: dict[str, Path] = DEFAULT_PATHS) -> list[SourceRecord]:
    """Load Foursquare OS Places Downriver food CSV with explicit date_closed & freshness."""
    p = paths["foursquare"]
    if not p.exists():
        return []
    records: list[SourceRecord] = []
    with p.open(encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            if row.get("country") != "US" or row.get("region") not in ("MI", ""):
                continue
            if not row.get("latitude") or not row.get("longitude"):
                continue
            lat, lon = float(row["latitude"]), float(row["longitude"])
            city = str(row.get("locality") or "").strip()
            if canadian_address(city=city) or is_ontario_border_city(city) or not in_downriver_bbox(lat, lon):
                continue
            fid = str(row.get("fsq_place_id") or "").strip()
            name = str(row.get("name") or "").strip()
            if not fid or not name:
                continue
            closure_status, closure_signals = classify_foursquare_closure(row)
            website = str(row.get("website") or "").strip()
            cat_raw = str(row.get("fsq_category_labels") or "").strip("[]'\" ")
            cats = tuple(c.strip(" '\"") for c in cat_raw.split(",") if c.strip(" '\"")) if cat_raw else ()
            records.append(
                SourceRecord(
                    key=f"foursquare:{fid}",
                    source="foursquare",
                    source_kind="spatial",
                    source_id=fid,
                    name=name,
                    street=str(row.get("address") or "").strip(),
                    city=city,
                    state=str(row.get("region") or "MI").strip() or "MI",
                    postal_code=str(row.get("postcode") or "").strip(),
                    lat=lat,
                    lon=lon,
                    phones=frozenset(valid_phones([row.get("tel")])),
                    pages=frozenset(filter(None, [page_key(website)])),
                    categories=cats,
                    is_food=str(row.get("dining") or "true").lower() == "true",
                    closure_status=closure_status,
                    closure_signals=tuple(closure_signals),
                    date_refreshed=str(row.get("date_refreshed") or "").strip(),
                    date_closed=str(row.get("date_closed") or "").strip(),
                    extra={"website": website or None, "date_created": row.get("date_created") or None},
                )
            )
    return records


def _marketplace_platform_from_filename(filename: str) -> str | None:
    """Map derived marketplace-discovery JSONL filename prefix to canonical platform slug."""
    low = filename.lower()
    if low.startswith("doordash-city-seo-"):
        return None  # SEO-only without coordinates; handled separately from geo-anchored runs
    for prefix, canonical in (
        ("doordash-", "doordash"),
        ("ubereats-", "ubereats"),
        ("grubhub-", "grubhub"),
        ("toast-", "toast"),
        ("fivestar-", "activemenus"),
        ("takeoutstar-", "activemenus"),
        ("slice-", "slice"),
        ("beyondmenu-", "beyondmenu"),
        ("menufy-", "menufy"),
        ("chownow-", "chownow"),
        ("eatstreet-", "eatstreet"),
        ("gohalalfood-", "gohalalfood"),
    ):
        if low.startswith(prefix):
            return canonical
    return None


def _pick_richer_row(existing: dict[str, Any] | None, candidate: dict[str, Any]) -> dict[str, Any]:
    """Merge duplicate store_id observations across anchors, keeping coordinates & richest fields.

    Also aggregates availability flags across every anchor observation so platforms like Uber Eats
    can distinguish strictly inactive storefronts (only ever ``NOT_ACCEPTING_ORDERS`` with no ETA,
    never currently available, never opening soon, and no next open time) from normally operating
    stores that merely appeared closed during one off-hours sweep.
    """
    ex_cand = candidate.get("raw_extra") or {}
    cand_state = str(ex_cand.get("availability_state") or "").strip().upper()
    cand_eta = bool(str(candidate.get("eta_str") or "").strip())
    cand_avail = candidate.get("is_currently_available") is True
    cand_soon = ex_cand.get("is_store_opening_soon") is True
    cand_nop = bool(str(candidate.get("next_open_time") or "").strip())

    if existing is None:
        merged = dict(candidate)
        merged["_avail_states"] = {cand_state} if cand_state else set()
        merged["_any_eta"] = cand_eta
        merged["_any_currently_available"] = cand_avail
        merged["_any_opening_soon"] = cand_soon
        merged["_any_next_open"] = cand_nop
        return merged

    merged = dict(existing)
    for k in ("latitude", "longitude", "street_address", "city", "postal_code", "phone", "store_url", "rating", "review_count"):
        if merged.get(k) in (None, "", 0) and candidate.get(k) not in (None, "", 0):
            merged[k] = candidate[k]
    cuis = list(dict.fromkeys([*(merged.get("cuisines") or []), *(candidate.get("cuisines") or [])]))
    merged["cuisines"] = cuis
    if candidate.get("hybrid_food_counter_candidate"):
        merged["hybrid_food_counter_candidate"] = True

    states = set(merged.get("_avail_states") or ())
    if cand_state:
        states.add(cand_state)
    merged["_avail_states"] = states
    merged["_any_eta"] = bool(merged.get("_any_eta")) or cand_eta
    merged["_any_currently_available"] = bool(merged.get("_any_currently_available")) or cand_avail
    merged["_any_opening_soon"] = bool(merged.get("_any_opening_soon")) or cand_soon
    merged["_any_next_open"] = bool(merged.get("_any_next_open")) or cand_nop
    return merged


def load_marketplace_records(
    paths: dict[str, Path] = DEFAULT_PATHS,
) -> tuple[list[SourceRecord], list[SourceRecord]]:
    """Load all 11 marketplace platforms inside Downriver bbox.

    Returns ``(restaurant_records, hybrid_candidate_records)``.
    """
    disc_dir = paths["marketplace_dir"]
    if not disc_dir.exists():
        return [], []

    # 1. Track platform-wide explicit non-restaurant exclusions & hybrid food-counter candidates
    excluded_by_plat: dict[str, set[str]] = defaultdict(set)
    hybrid_raw_by_plat: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)

    for p in sorted(disc_dir.glob("*-all-stores.jsonl")):
        plat = _marketplace_platform_from_filename(p.name)
        if plat is None:
            continue
        for row in _load_jsonl(p):
            sid = str(row.get("store_id") or "").strip()
            if not sid:
                continue
            if row.get("is_restaurant") is False:
                excluded_by_plat[plat].add(sid)
                is_hybrid = bool(row.get("hybrid_food_counter_candidate")) or is_hybrid_food_counter_candidate(row)
                if is_hybrid:
                    row_copy = dict(row)
                    row_copy["hybrid_food_counter_candidate"] = True
                    hybrid_raw_by_plat[plat][sid] = _pick_richer_row(hybrid_raw_by_plat[plat].get(sid), row_copy)

    # 2. Deduplicate geo-anchored restaurants per platform across all anchors
    rest_raw_by_plat: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for p in sorted(disc_dir.glob("*-restaurants.jsonl")):
        plat = _marketplace_platform_from_filename(p.name)
        if plat is None:
            continue
        for row in _load_jsonl(p):
            sid = str(row.get("store_id") or "").strip()
            if not sid or row.get("is_restaurant") is False or sid in excluded_by_plat[plat]:
                continue
            rest_raw_by_plat[plat][sid] = _pick_richer_row(rest_raw_by_plat[plat].get(sid), row)

    def _to_source_record(plat: str, row: dict[str, Any], *, is_hybrid: bool) -> SourceRecord | None:
        lat = row.get("latitude")
        lon = row.get("longitude")
        try:
            lat_f = float(lat) if lat is not None else None
            lon_f = float(lon) if lon is not None else None
        except (TypeError, ValueError):
            lat_f, lon_f = None, None
        if not in_downriver_bbox(lat_f, lon_f):
            return None
        city = str(row.get("city") or "").strip()
        if canadian_address(city=city) or is_ontario_border_city(city):
            return None
        sid = str(row["store_id"]).strip()
        raw_name = str(row.get("name") or "").strip()
        if not raw_name:
            return None
        name, street = clean_marketplace_name_and_street(raw_name, str(row.get("street_address") or ""))
        if not street and row.get("address"):
            street, parsed_city, parsed_zip = _extract_city_and_zip_from_us_address(str(row["address"]))
            if not city:
                city = parsed_city
            postal = str(row.get("postal_code") or parsed_zip or "").strip()
        else:
            postal = str(row.get("postal_code") or "").strip()
        if canadian_address(city=city) or is_ontario_border_city(city):
            return None

        closure_status, closure_signals = classify_marketplace_closure(
            plat,
            availability_states=row.get("_avail_states"),
            any_eta=bool(row.get("_any_eta")),
            any_currently_available=bool(row.get("_any_currently_available")),
            any_opening_soon=bool(row.get("_any_opening_soon")),
            any_next_open=bool(row.get("_any_next_open")),
        )

        return SourceRecord(
            key=f"{plat}:{sid}",
            source=plat,
            source_kind="hybrid_candidate" if is_hybrid else "marketplace",
            source_id=sid,
            name=name,
            street=street,
            city=city,
            state=str(row.get("state") or "MI").strip() or "MI",
            postal_code=postal,
            lat=lat_f,
            lon=lon_f,
            phones=frozenset(valid_phones([row.get("phone")])),
            pages=frozenset(),
            store_url=str(row.get("store_url") or "").strip(),
            cuisines=tuple(str(c) for c in (row.get("cuisines") or []) if c),
            brand=str(row.get("brand_name") or row.get("chain_name") or "").strip(),
            is_food=not is_hybrid,
            closure_status=closure_status,
            closure_signals=tuple(closure_signals),
            rating=float(row["rating"]) if row.get("rating") is not None else None,
            review_count=int(row["review_count"]) if row.get("review_count") is not None else None,
            hybrid_food_counter_candidate=is_hybrid,
            extra={
                "classification_reason": row.get("classification_reason"),
                "business_vertical_id": row.get("business_vertical_id"),
                "uri_prefix": row.get("uri_prefix"),
                "is_retail_flag": row.get("is_retail_flag"),
                "delivery_available": row.get("delivery_available"),
                "pickup_available": row.get("pickup_available"),
            },
        )

    restaurants: list[SourceRecord] = []
    for plat, by_sid in sorted(rest_raw_by_plat.items()):
        for row in by_sid.values():
            rec = _to_source_record(plat, row, is_hybrid=False)
            if rec is not None:
                restaurants.append(rec)

    hybrids: list[SourceRecord] = []
    for plat, by_sid in sorted(hybrid_raw_by_plat.items()):
        for row in by_sid.values():
            rec = _to_source_record(plat, row, is_hybrid=True)
            if rec is not None:
                hybrids.append(rec)

    return restaurants, hybrids


def tag_chains_on_records(
    records: list[SourceRecord],
    chains_dir: Path = DEFAULT_CHAINS_DIR,
) -> None:
    """Apply consistent Michigan chain tagging (matching branch_probability_data.py) across all sources."""
    aliases = chain_aliases(chains_dir) if chains_dir.exists() else {}
    # Also map Uber Eats parenthesized location suffixes, e.g. "McDonald's (14220 Eureka Rd)" -> "mcdonalds"
    paren_re = re.compile(r"\s*\([^)]*\)\s*$")
    for r in records:
        base_name = paren_re.sub("", r.name or "").strip()
        nkey = normalized(base_name) or r.name_key
        tokens = nkey.split()
        # Preserve local Denny's Gin Mill exception (commit 2e2cd3a)
        if tokens[:3] == ["dennys", "gin", "mill"] and (not r.brand or normalized(r.brand) == "dennys"):
            r.chain = ""
            r.chain_canonical = ""
            continue
        matched_chain = ""
        if nkey in aliases:
            matched_chain = aliases[nkey]
        else:
            # Longest prefix match (1..4 words) matching branch_probability_data.py behavior
            for n in range(min(4, len(tokens)), 0, -1):
                pref = " ".join(tokens[:n])
                if pref in aliases:
                    # Guard against 1-word generic collisions when followed by unrelated words
                    if n == 1 and len(tokens) > 1 and pref in {"bell", "king", "jack", "sonic", "checkers", "rallys", "subway", "dennys", "wendys", "arbys", "mcdonalds", "popeyes", "dominos", "chipotle", "starbucks", "dunkin", "kfc", "ihop", "panera", "culvers", "qdoba", "biggby", "wingstop", "rallys", "tropical", "panda", "little", "hungry", "jimmy", "jersey", "tim", "taco", "burger", "pizza", "white", "dairy", "five", "firehouse", "penn", "jet", "jets", "tubbys", "bellacinos", "happys", "cottage", "sammys", "papas", "papa", "baskin", "cold", "smoothie", "auntie", "cinnabon", "tropical", "krispy", "sweetgreen", "shake", "noodles", "mod", "blaze", "potbelly", "zoup", "red", "olive", "applebees", "chilis", "outback", "texas", "longhorn", "cracker", "bob", "big", "ram", "leon", "leo", "leos", "national", "kerbys", "zack", "captain", "churchs"}:
                        if pref in {"little", "hungry", "jimmy", "jersey", "tim", "taco", "burger", "pizza", "white", "dairy", "five", "firehouse", "penn", "cottage", "papa", "cold", "smoothie", "auntie", "krispy", "shake", "red", "olive", "texas", "cracker", "bob", "big", "ram", "leon", "national", "captain", "tropical", "panda"}:
                            continue  # require 2+ word alias for multi-word brand prefixes
                    matched_chain = aliases[pref]
                    break
        if not matched_chain and r.brand:
            bkey = normalized(r.brand)
            matched_chain = aliases.get(bkey) or r.brand
        if matched_chain:
            r.chain = matched_chain
            r.chain_canonical = normalized(matched_chain)


def load_all_sources(
    paths: dict[str, Path] = DEFAULT_PATHS,
) -> dict[str, list[SourceRecord]]:
    """Load all 4 spatial catalogs + 11 marketplace platforms + hybrid candidates, with chain tags."""
    google = load_google_records(paths)
    overture = load_overture_records(paths)
    osm = load_osm_records(paths)
    foursquare = load_foursquare_records(paths)
    marketplaces, hybrids = load_marketplace_records(paths)

    all_main = google + marketplaces + overture + osm + foursquare
    tag_chains_on_records(all_main, chains_dir=paths["chains_dir"])
    tag_chains_on_records(hybrids, chains_dir=paths["chains_dir"])

    return {
        "google": google,
        "marketplaces": marketplaces,
        "overture": overture,
        "osm": osm,
        "foursquare": foursquare,
        "hybrids": hybrids,
    }
