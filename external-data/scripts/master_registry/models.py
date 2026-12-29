"""Data models for the 15-source Downriver Master Restaurant Registry."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from branch_probability_data import Listing
from compare_overture_osm import normalized
from restaurant_address_matching import StreetAddress, parse_street


# Downriver bounding box matching build_downriver_coverage_map.py
DOWNRIVER_BBOX: tuple[float, float, float, float] = (-83.4453, 42.0529, -83.1088, 42.3332)

# US/Canada international maritime boundary along the Detroit River (lat, max_us_lon).
# Any point strictly east of this piecewise-linear boundary is on the Ontario (Amherstburg /
# LaSalle / Windsor) side of the river and is excluded even when its city field is blank.
DETROIT_RIVER_US_EAST_LIMIT: tuple[tuple[float, float], ...] = (
    (42.050, -83.130),  # Mouth of Detroit River (Sugar Island US vs Boblo/Amherstburg ON)
    (42.100, -83.128),  # Grosse Ile east shore (-83.141) vs Amherstburg ON (-83.112)
    (42.150, -83.126),  # NE Grosse Ile (-83.140) vs Amherstburg/LaSalle ON (-83.105)
    (42.185, -83.132),  # South Wyandotte (-83.148) vs Fighting Island ON (-83.118)
    (42.215, -83.127),  # Wyandotte shore (-83.133) vs Fighting Island ON (-83.120)
    (42.240, -83.122),  # Ecorse (-83.137) vs LaSalle/Windsor ON (-83.108)
    (42.265, -83.115),  # River Rouge / Zug Island (-83.125) vs Ojibway/Windsor ON (-83.095)
    (42.285, -83.102),  # Delray / SW Detroit (-83.110) vs West Windsor ON (-83.085)
    (42.340, -83.050),  # Ambassador Bridge / Downtown Detroit (east of bbox)
)

ONTARIO_BORDER_CITIES: frozenset[str] = frozenset(
    {
        "windsor",
        "amherstburg",
        "lasalle",
        "la salle",
        "tecumseh",
        "lakeshore",
        "essex",
    }
)


def detroit_river_us_east_limit(lat: float) -> float:
    """Interpolate the easternmost US longitude along the Detroit River for a given latitude."""
    if lat <= DETROIT_RIVER_US_EAST_LIMIT[0][0]:
        return DETROIT_RIVER_US_EAST_LIMIT[0][1]
    for (la1, lo1), (la2, lo2) in zip(DETROIT_RIVER_US_EAST_LIMIT, DETROIT_RIVER_US_EAST_LIMIT[1:]):
        if la1 <= lat <= la2:
            t = (lat - la1) / (la2 - la1)
            return lo1 + t * (lo2 - lo1)
    return DETROIT_RIVER_US_EAST_LIMIT[-1][1]


def is_ontario_border_city(city: str | None) -> bool:
    return (city or "").strip().lower() in ONTARIO_BORDER_CITIES


def in_downriver_bbox(lat: float | None, lon: float | None) -> bool:
    if lat is None or lon is None:
        return False
    west, south, east, north = DOWNRIVER_BBOX
    if not (south <= lat <= north and west <= lon <= east):
        return False
    return lon <= detroit_river_us_east_limit(lat)


# Harvest channel preference: direct / lower-markup POS channels before Big-3 marketplaces.
HARVEST_CHANNEL_PRIORITY: tuple[str, ...] = (
    "toast",
    "clover",
    "square",
    "slice",
    "activemenus",
    "beyondmenu",
    "menufy",
    "chownow",
    "spoton",
    "hungerrush",
    "skytab",
    "cashapp",
    "appfront",
    "olo",
    "paytronix",
    "owner",
    "allset",
    "blizzfull",
    "dinevate",
    "ezordernow",
    "fromtherestaurant",
    "heartland",
    "kwickpos",
    "mealkeyway",
    "priority_commerce",
    "eatstreet",
    "gohalalfood",
    "doordash",
    "ubereats",
    "grubhub",
    "merchant_website",
)

DIRECT_POS_CHANNELS: frozenset[str] = frozenset(
    c for c in HARVEST_CHANNEL_PRIORITY if c not in ("doordash", "ubereats", "grubhub", "merchant_website")
)

MARKETPLACE_SOURCES: tuple[str, ...] = (
    "doordash",
    "ubereats",
    "grubhub",
    "toast",
    "activemenus",
    "slice",
    "beyondmenu",
    "menufy",
    "chownow",
    "eatstreet",
    "gohalalfood",
)

SPATIAL_SOURCES: tuple[str, ...] = (
    "google",
    "overture",
    "osm",
    "foursquare",
)


@dataclass
class SourceRecord:
    """Normalized listing from any of the 4 spatial catalogs or 11 marketplace platforms."""

    key: str  # e.g. "google:0x...", "doordash:12345", "osm:node/301227236"
    source: str  # canonical source name
    source_kind: str  # "spatial" | "marketplace" | "hybrid_candidate"
    source_id: str
    name: str
    street: str = ""
    city: str = ""
    state: str = "MI"
    postal_code: str = ""
    lat: float | None = None
    lon: float | None = None
    phones: frozenset[str] = field(default_factory=frozenset)
    pages: frozenset[str] = field(default_factory=frozenset)
    store_url: str = ""
    cuisines: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    brand: str = ""
    chain: str = ""
    chain_canonical: str = ""
    is_food: bool = True
    closure_status: str = "unknown"  # open | permanently_closed | temporarily_closed | disused_or_historical | resolution_failed | unknown
    closure_signals: tuple[str, ...] = ()
    upstream_fsq: bool = False
    date_refreshed: str = ""
    date_closed: str = ""
    rating: float | None = None
    review_count: int | None = None
    hybrid_food_counter_candidate: bool = False
    maps_fleet_providers: dict[str, dict[str, Any]] = field(default_factory=dict)
    discovery_checks: list[dict[str, Any]] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    name_key: str = field(init=False, default="")
    addr: StreetAddress = field(init=False, default_factory=StreetAddress)

    def __post_init__(self) -> None:
        self.name_key = normalized(self.name)
        self.addr = parse_street(self.street, self.city)

    def to_branch_listing(self) -> Listing:
        """Convert to branch_probability_data.Listing for direct calibrated probability scoring."""
        return Listing(
            key=self.key,
            source=self.source,
            name=self.name,
            street=self.street,
            city=self.city,
            lat=float(self.lat) if self.lat is not None else 0.0,
            lon=float(self.lon) if self.lon is not None else 0.0,
            phones=self.phones,
            pages=self.pages,
            brand=self.brand,
            upstream_fsq=self.upstream_fsq,
            chain=self.chain,
            food=self.is_food,
        )

    def brief_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "source": self.source,
            "source_kind": self.source_kind,
            "source_id": self.source_id,
            "name": self.name,
            "street": self.street,
            "city": self.city,
            "postal_code": self.postal_code,
            "lat": round(self.lat, 6) if self.lat is not None else None,
            "lon": round(self.lon, 6) if self.lon is not None else None,
            "store_url": self.store_url or None,
            "closure_status": self.closure_status,
            "closure_signals": list(self.closure_signals),
            "chain_canonical": self.chain_canonical or None,
            "upstream_fsq": self.upstream_fsq or None,
            "date_refreshed": self.date_refreshed or None,
            "date_closed": self.date_closed or None,
            "hybrid_food_counter_candidate": self.hybrid_food_counter_candidate or None,
        }


@dataclass
class AmbiguousLink:
    """Borderline candidate pair emitted for empirical human review rather than auto-merged."""

    left_key: str
    right_key: str
    left_source: str
    right_source: str
    left_name: str
    right_name: str
    left_address: str
    right_address: str
    distance_m: float | None
    probability: float | None
    band: str  # "90-99%" | "50-90%" | "10-50%" | "chain_ambiguous" | "conflict_veto"
    reason: str
    measurements: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "left_key": self.left_key,
            "right_key": self.right_key,
            "left_source": self.left_source,
            "right_source": self.right_source,
            "left_name": self.left_name,
            "right_name": self.right_name,
            "left_address": self.left_address,
            "right_address": self.right_address,
            "distance_m": round(self.distance_m, 1) if self.distance_m is not None else None,
            "probability": round(self.probability, 4) if self.probability is not None else None,
            "band": self.band,
            "reason": self.reason,
            "measurements": self.measurements,
        }
