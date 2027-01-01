"""15-source entity resolution reusing the calibrated branch-probability model.

Design principles grounded in artifacts/restaurant-branch-probabilities/report.md:
- Calibrated probability bands from report.md:
  * >= 0.99: 51/51 (100.0%) -> auto-merge for independents
  * 0.90-0.99: 4/5 (84.5% weighted; 1 false positive at 0.921 was cafe vs office building) -> review queue
    unless exact normalized name + confirming address/pin (report.md: 108/108 = 100.0% at 0-100 m)
  * 0.50-0.90 and 0.10-0.50 -> review queue
  * < 0.10: 1/83 (0.1% weighted) -> non-match
- Chains (outside model.json's fitted population): deterministic chain-safe matching
  requiring same canonical chain + matching house number (<= 600 m) or tight proximity (<= 180 m)
  with zero house-number conflict.
- Co-located venues & virtual kitchens: never merged purely on pin/address without name overlap;
  kept separate and linked via ``co_located_group_id``.
- Hybrid food-counter candidates (*-all-stores.jsonl): promoted only onto already-confirmed
  restaurant venues via cross-source agreement (keeping CVS/ALDI/Home Depot out).
"""
from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
from typing import Any

from branch_probability_data import metres
from branch_probability_model import bin_values, measures, probability
from marketplace_discovery.models import grubhub_flower_shop
from restaurant_address_matching import compare_streets
from restaurant_status_reviews import BRANCH_EXCLUSIONS, CLOSED_STATUSES, review_for

from .decision_panel import canonical_pair_key
from .discovery import merge_discovery, review_candidates
from .loaders import DEFAULT_PATHS
from .models import (
    DIRECT_POS_CHANNELS,
    HARVEST_CHANNEL_PRIORITY,
    MARKETPLACE_SOURCES,
    AmbiguousLink,
    SourceRecord,
)


# Spatial grid cell size (~550 m x 550 m at 42.2 deg N)
GRID_DLAT = 0.005
GRID_DLON = 0.0065

# Empirically calibrated probability thresholds from artifacts/restaurant-branch-probabilities/report.md
AUTO_MERGE_PROB = 0.99
REVIEW_MIN_PROB = 0.10

# Plain national retail/c-store/pharmacy chains that must NOT be auto-promoted as hybrid food counters
# unless the listing name itself explicitly indicates a prepared-food counter (e.g. Sushi, Deli, Bakery, Cafe, Chicken, Pizza).
# NOTE: 7-Eleven is intentionally allowed (hot pizza, wings, roller grill, prepared sandwiches).
PLAIN_RETAIL_HYBRID_BLOCKLIST: frozenset[str] = frozenset(
    {
        "walgreens",
        "cvs",
        "cvs pharmacy",
        "dollar tree",
        "dollar general",
        "family dollar",
        "aldi",
        "walmart",
        "walmart supercenter",
        "target",
        "rite aid",
        "meijer",
        "kroger",
        "kroger seafood",
        "sams club",
        "costco",
        "speedway",
        "circle k",
        "bp",
        "shell",
        "marathon",
        "mobil",
        "sunoco",
        "citgo",
        "exxon",
        "five below",
        "barnes noble",
        "barnes and noble",
        "home depot",
        "lowes",
        "chillbox",
        "chillbox convenience stores",
    }
)
ALLOWED_HYBRID_CHAINS: frozenset[str] = frozenset({"7 eleven", "7eleven"})
ALCOHOL_ONLY_STOREFRONT_KEYWORDS: tuple[str, ...] = (
    "beer wine spirits",
    "beer wine and spirits",
    "wine and spirits",
    "liquor store",
)
HYBRID_PREPARED_FOOD_KEYWORDS: tuple[str, ...] = (
    "deli",
    "bakery",
    "cafe",
    "coffee",
    "sushi",
    "snowfox",
    "pizza",
    "chicken",
    "krispy krunchy",
    "grill",
    "kitchen",
    "taqueria",
    "pupuseria",
    "taco",
    "burger",
    "sandwich",
    "sub",
    "bodega",
    "eats",
    "bistro",
    "bbq",
    "barbecue",
    "shawarma",
    "coney",
    "wing",
    "wings",
    "donut",
    "doughnut",
    "pastry",
    "ice cream",
    "dairy",
    "sweet shop",
    "chocolat",
    "restaurant",
    "diner",
    "bar & grill",
    "bar and grill",
    "tortilla",
    "roastery",
)
# Hard non-food / non-restaurant primary Google Maps categories (big-box retail, smoke shops,
# entertainment/event venues, mall food-court containers) that should NOT enter tier1_dark_menu_google
# unless the business name itself explicitly names a restaurant/eatery.
GOOGLE_HARD_NON_RESTAURANT_PRIMARY_KEYWORDS: tuple[str, ...] = (
    "discount store",
    "variety store",
    "department store",
    "dollar store",
    "book store",
    "pharmacy",
    "drug store",
    "warehouse club",
    "hardware store",
    "tobacco shop",
    "cigar shop",
    "vaporizer store",
    "hookah store",
    "smoke shop",
    "nut store",
    "glass blower",
    "roller skating rink",
    "playground",
    "amusement center",
    "wedding venue",
    "event venue",
    "veterans organization",
    "food court",
)
# Food-adjacent retail Google Maps primary categories that need either prepared-food name wording
# or an explicit prepared-food dining/takeout secondary category to qualify as a restaurant/dark-menu target.
GOOGLE_NON_RESTAURANT_PRIMARY_KEYWORDS: tuple[str, ...] = (
    "convenience store",
    "gas station",
    "grocery store",
    "supermarket",
    "gourmet grocery store",
    "liquor store",
    "wine store",
    "beer store",
    "party store",
    "produce market",
    "butcher shop",
    "seafood market",
    "health food store",
    "candy store",
    "manufacturer",
    "non-profit organization",
    "food producer",
    "pool hall",
    "pool billard club",
)
GOOGLE_PREPARED_FOOD_SECONDARY_KEYWORDS: tuple[str, ...] = (
    "restaurant",
    "pizza",
    "deli",
    "sandwich shop",
    "cafe",
    "diner",
    "taqueria",
    "chicken shop",
    "bar & grill",
    "bakery",
)
# Downriver municipalities, major corridors, and generic store words that must NOT be the sole
# shared name token linking a hybrid convenience/liquor store to a nearby restaurant (e.g.
# "Van Born Gas And Liquor" vs "Van Born Tavern", "Westland Food Store" vs "Westland fish seafood inc").
LOCAL_GEO_AND_GENERIC_TOKENS: frozenset[str] = frozenset(
    {
        # Downriver & Metro Detroit cities/townships
        "allen", "park", "belleville", "brownstown", "canton", "carleton", "dearborn", "heights",
        "detroit", "downriver", "ecorse", "flat", "rock", "garden", "city", "gibraltar", "grosse",
        "ile", "huron", "inkster", "lincoln", "melvindale", "michigan", "new", "boston", "river",
        "rouge", "riverview", "rockwood", "romulus", "southgate", "taylor", "trenton", "van",
        "buren", "wayne", "westland", "woodhaven", "wyandotte", "metro",
        # Major Downriver corridors & directional/street words
        "born", "telegraph", "fort", "ford", "eureka", "dix", "goddard", "middlebelt", "schaefer",
        "warren", "biddle", "sibley", "king", "west", "north", "south", "east", "rd", "road",
        "st", "street", "ave", "avenue", "blvd", "hwy", "highway", "dr", "drive", "mile", "mi",
        # Generic business / retail words
        "the", "and", "of", "on", "at", "in", "by", "for", "food", "foods", "store", "stores",
        "market", "mart", "mini", "supermarket", "grocery", "liquor", "beer", "wine", "spirits",
        "gas", "party", "shop", "shoppe", "center", "plaza", "corner", "express", "stop", "go",
        "inc", "llc", "co", "corp", "company", "no", "1", "2", "3",
    }
)


def _is_allowed_hybrid_chain(name_key: str) -> bool:
    if name_key in ALLOWED_HYBRID_CHAINS:
        return True
    return any(name_key.startswith(a + " ") for a in ALLOWED_HYBRID_CHAINS)


def _is_alcohol_only_substorefront(name_key: str) -> bool:
    return any(kw in name_key for kw in ALCOHOL_ONLY_STOREFRONT_KEYWORDS)


def _has_distinctive_shared_token(name_a: str, name_b: str) -> bool:
    """Return True if two names share at least one distinctive non-geographic token (or >=4-char stem)."""
    from compare_overture_osm import normalized as _norm

    toks_a = [t for t in _norm(name_a).split() if len(t) >= 3 and t not in LOCAL_GEO_AND_GENERIC_TOKENS]
    toks_b = [t for t in _norm(name_b).split() if len(t) >= 3 and t not in LOCAL_GEO_AND_GENERIC_TOKENS]
    if not toks_a or not toks_b:
        return False
    set_b = set(toks_b)
    for ta in toks_a:
        if ta in set_b:
            return True
        # Handle possessive/plural differences like "cosmo" vs "cosmos", "pronto" vs "prontos"
        if len(ta) >= 4:
            for tb in toks_b:
                if len(tb) >= 4 and (ta.startswith(tb) or tb.startswith(ta)) and abs(len(ta) - len(tb)) <= 2:
                    return True
    return False


def _is_plain_retail_hybrid(rec: SourceRecord) -> bool:
    """Return True if a hybrid candidate is a plain retail/c-store chain without explicit food-counter wording."""
    nk = rec.name_key
    # Keep 7-Eleven food storefronts eligible, but skip alcohol-only sub-storefronts like "7-Eleven Beer, Wine & Spirits".
    if _is_allowed_hybrid_chain(nk):
        return _is_alcohol_only_substorefront(nk)
    low = (rec.name or "").lower()
    if any(kw in low for kw in HYBRID_PREPARED_FOOD_KEYWORDS):
        return False
    if nk in PLAIN_RETAIL_HYBRID_BLOCKLIST:
        return True
    for blocked in PLAIN_RETAIL_HYBRID_BLOCKLIST:
        if nk.startswith(blocked + " "):
            return True
    return False


def _google_member_is_restaurant(m: SourceRecord) -> bool:
    """Return True if a Google Maps record looks like an actual restaurant/eatery/hot-food counter."""
    nk = m.name_key
    low_name = (m.name or "").lower()

    # Explicitly keep 7-Eleven (hot pizza, wings, roller grill, prepared sandwiches).
    if _is_allowed_hybrid_chain(nk):
        return True

    has_food_name_kw = any(kw in low_name for kw in HYBRID_PREPARED_FOOD_KEYWORDS)

    # Hard-exclude big-box retail/pharmacy/gas chains (Dollar Tree, Five Below, Walmart, Barnes & Noble,
    # Circle K, Shell, Kroger seafood, etc.) unless the venue name explicitly names a prepared-food counter.
    if (nk in PLAIN_RETAIL_HYBRID_BLOCKLIST or any(nk.startswith(b + " ") for b in PLAIN_RETAIL_HYBRID_BLOCKLIST)) and not has_food_name_kw:
        return False

    prim = str(m.extra.get("primary_category") or "").strip().lower()
    cats_low = [c.lower() for c in m.categories]

    # Pure non-restaurant retail/entertainment/venue primary categories require explicit food-venue naming.
    if prim and any(kw in prim for kw in GOOGLE_HARD_NON_RESTAURANT_PRIMARY_KEYWORDS):
        return has_food_name_kw

    # Food-adjacent primary categories (grocery, liquor, convenience, butcher, candy, etc.):
    # allow if primary itself says deli (e.g. "Butcher shop deli"), name has prepared-food wording,
    # or a secondary category explicitly says restaurant/pizza/deli/cafe/bakery/etc.
    if prim and any(kw in prim for kw in GOOGLE_NON_RESTAURANT_PRIMARY_KEYWORDS):
        if "deli" in prim or has_food_name_kw:
            return True
        return any(
            any(fk in c for fk in GOOGLE_PREPARED_FOOD_SECONDARY_KEYWORDS)
            for c in cats_low
            if c != prim
        )

    return True


def _grid_cell(lat: float, lon: float) -> tuple[int, int]:
    return (int(math.floor(lat / GRID_DLAT)), int(math.floor(lon / GRID_DLON)))


def _neighbor_cells(lat: float, lon: float) -> list[tuple[int, int]]:
    cy, cx = _grid_cell(lat, lon)
    return [(cy + dy, cx + dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1)]


def _prob_band(p: float) -> str:
    if p >= 0.99:
        return "99%+"
    if p >= 0.90:
        return "90-99%"
    if p >= 0.50:
        return "50-90%"
    if p >= 0.10:
        return "10-50%"
    return "under 10%"


def _house_numbers_conflict(a: SourceRecord, b: SourceRecord, dist_m: float) -> bool:
    """Return True if both records have house numbers that genuinely conflict."""
    na, nb = a.addr.number, b.addr.number
    if not na or not nb or na == nb:
        return False
    # Allow unit-letter equivalence like "1234A" vs "1234 Ste A"
    if compare_streets(a.street, b.street).letter_as_unit:
        return False
    # Conflicting house numbers on the same street OR within 350 m -> different premises
    same_street = bool(a.addr.name and b.addr.name and a.addr.name == b.addr.name)
    if same_street or dist_m <= 350.0:
        return True
    return False


def _same_house_and_street(a: SourceRecord, b: SourceRecord) -> bool:
    if not (a.addr.number and b.addr.number):
        return False
    num_ok = (a.addr.number == b.addr.number) or compare_streets(a.street, b.street).letter_as_unit
    if not num_ok:
        return False
    if a.addr.name and b.addr.name:
        return a.addr.name == b.addr.name or (
            len(a.addr.name) >= 4 and len(b.addr.name) >= 4 and (a.addr.name in b.addr.name or b.addr.name in a.addr.name)
        )
    return True


def _address_display(r: SourceRecord) -> str:
    parts = [p for p in (r.street, r.city, r.postal_code) if p]
    return ", ".join(parts)


class _VenueCluster:
    """Mutable working cluster of linked SourceRecords for one physical branch."""

    def __init__(self, idx: int, anchor: SourceRecord) -> None:
        self.idx = idx
        self.members: list[SourceRecord] = [anchor]
        self.sources: set[str] = {anchor.source}
        self.branch_listings = [anchor.to_branch_listing()]
        self.merge_provenance: list[dict[str, Any]] = [
            {"key": anchor.key, "role": "anchor", "method": "seed"}
        ]
        self.promoted_hybrids: list[dict[str, Any]] = []

    @property
    def anchor(self) -> SourceRecord:
        return self.members[0]

    @property
    def chain_canonical(self) -> str:
        for m in self.members:
            if m.chain_canonical:
                return m.chain_canonical
        return ""

    @property
    def lat(self) -> float:
        # Prefer Google Maps or marketplace coordinates over Foursquare/OSM
        for pref in ("google", "doordash", "ubereats", "grubhub", "toast", "overture", "osm", "foursquare"):
            for m in self.members:
                if m.source == pref and m.lat is not None:
                    return m.lat
        return self.anchor.lat or 0.0

    @property
    def lon(self) -> float:
        for pref in ("google", "doordash", "ubereats", "grubhub", "toast", "overture", "osm", "foursquare"):
            for m in self.members:
                if m.source == pref and m.lon is not None:
                    return m.lon
        return self.anchor.lon or 0.0

    def add(
        self,
        rec: SourceRecord,
        *,
        method: str,
        probability_score: float | None,
        distance_m: float | None,
        extra_provenance: dict[str, Any] | None = None,
    ) -> None:
        self.members.append(rec)
        self.sources.add(rec.source)
        self.branch_listings.append(rec.to_branch_listing())
        prov: dict[str, Any] = {
            "key": rec.key,
            "role": "hybrid_promoted" if rec.source_kind == "hybrid_candidate" else "linked",
            "method": method,
            "probability": round(probability_score, 4) if probability_score is not None else None,
            "distance_m": round(distance_m, 1) if distance_m is not None else None,
        }
        if extra_provenance:
            prov.update(extra_provenance)
        self.merge_provenance.append(prov)


def _record_priority_key(rec: SourceRecord) -> tuple[int, int, int, str]:
    """Order records so authoritative, live anchors seed clusters before older catalogs."""
    src_rank = {
        "google": 0,
        "doordash": 1,
        "ubereats": 2,
        "grubhub": 3,
        "toast": 4,
        "activemenus": 5,
        "slice": 6,
        "beyondmenu": 7,
        "menufy": 8,
        "chownow": 9,
        "eatstreet": 10,
        "gohalalfood": 11,
        "overture": 12,
        "osm": 13,
        "foursquare": 14,
    }.get(rec.source, 20)
    closure_rank = {
        "open": 0,
        "unknown": 1,
        "temporarily_closed": 2,
        "inactive_on_platform": 3,
        "resolution_failed": 4,
        "disused_or_historical": 5,
        "permanently_closed": 6,
    }.get(rec.closure_status, 3)
    fsq_rank = 1 if rec.upstream_fsq else 0
    return (src_rank, closure_rank, fsq_rank, rec.key)


def build_master_registry(
    loaded: dict[str, list[SourceRecord]],
    *,
    model_path: Path = DEFAULT_PATHS["branch_model"],
    auto_merge_prob: float = AUTO_MERGE_PROB,
    review_min_prob: float = REVIEW_MIN_PROB,
    decision_panel_verdicts: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve all 15 sources into canonical Downriver venues + diagnostic outputs."""
    model = json.loads(model_path.read_text(encoding="utf-8"))

    all_main: list[SourceRecord] = (
        list(loaded.get("google") or [])
        + list(loaded.get("marketplaces") or [])
        + list(loaded.get("overture") or [])
        + list(loaded.get("osm") or [])
        + list(loaded.get("foursquare") or [])
    )
    hybrids: list[SourceRecord] = list(loaded.get("hybrids") or [])

    # Precompute per-source phone and website page frequencies for branch_probability_model.measures()
    phone_counts: Counter[tuple[str, str]] = Counter()
    page_counts: Counter[tuple[str, str]] = Counter()
    for r in all_main + hybrids:
        for ph in r.phones:
            phone_counts[(r.source, ph)] += 1
        for pg in r.pages:
            page_counts[(r.source, pg)] += 1

    ordered = sorted(all_main, key=_record_priority_key)

    clusters: list[_VenueCluster] = []
    grid_index: dict[tuple[int, int], list[int]] = defaultdict(list)
    name_index: dict[str, list[int]] = defaultdict(list)
    phone_index: dict[str, list[int]] = defaultdict(list)
    ambiguous_links: list[AmbiguousLink] = []
    seen_ambiguous_pairs: set[tuple[str, str]] = set()

    def _index_cluster(c: _VenueCluster, rec: SourceRecord) -> None:
        if rec.lat is not None and rec.lon is not None:
            cell = _grid_cell(rec.lat, rec.lon)
            if c.idx not in grid_index[cell]:
                grid_index[cell].append(c.idx)
        if rec.name_key and not rec.chain_canonical:
            if c.idx not in name_index[rec.name_key]:
                name_index[rec.name_key].append(c.idx)
        for ph in rec.phones:
            if phone_counts[(rec.source, ph)] <= 2 and c.idx not in phone_index[ph]:
                phone_index[ph].append(c.idx)

    def _candidate_cluster_ids(rec: SourceRecord) -> list[int]:
        cids: set[int] = set()
        if rec.lat is not None and rec.lon is not None:
            for cell in _neighbor_cells(rec.lat, rec.lon):
                cids.update(grid_index.get(cell, ()))
        if rec.name_key and not rec.chain_canonical:
            cids.update(name_index.get(rec.name_key, ()))
        for ph in rec.phones:
            if phone_counts[(rec.source, ph)] <= 2:
                cids.update(phone_index.get(ph, ()))
        return sorted(cids)

    def _record_ambiguous(link: AmbiguousLink) -> None:
        pair_key = tuple(sorted((link.left_key, link.right_key)))
        if pair_key not in seen_ambiguous_pairs:
            seen_ambiguous_pairs.add(pair_key)
            ambiguous_links.append(link)

    # ------------------------------------------------------------------
    # Pass 1: Entity resolution across all 4 spatial + 11 marketplace catalogs
    # ------------------------------------------------------------------
    for rec in ordered:
        rec_bl = rec.to_branch_listing()
        best_merge: tuple[tuple[int, float, float], _VenueCluster, str, float | None, float] | None = None
        pending_reviews: list[AmbiguousLink] = []

        for cid in _candidate_cluster_ids(rec):
            cl = clusters[cid]
            # Veto 1: never merge two distinct records from the same source
            if rec.source in cl.sources:
                continue

            # Compare against existing cluster members (check vetoes across ALL members)
            min_dist = min(metres(rec_bl, m_bl) for m_bl in cl.branch_listings)
            if min_dist > 2500.0 and rec.name_key != cl.anchor.name_key and not (rec.phones & cl.anchor.phones):
                continue

            # Veto 2: conflicting house numbers with any existing member
            if any(_house_numbers_conflict(rec, m, metres(rec_bl, m_bl)) for m, m_bl in zip(cl.members, cl.branch_listings)):
                continue

            cl_chain = cl.chain_canonical
            rec_chain = rec.chain_canonical

            # Case A: Chain-involved comparison (chains are outside model.json's fitted population)
            if cl_chain or rec_chain:
                if cl_chain and rec_chain and cl_chain != rec_chain:
                    continue  # Veto 3: two different chains
                # If only one side got tagged as a chain, require strong name overlap before considering
                best_m_score = None
                best_member = cl.anchor
                best_dist = min_dist
                for m, m_bl in zip(cl.members, cl.branch_listings):
                    ms = measures(rec_bl, m_bl, phone_counts, page_counts)
                    if best_m_score is None or (ms["name"], -ms["pin"]) > (best_m_score["name"], -best_m_score["pin"]):
                        best_m_score = ms
                        best_member = m
                        best_dist = ms["pin"]
                assert best_m_score is not None

                if not (cl_chain and rec_chain):
                    # One side untagged: only treat as same chain if exact/strong name agreement
                    if best_m_score["name_agreement"] < 0.75 and (best_m_score["spelling"] or 0.0) < 0.85:
                        continue

                same_addr = any(_same_house_and_street(rec, m) for m in cl.members)
                shared_unique_phone = any(
                    bool(rec.phones & m.phones)
                    and any(phone_counts[(rec.source, ph)] == 1 and phone_counts[(m.source, ph)] == 1 for ph in (rec.phones & m.phones))
                    for m in cl.members
                )

                if same_addr and best_dist <= 650.0:
                    rank = (3, 1.0, -best_dist)
                    if best_merge is None or rank > best_merge[0]:
                        best_merge = (rank, cl, "chain_exact_address", None, best_dist)
                elif shared_unique_phone and best_dist <= 650.0:
                    rank = (2, 1.0, -best_dist)
                    if best_merge is None or rank > best_merge[0]:
                        best_merge = (rank, cl, "chain_unique_phone", None, best_dist)
                elif best_dist <= 180.0:
                    rank = (1, best_m_score["name"], -best_dist)
                    if best_merge is None or rank > best_merge[0]:
                        best_merge = (rank, cl, "chain_proximity", None, best_dist)
                elif best_dist <= 450.0:
                    pending_reviews.append(
                        AmbiguousLink(
                            left_key=cl.anchor.key,
                            right_key=rec.key,
                            left_source=cl.anchor.source,
                            right_source=rec.source,
                            left_name=cl.anchor.name,
                            right_name=rec.name,
                            left_address=_address_display(best_member),
                            right_address=_address_display(rec),
                            distance_m=best_dist,
                            probability=None,
                            band="chain_ambiguous",
                            reason="same_chain_180_to_450m_no_confirming_house_number",
                            measurements={
                                "chain": cl_chain or rec_chain,
                                "name_agreement": round(best_m_score["name_agreement"], 3),
                                "pin_m": round(best_dist, 1),
                            },
                        )
                    )
                continue

            # Case B: Independent venue comparison via calibrated branch_probability_model
            best_prob = -1.0
            best_ms: dict[str, Any] | None = None
            best_member = cl.anchor
            for m, m_bl in zip(cl.members, cl.branch_listings):
                ms = measures(rec_bl, m_bl, phone_counts, page_counts)
                p = probability(model, bin_values(ms))
                if p > best_prob:
                    best_prob = p
                    best_ms = ms
                    best_member = m

            assert best_ms is not None
            dist_m = best_ms["pin"]

            # Veto 4: co-located protection — never auto-merge distinct businesses sharing an address/pin
            if best_ms["name_agreement"] == 0.0 and (best_ms["spelling"] or 0.0) < 0.65:
                if best_prob >= review_min_prob and dist_m <= 150.0:
                    pending_reviews.append(
                        AmbiguousLink(
                            left_key=best_member.key,
                            right_key=rec.key,
                            left_source=best_member.source,
                            right_source=rec.source,
                            left_name=best_member.name,
                            right_name=rec.name,
                            left_address=_address_display(best_member),
                            right_address=_address_display(rec),
                            distance_m=dist_m,
                            probability=best_prob,
                            band="conflict_veto",
                            reason="zero_name_overlap_colocated_veto",
                            measurements={
                                "name_agreement": round(best_ms["name_agreement"], 3),
                                "spelling": round(best_ms["spelling"] or 0.0, 3),
                                "pin_m": round(dist_m, 1),
                                "phone": best_ms["phone"],
                            },
                        )
                    )
                continue

            same_addr = any(_same_house_and_street(rec, m) for m in cl.members)
            exact_name = bool(best_ms["name_exact"])

            # Empirically grounded auto-merge rules (from report.md + v1 audit):
            # 1. Calibrated probability >= 0.99 (report.md: 51/51 = 100.0% precision)
            # 2. Exact normalized name + confirming address or <= 100 m pin (report.md: 108/108 = 100.0%)
            # 3. Exact same house number AND street name + calibrated p >= 0.90 + name_agreement >= 0.50
            #    (v1 audit: 14/14 = 100.0% in 90-99% band; keeps different-street El Palenque/El Parian out)
            # 4. Marketplace browse card missing street/phone/website (structurally capped below 0.99 in model.json)
            #    within <= 40 m + calibrated p >= 0.85 + strong name agreement (>= 0.65 or spelling >= 0.82)
            lacks_address = (not rec.addr.number) or (not best_member.addr.number)
            # A reviewed alias is tied to one Maps branch and one marketplace
            # store. Keep the structural vetoes and the exact-name distance limits.
            review = cl.anchor.extra.get("verified_catalog_links", {}).get(rec.key)
            if (review and rec.name == review["catalog_name"] and rec.store_url == review["url"]
                    and (not rec.phones or review["verified_phone"] in rec.phones)
                    and ((same_addr and dist_m <= 650.0) or dist_m <= 100.0)):
                rank = (5, best_prob, -dist_m)
                if best_merge is None or rank > best_merge[0]:
                    best_merge = (rank, cl, "verified_marketplace_branch", best_prob, dist_m)
            elif best_prob >= auto_merge_prob:
                rank = (4, best_prob, -dist_m)
                if best_merge is None or rank > best_merge[0]:
                    best_merge = (rank, cl, "calibrated_prob_99plus", best_prob, dist_m)
            elif exact_name and ((same_addr and dist_m <= 650.0) or dist_m <= 100.0 or (best_ms["phone"] == "unique" and dist_m <= 1500.0)):
                rank = (3, best_prob, -dist_m)
                if best_merge is None or rank > best_merge[0]:
                    best_merge = (rank, cl, "exact_name_address_or_pin", best_prob, dist_m)
            elif same_addr and dist_m <= 250.0 and best_prob >= 0.90 and (best_ms["name_agreement"] >= 0.50 or (best_ms["spelling"] or 0.0) >= 0.78):
                rank = (2, best_prob, -dist_m)
                if best_merge is None or rank > best_merge[0]:
                    best_merge = (rank, cl, "same_address_calibrated_90plus", best_prob, dist_m)
            elif (
                lacks_address
                and (rec.source_kind == "marketplace" or best_member.source_kind == "marketplace")
                and dist_m <= 40.0
                and best_prob >= 0.85
                and (best_ms["name_agreement"] >= 0.65 or (best_ms["spelling"] or 0.0) >= 0.82)
            ):
                rank = (1, best_prob, -dist_m)
                if best_merge is None or rank > best_merge[0]:
                    best_merge = (rank, cl, "marketplace_tight_pin_prob85plus", best_prob, dist_m)
            elif best_prob >= review_min_prob:
                pending_reviews.append(
                    AmbiguousLink(
                        left_key=best_member.key,
                        right_key=rec.key,
                        left_source=best_member.source,
                        right_source=rec.source,
                        left_name=best_member.name,
                        right_name=rec.name,
                        left_address=_address_display(best_member),
                        right_address=_address_display(rec),
                        distance_m=dist_m,
                        probability=best_prob,
                        band=_prob_band(best_prob),
                        reason="calibrated_borderline_band",
                        measurements={
                            "name_agreement": round(best_ms["name_agreement"], 3),
                            "name_exact": exact_name,
                            "spelling": round(best_ms["spelling"] or 0.0, 3),
                            "street": round(best_ms["street"], 3) if best_ms["street"] is not None else None,
                            "number": round(best_ms["number"], 3) if best_ms["number"] is not None else None,
                            "pin_m": round(dist_m, 1),
                            "phone": best_ms["phone"],
                            "website": best_ms["website"],
                        },
                    )
                )

        if best_merge is not None:
            _, target_cl, method, prob_score, dist_m = best_merge
            target_cl.add(rec, method=method, probability_score=prob_score, distance_m=dist_m)
            _index_cluster(target_cl, rec)
        else:
            new_cl = _VenueCluster(len(clusters), rec)
            clusters.append(new_cl)
            _index_cluster(new_cl, rec)
            for link in pending_reviews:
                _record_ambiguous(link)

    # ------------------------------------------------------------------
    # Pass 1.5: Optional cached 3-model decision-panel adjudication on
    #           borderline / conflict_veto pairs (under all hard vetoes!)
    # ------------------------------------------------------------------
    alive_cluster_ids: set[int] = set(range(len(clusters)))
    panel_audit_log: list[dict[str, Any]] = []
    panel_action_counts: Counter[str] = Counter()

    if decision_panel_verdicts:
        cluster_of_key: dict[str, _VenueCluster] = {}
        for cl in clusters:
            for m in cl.members:
                cluster_of_key[m.key] = cl

        # Evaluate consensus merges highest-confidence first so transitive merges settle cleanly.
        ordered_ambig = sorted(
            ambiguous_links,
            key=lambda x: (
                0 if (decision_panel_verdicts.get(canonical_pair_key(x.left_key, x.right_key)) or {}).get("decision") == "merge" else 1,
                -((decision_panel_verdicts.get(canonical_pair_key(x.left_key, x.right_key)) or {}).get("min_primary_p") or -1.0),
                x.distance_m or 9999.0,
                x.left_key,
                x.right_key,
            ),
        )

        kept_links: list[AmbiguousLink] = []
        for link in ordered_ambig:
            pkey = canonical_pair_key(link.left_key, link.right_key)
            verdict = decision_panel_verdicts.get(pkey)
            if not verdict:
                kept_links.append(link)
                continue

            cl_a = cluster_of_key.get(link.left_key)
            cl_b = cluster_of_key.get(link.right_key)
            if cl_a is None or cl_b is None:
                kept_links.append(link)
                continue
            if cl_a is cl_b:
                panel_action_counts["skipped_already_merged"] += 1
                continue

            decision = verdict.get("decision")
            audit_base = {
                "left_key": link.left_key,
                "right_key": link.right_key,
                "left_source": link.left_source,
                "right_source": link.right_source,
                "left_name": link.left_name,
                "right_name": link.right_name,
                "left_address": link.left_address,
                "right_address": link.right_address,
                "band": link.band,
                "classical_prob": round(link.probability, 4) if link.probability is not None else None,
                "distance_m": round(link.distance_m, 1) if link.distance_m is not None else None,
                "verdict": verdict,
            }

            if decision == "merge":
                # Keep higher-priority anchor cluster as target, donor merges into it.
                if _record_priority_key(cl_a.anchor) <= _record_priority_key(cl_b.anchor):
                    target, donor = cl_a, cl_b
                else:
                    target, donor = cl_b, cl_a

                # Hard structural vetoes still override panel consensus!
                veto_reason: str | None = None
                if target.sources & donor.sources:
                    veto_reason = "panel_merge_vetoed_same_source"
                elif target.chain_canonical and donor.chain_canonical and target.chain_canonical != donor.chain_canonical:
                    veto_reason = "panel_merge_vetoed_different_chain"
                elif any(
                    _house_numbers_conflict(ma, mb, metres(bla, blb))
                    for ma, bla in zip(target.members, target.branch_listings)
                    for mb, blb in zip(donor.members, donor.branch_listings)
                ):
                    veto_reason = "panel_merge_vetoed_house_number_conflict"

                if veto_reason is not None:
                    panel_action_counts[veto_reason] += 1
                    panel_audit_log.append({**audit_base, "action": veto_reason})
                    link.measurements["panel_verdict"] = verdict
                    link.measurements["panel_veto"] = veto_reason
                    kept_links.append(link)
                    continue

                # Execute safe consensus merge
                for dm in donor.members:
                    target.add(
                        dm,
                        method="decision_panel_consensus",
                        probability_score=verdict.get("min_primary_p"),
                        distance_m=link.distance_m,
                        extra_provenance={
                            "panel_trigger_pair": list(pkey),
                            "panel_models": verdict.get("models"),
                        },
                    )
                    cluster_of_key[dm.key] = target
                    _index_cluster(target, dm)
                alive_cluster_ids.discard(donor.idx)
                panel_action_counts["merged"] += 1
                panel_audit_log.append(
                    {
                        **audit_base,
                        "action": "merged",
                        "target_anchor_key": target.anchor.key,
                        "donor_anchor_key": donor.anchor.key,
                    }
                )
            elif decision == "reject":
                panel_action_counts["dismissed_reject"] += 1
                panel_audit_log.append({**audit_base, "action": "dismissed_reject"})
            else:
                act = f"kept_review:{verdict.get('reason', 'review')}"
                panel_action_counts[act] += 1
                panel_audit_log.append({**audit_base, "action": act})
                link.measurements["panel_verdict"] = verdict
                kept_links.append(link)

        # Drop any remaining links whose endpoints ended up in the same cluster transitively
        ambiguous_links = [
            x
            for x in kept_links
            if cluster_of_key.get(x.left_key) is not cluster_of_key.get(x.right_key)
        ]

    # ------------------------------------------------------------------
    # Pass 2: Cross-source promotion of hybrid_food_counter_candidate stores
    # (only onto canonical venues already confirmed as restaurants by another source!)
    # ------------------------------------------------------------------
    promoted_hybrids_log: list[dict[str, Any]] = []
    for hyb in sorted(hybrids, key=lambda r: (r.source, r.key)):
        # Skip plain national retail/c-store chains (Walgreens, Dollar General, plain Meijer/Kroger; 7-Eleven allowed)
        if _is_plain_retail_hybrid(hyb):
            continue
        hyb_bl = hyb.to_branch_listing()
        best_hyb_target: tuple[tuple[int, float, float], _VenueCluster, float, dict[str, Any]] | None = None
        for cid in _candidate_cluster_ids(hyb):
            if cid not in alive_cluster_ids:
                continue
            cl = clusters[cid]
            if hyb.source in cl.sources:
                continue
            # Never cross-promote between two different chains (e.g. Dollar General vs Dollar Tree)
            if hyb.chain_canonical and cl.chain_canonical and hyb.chain_canonical != cl.chain_canonical:
                continue
            # Require genuine restaurant confirmation from Google Maps (restaurant category),
            # Overture restaurant, OSM food POI, or another live marketplace (excluding plain retail chains).
            has_confirming_source = any(
                (m.source == "google" and _google_member_is_restaurant(m))
                or (m.source in MARKETPLACE_SOURCES and not _is_plain_retail_hybrid(m))
                or (m.source == "overture" and bool(m.extra.get("overture_is_restaurant")))
                or (m.source == "osm" and m.is_food)
                for m in cl.members
            )
            if not has_confirming_source:
                continue
            if any(_house_numbers_conflict(hyb, m, metres(hyb_bl, m_bl)) for m, m_bl in zip(cl.members, cl.branch_listings)):
                continue

            best_ms = None
            best_member = cl.anchor
            for m, m_bl in zip(cl.members, cl.branch_listings):
                ms = measures(hyb_bl, m_bl, phone_counts, page_counts)
                if best_ms is None or (ms["name"], -ms["pin"]) > (best_ms["name"], -best_ms["pin"]):
                    best_ms = ms
                    best_member = m
            assert best_ms is not None
            dist_m = best_ms["pin"]
            name_ok = best_ms["name_exact"] or best_ms["name_agreement"] >= 0.60 or (best_ms["spelling"] or 0.0) >= 0.80
            same_addr = any(_same_house_and_street(hyb, m) for m in cl.members)
            if not name_ok:
                continue
            # Guard against partial hybrid matches whose ONLY shared words are local city/street names
            # (e.g. "Van Born Gas And Liquor" -> "Van Born Tavern", "Westland Food Store" -> "Westland fish seafood inc").
            if not best_ms["name_exact"] and not same_addr and not _has_distinctive_shared_token(hyb.name, best_member.name):
                continue
            if (same_addr and dist_m <= 300.0) or dist_m <= 120.0:
                rank = (2 if same_addr else 1, 1 if best_ms["name_exact"] else 0, best_ms["name"], -dist_m)
                if best_hyb_target is None or rank > best_hyb_target[0]:
                    best_hyb_target = (rank, cl, dist_m, best_ms)

        if best_hyb_target is not None:
            _, cl, dist_m, ms = best_hyb_target
            cl.add(hyb, method="cross_source_hybrid_promotion", probability_score=None, distance_m=dist_m)
            promo_entry = {
                "hybrid_key": hyb.key,
                "hybrid_name": hyb.name,
                "hybrid_source": hyb.source,
                "classification_reason": hyb.extra.get("classification_reason"),
                "business_vertical_id": hyb.extra.get("business_vertical_id"),
                "promoted_into_anchor_key": cl.anchor.key,
                "promoted_into_name": cl.anchor.name,
                "confirming_sources": sorted(s for s in cl.sources if s != hyb.source),
                "distance_m": round(dist_m, 1),
                "name_agreement": round(ms["name_agreement"], 3),
                "spelling": round(ms["spelling"] or 0.0, 3),
            }
            cl.promoted_hybrids.append(promo_entry)
            promoted_hybrids_log.append(promo_entry)

    # ------------------------------------------------------------------
    # Pass 3: Canonicalize attributes, co-located groups (active vs historical),
    #         closure conflicts, evidence tiers, and harvest channel priorities
    # ------------------------------------------------------------------
    ACTIVE_CO_LOCATED_TIERS = frozenset(
        {"tier1_online_ordering", "tier1_dark_menu_google", "tier2_multi_catalog_probable"}
    )
    canonical_rows: list[dict[str, Any]] = []
    active_addr_groups: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    all_addr_groups: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    catalog_stores = {(m.source, m.source_id) for cl in clusters if cl.idx in alive_cluster_ids
                      for m in cl.members if m.source in MARKETPLACE_SOURCES}

    for cl in clusters:
        if cl.idx not in alive_cluster_ids:
            continue
        row = _finalize_cluster(cl, catalog_stores)
        canonical_rows.append(row)
        idx = len(canonical_rows) - 1
        ak = row.pop("_address_group_key", None)
        if ak is not None:
            all_addr_groups[ak].append(idx)
            if row["evidence_tier"] in ACTIVE_CO_LOCATED_TIERS:
                active_addr_groups[ak].append(idx)

    # Stamp active co_located_group_id ONLY for active/probable Tier 1-2 venues sharing a physical street address
    # (virtual kitchens, mall food courts, strip malls, host gas stations) — NOT closed/historical tenant turnover!
    co_located_groups = 0
    for ak, idxs in sorted(active_addr_groups.items()):
        if len(idxs) >= 2:
            co_located_groups += 1
            gid = f"coloc-{hashlib.sha1('|'.join(ak).encode()).hexdigest()[:10]}"
            for i in idxs:
                canonical_rows[i]["co_located_group_id"] = gid
                canonical_rows[i]["co_located_peer_count"] = len(idxs) - 1

    # Separately track historical/turnover address groups where Tier 3/4 records share an address with other venues
    historical_turnover_groups = 0
    for ak, idxs in sorted(all_addr_groups.items()):
        if len(idxs) < 2:
            continue
        hist_idxs = [i for i in idxs if canonical_rows[i]["evidence_tier"] not in ACTIVE_CO_LOCATED_TIERS]
        if not hist_idxs:
            continue
        historical_turnover_groups += 1
        hgid = f"histaddr-{hashlib.sha1('|'.join(ak).encode()).hexdigest()[:10]}"
        for i in idxs:
            canonical_rows[i]["historical_address_group_id"] = hgid
            canonical_rows[i]["historical_turnover_peer_count"] = len(hist_idxs) - (1 if i in hist_idxs else 0)

    # Sort canonical rows cleanly: Tier 1 online -> Tier 1 dark menu -> Tier 2 -> Tier 3 -> Tier 4
    tier_order = {
        "tier1_online_ordering": 0,
        "tier1_dark_menu_google": 1,
        "tier2_multi_catalog_probable": 2,
        "tier3_single_catalog_unverified": 3,
        "tier4_closed_or_inactive": 4,
        "tier4_non_restaurant_retail": 5,
    }
    canonical_rows.sort(key=lambda r: (tier_order.get(r["evidence_tier"], 9), r["city"].lower(), r["canonical_name"].lower(), r["canonical_id"]))

    # Sort ambiguous links highest probability / highest-value band first
    band_order = {"90-99%": 0, "chain_ambiguous": 1, "50-90%": 2, "conflict_veto": 3, "10-50%": 4}
    ambiguous_links.sort(key=lambda x: (band_order.get(x.band, 9), -(x.probability or 0.0), x.distance_m or 9999.0))

    # Build summary stats
    tier_counts = Counter(r["evidence_tier"] for r in canonical_rows)
    op_counts = Counter(r["operating_status"] for r in canonical_rows)
    best_ch_counts = Counter(r["best_harvest_channel"] or "none" for r in canonical_rows if r["evidence_tier"] == "tier1_online_ordering")
    source_presence = Counter()
    for r in canonical_rows:
        for s in r["sources_present"]:
            source_presence[s] += 1
    ambig_counts = Counter(x.band for x in ambiguous_links)

    dark_menu_candidates = [
        r for r in canonical_rows if r["evidence_tier"] in ("tier1_dark_menu_google", "tier2_multi_catalog_probable")
    ]
    marketplace_net_new_vs_google = [
        r
        for r in canonical_rows
        if r["evidence_tier"] == "tier1_online_ordering" and "google" not in r["sources_present"]
    ]
    closure_conflicts = [r for r in canonical_rows if r["closure_disagreements"]]

    summary = {
        "provider_discovery": {
            "venues_with_checks": sum(bool(r["provider_discovery"]) for r in canonical_rows),
            "observations": sum(len(r["provider_discovery"]) for r in canonical_rows),
            "venues_with_review_links": sum(
                any(c["url"] for c in r["provider_review_candidates"]) for r in canonical_rows
            ),
            "review_links_by_scope": dict(sorted(Counter(
                c["scope"] for r in canonical_rows for c in r["provider_review_candidates"] if c["url"]
            ).items())),
            "receipts_by_run": dict(sorted(Counter(
                c["receipt"].split("/")[0].split(":")[0]
                for r in canonical_rows for c in r["provider_discovery"]
            ).items())),
        },
        "input_record_counts": {k: len(v) for k, v in loaded.items()},
        "canonical_venue_count": len(canonical_rows),
        "evidence_tier_counts": dict(tier_counts),
        "operating_status_counts": dict(op_counts),
        "source_presence_counts": dict(source_presence.most_common()),
        "tier1_best_harvest_channel_counts": dict(best_ch_counts.most_common()),
        "tier1_direct_pos_count": sum(
            1 for r in canonical_rows if r["evidence_tier"] == "tier1_online_ordering" and r["has_direct_pos_channel"]
        ),
        "dark_menu_candidate_count": len(dark_menu_candidates),
        "marketplace_net_new_vs_google_count": len(marketplace_net_new_vs_google),
        "hybrid_promotions_count": len(promoted_hybrids_log),
        "co_located_address_groups": co_located_groups,
        "active_co_located_address_groups": co_located_groups,
        "historical_turnover_address_groups": historical_turnover_groups,
        "closure_conflict_count": len(closure_conflicts),
        "ambiguous_links_by_band": dict(ambig_counts),
        "decision_panel": {
            "enabled": bool(decision_panel_verdicts),
            "cached_verdicts_supplied": len(decision_panel_verdicts or {}),
            "action_counts": dict(panel_action_counts),
            "remaining_human_review_count": len(ambiguous_links),
        },
        "thresholds": {
            "auto_merge_prob": auto_merge_prob,
            "review_min_prob": review_min_prob,
            "basis": "artifacts/restaurant-branch-probabilities/report.md (99%+ band: 51/51=100.0%; exact-name 0-100 m: 108/108=100.0%)",
        },
    }

    return {
        "canonical_venues": canonical_rows,
        "ambiguous_links": [x.to_dict() for x in ambiguous_links],
        "dark_menu_candidates": dark_menu_candidates,
        "marketplace_net_new_vs_google": marketplace_net_new_vs_google,
        "hybrid_promotions": promoted_hybrids_log,
        "decision_panel_audit": panel_audit_log,
        "summary": summary,
    }


def _finalize_cluster(cl: _VenueCluster, catalog_stores=None) -> dict[str, Any]:
    """Assemble the canonical venue dict from a resolved _VenueCluster."""
    members = cl.members

    def _pick_field(attr: str, pref_order: tuple[str, ...]) -> str:
        for src in pref_order:
            for m in members:
                if m.source == src:
                    v = str(getattr(m, attr, "") or "").strip()
                    if v:
                        return v
        for m in members:
            v = str(getattr(m, attr, "") or "").strip()
            if v:
                return v
        return ""

    name_pref = ("google", "toast", "doordash", "ubereats", "grubhub", "slice", "activemenus", "beyondmenu", "menufy", "chownow", "overture", "osm", "foursquare")
    addr_pref = ("google", "grubhub", "toast", "activemenus", "slice", "beyondmenu", "menufy", "chownow", "overture", "osm", "doordash", "ubereats", "foursquare")

    canonical_name = _pick_field("name", name_pref)
    street = _pick_field("street", addr_pref)
    city = _pick_field("city", addr_pref)
    postal = _pick_field("postal_code", addr_pref)
    lat, lon = cl.lat, cl.lon

    phones = sorted({ph for m in members for ph in m.phones})
    websites = sorted(
        {
            str(m.extra.get("website"))
            for m in members
            if m.extra.get("website")
        }
    )
    cuisines = list(dict.fromkeys(c for m in members for c in m.cuisines if c))
    categories = list(dict.fromkeys(c for m in members for c in m.categories if c))

    # Stable deterministic canonical ID derived from anchor key
    cid = f"dr-{hashlib.sha1(cl.anchor.key.encode()).hexdigest()[:12]}"

    # Ordering channels: combine active marketplace discovery captures + Google Maps provider-fleet channels.
    # Strictly inactive marketplace storefronts (e.g. Uber Eats NOT_ACCEPTING_ORDERS with no ETA/opening-soon)
    # are stored separately in ``inactive_ordering_channels`` so they neither promote closed venues to Tier 1
    # nor pollute harvest_priority_order.
    ordering_channels: dict[str, dict[str, Any]] = {}
    inactive_ordering_channels: dict[str, dict[str, Any]] = {}
    for m in members:
        if m.source in MARKETPLACE_SOURCES:
            ch_entry = {
                "channel": m.source,
                "store_id": m.source_id,
                "store_url": m.store_url or None,
                "discovered_via": "marketplace_discovery",
                "is_direct_pos": m.source in DIRECT_POS_CHANNELS,
                "promoted_hybrid": m.source_kind == "hybrid_candidate",
            }
            if m.closure_status == "inactive_on_platform":
                ch_entry["inactive_signals"] = list(m.closure_signals)
                inactive_ordering_channels[m.source] = ch_entry
            else:
                ordering_channels[m.source] = ch_entry
    for m in members:
        if m.source == "google" and m.maps_fleet_providers:
            for slug, info in m.maps_fleet_providers.items():
                if slug in ordering_channels:
                    ordering_channels[slug]["corroborated_by_maps_fleet"] = True
                    if not ordering_channels[slug].get("store_url") and info.get("url"):
                        ordering_channels[slug]["store_url"] = info["url"]
                else:
                    ordering_channels[slug] = {
                        "channel": slug,
                        "store_id": None,
                        "store_url": info.get("url"),
                        "discovered_via": "maps_provider_fleet",
                        "is_direct_pos": slug in DIRECT_POS_CHANNELS,
                        "promoted_hybrid": False,
                    }

    google_members = [m for m in members if m.source == "google"]
    retail_only = bool(google_members) and not ordering_channels and not any(
        _google_member_is_restaurant(m) for m in google_members
    )
    checks = merge_discovery(members, ordering_channels, inactive_ordering_channels,
                             catalog_stores, retail_only=retail_only)

    # Apply reviewed status after discovery so a stale marketplace card cannot
    # promote a closed branch. Keep its source records and original links.
    review = review_for(cid, canonical_name, [m.key for m in members], street=street, city=city)
    non_restaurant = bool(review and review["status"] == "non_restaurant")
    if review:
        for channel, info in list(ordering_channels.items()):
            key = f'{channel}:{info["store_id"]}'
            if review["status"] in BRANCH_EXCLUSIONS or key in review["source_keys"]:
                inactive_ordering_channels[channel] = {
                    **ordering_channels.pop(channel),
                    "inactive_signals": ["review:" + review.get("reason", review["status"])],
                }
    # Older Grubhub exports used merchant_types_empty even for FLOWERS.
    if gh := ordering_channels.get("grubhub"):
        for m in members:
            if m.source == "grubhub" and m.source_id == gh["store_id"] and grubhub_flower_shop(
                    m.name, (m.extra.get("business_vertical_id") or "").split(",")):
                gh["review_flags"] = ["review_flower_merchant"]

    # Rank harvest channels (direct POS first, Big-3 fallback)
    prio_rank = {ch: i for i, ch in enumerate(HARVEST_CHANNEL_PRIORITY)}
    harvest_priority = sorted(ordering_channels.keys(), key=lambda ch: (prio_rank.get(ch, 500), ch))
    best_harvest = harvest_priority[0] if harvest_priority else None
    has_direct_pos = any(ch in DIRECT_POS_CHANNELS for ch in harvest_priority)

    # Operating status & closure disagreements across all sources
    has_live_marketplace = any(m.source in MARKETPLACE_SOURCES and m.closure_status == "open" for m in members)
    has_inactive_marketplace = any(m.source in MARKETPLACE_SOURCES and m.closure_status == "inactive_on_platform" for m in members)
    google_status = google_members[0].closure_status if google_members else None

    per_source_closure = {
        m.source: {"status": m.closure_status, "signals": list(m.closure_signals)}
        for m in members
    }
    closed_sources = [
        m.source
        for m in members
        if m.closure_status in ("permanently_closed", "disused_or_historical")
    ]
    inactive_sources = [m.source for m in members if m.closure_status == "inactive_on_platform"]
    temp_closed_sources = [m.source for m in members if m.closure_status == "temporarily_closed"]
    open_sources = [m.source for m in members if m.closure_status == "open"]

    closure_disagreements: list[str] = []
    if review and review["status"] in CLOSED_STATUSES:
        operating_status = review["status"]
    elif review and review["status"] == "inactive_on_platform" and not ordering_channels and not google_members:
        operating_status = "inactive_on_platform"
    elif has_live_marketplace or (google_status == "open") or bool(ordering_channels):
        if closed_sources:
            operating_status = "active_with_closure_conflict"
            closure_disagreements = [
                f"{src}:{per_source_closure[src]['status']} vs active({','.join(sorted(set(open_sources) | set(ordering_channels)))})"
                for src in sorted(set(closed_sources))
            ]
        elif temp_closed_sources and has_live_marketplace:
            operating_status = "active_with_closure_conflict"
            closure_disagreements = [f"{src}:temporarily_closed vs live_marketplace" for src in sorted(set(temp_closed_sources))]
        elif google_status == "temporarily_closed" and not has_live_marketplace:
            operating_status = "temporarily_closed"
        else:
            operating_status = "active"
    elif google_status in ("permanently_closed", "temporarily_closed", "resolution_failed"):
        operating_status = google_status
    elif closed_sources and not open_sources:
        operating_status = "permanently_closed" if any(m.closure_status == "permanently_closed" for m in members) else "disused_or_historical"
    elif has_inactive_marketplace and not open_sources:
        operating_status = "inactive_on_platform"
    elif (closed_sources or inactive_sources) and open_sources:
        # e.g. Overture says open while Foursquare says date_closed or Uber Eats says NOT_ACCEPTING_ORDERS
        operating_status = "unverified_with_closure_conflict"
        closure_disagreements = [
            f"{src}:{per_source_closure[src]['status']} vs open({','.join(sorted(set(open_sources)))})"
            for src in sorted(set(closed_sources) | set(inactive_sources))
        ]
    elif open_sources:
        operating_status = "unverified_open"
    else:
        operating_status = "unknown"

    # Count independent non-closed spatial catalogs (avoid double-counting Overture upstream_fsq + Foursquare!)
    non_closed_spatial: set[str] = set()
    has_fsq = any(m.source == "foursquare" and m.closure_status not in ("permanently_closed", "disused_or_historical") for m in members)
    for m in members:
        if m.source_kind != "spatial":
            continue
        if m.closure_status in ("permanently_closed", "disused_or_historical", "temporarily_closed", "resolution_failed"):
            continue
        if m.source == "overture" and m.upstream_fsq and has_fsq:
            continue  # same underlying Foursquare record — don't double-count!
        non_closed_spatial.add(m.source)

    # Assign crystal-clear evidence tier
    if non_restaurant:
        evidence_tier = "tier4_non_restaurant_retail"
    elif operating_status in ("permanently_closed", "temporarily_closed", "disused_or_historical", "resolution_failed", "inactive_on_platform"):
        evidence_tier = "tier4_closed_or_inactive"
    elif ordering_channels:
        evidence_tier = "tier1_online_ordering"
    elif google_members:
        if any(_google_member_is_restaurant(m) for m in google_members):
            evidence_tier = "tier1_dark_menu_google"
        else:
            evidence_tier = "tier4_non_restaurant_retail"
    elif len(non_closed_spatial) >= 2:
        evidence_tier = "tier2_multi_catalog_probable"
    else:
        evidence_tier = "tier3_single_catalog_unverified"

    # Address key for co-located grouping (using parsed canonical street)
    parsed_canon_addr = members[0].addr
    for m in members:
        if m.addr.number and m.addr.name:
            parsed_canon_addr = m.addr
            break
    addr_group_key = (
        (parsed_canon_addr.number, parsed_canon_addr.name, city.lower())
        if (parsed_canon_addr.number and parsed_canon_addr.name)
        else None
    )

    chain_name = ""
    for m in members:
        if m.chain:
            chain_name = m.chain
            break

    return {
        "canonical_id": cid,
        "canonical_name": canonical_name,
        "street_address": street,
        "city": city,
        "state": "MI",
        "postal_code": postal,
        "latitude": round(lat, 6),
        "longitude": round(lon, 6),
        "phones": phones,
        "websites": websites,
        "cuisines": cuisines[:12],
        "categories": categories[:8],
        "is_chain": bool(cl.chain_canonical),
        "chain_name": chain_name or None,
        "chain_canonical": cl.chain_canonical or None,
        "evidence_tier": evidence_tier,
        "operating_status": operating_status,
        **({"status_review": review} if review else {}),
        "closure_disagreements": closure_disagreements,
        "per_source_closure": per_source_closure,
        "co_located_group_id": None,
        "co_located_peer_count": 0,
        "historical_address_group_id": None,
        "historical_turnover_peer_count": 0,
        "independent_spatial_catalog_count": len(non_closed_spatial),
        "sources_present": sorted(cl.sources),
        "ordering_channels": ordering_channels,
        "provider_discovery": checks,
        "provider_review_candidates": review_candidates(checks, ordering_channels),
        "inactive_ordering_channels": inactive_ordering_channels,
        "best_harvest_channel": best_harvest,
        "has_direct_pos_channel": has_direct_pos,
        "harvest_priority_order": harvest_priority,
        "promoted_hybrids": cl.promoted_hybrids,
        "source_records": [m.brief_dict() for m in members],
        "merge_provenance": cl.merge_provenance,
        "_address_group_key": addr_group_key,
    }
