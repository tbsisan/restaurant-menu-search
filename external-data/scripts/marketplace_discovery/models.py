"""Normalized data models shared across marketplace browse-discovery adapters."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import re
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def grubhub_flower_shop(name: str, merchant_types: list[str]) -> bool:
    """FLOWERS covers both florists and food sellers such as Edible Arrangements."""
    return "FLOWERS" in merchant_types and bool(re.search(r"\b(?:flowers?|florists?|floral)\b", name, re.I))


def is_walgreens_storefront(name: str) -> bool:
    """Match the pharmacy itself, preserving separately named food counters."""
    return re.fullmatch(
        r"walgreens(?:\s+pharmacy)?(?:\s+#\d+)?(?:\s*\(\d+[^()]*\))?",
        name.strip(),
        re.IGNORECASE,
    ) is not None


@dataclass
class DiscoveredStore:
    """Platform-agnostic store record extracted from browse/feed network payloads."""

    platform: str
    store_id: str
    name: str
    store_url: str | None = None
    business_id: str | None = None
    place_id: str | None = None
    brand_id: str | None = None
    brand_name: str | None = None
    chain_id: str | None = None
    chain_name: str | None = None
    street_address: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    phone: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    distance_miles: float | None = None
    description: str | None = None
    cuisines: list[str] = field(default_factory=list)
    price_range: int | None = None
    rating: float | None = None
    rating_count: int | None = None
    delivery_available: bool | None = None
    pickup_available: bool | None = None
    is_currently_available: bool | None = None
    next_open_time: str | None = None
    next_close_time: str | None = None
    delivery_fee_amount: float | None = None
    delivery_fee_str: str | None = None
    eta_str: str | None = None
    image_url: str | None = None
    featured_items: list[dict[str, Any]] = field(default_factory=list)
    is_restaurant: bool = True
    classification_reason: str = "unspecified"
    is_retail_flag: bool | None = None
    business_vertical_id: str | None = None
    primary_vertical_id: str | None = None
    primary_vertical_ids: list[str] = field(default_factory=list)
    uri_prefix: str | None = None
    discovered_via: list[str] = field(default_factory=list)
    first_seen_at: str = field(default_factory=utc_now_iso)
    last_seen_at: str = field(default_factory=utc_now_iso)
    raw_extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DiscoveredStore":
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)


@dataclass
class SurfaceTarget:
    """A browsable feed surface (homepage, See All category, top-bar cuisine, etc.)."""

    surface_id: str
    kind: str  # e.g. "homepage", "see_all", "top_bar", "offers"
    label: str
    url: str
    aria_label: str | None = None
    href: str | None = None
    status: str = "pending"  # pending, completed, skipped, login_required, failed, interrupted
    skip_reason: str | None = None
    new_stores_added: int = 0
    total_cards_seen: int = 0
    api_responses: int = 0
    scroll_steps: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SurfaceTarget":
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)


@dataclass
class PageInterruption:
    """Detected challenge, rate limit, or login wall."""

    kind: str  # "challenge", "rate_limited", "login_required", "blocked"
    detail: str
    url: str
    status_code: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _merge_str_lists(existing: list[str], incoming: list[str]) -> list[str]:
    seen = set(existing)
    merged = list(existing)
    for item in incoming:
        if item and item not in seen:
            seen.add(item)
            merged.append(item)
    return merged


def _merge_featured_items(
    existing: list[dict[str, Any]], incoming: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    seen = {(it.get("card_id") or it.get("name"), it.get("price")) for it in existing}
    merged = list(existing)
    for item in incoming:
        key = (item.get("card_id") or item.get("name"), item.get("price"))
        if key not in seen and item.get("name"):
            seen.add(key)
            merged.append(item)
    return merged[:20]


def _pick_classification(
    existing: dict[str, Any], incoming: dict[str, Any]
) -> tuple[bool, str]:
    """Prefer explicit non-restaurant evidence over weaker restaurant defaults.

    If either observation carries a concrete non-restaurant signal (non-zero
    business_vertical_id, is_retail_flag=True, convenience/retail URI), keep
    is_restaurant=False so non-restaurants don't slip back in when seen on a
    lighter carousel card that lacks vertical fields.
    """
    ex_is_rest = bool(existing.get("is_restaurant", True))
    in_is_rest = bool(incoming.get("is_restaurant", True))
    ex_reason = str(existing.get("classification_reason") or "")
    in_reason = str(incoming.get("classification_reason") or "")
    # An explicit Uber Eats vertical=RESTAURANTS observation beats an alcohol_feed tag
    # (restaurants that sell beer/margaritas can appear in alcohol_feed without being liquor stores).
    if (
        (not ex_is_rest and ex_reason == "non_restaurant_vertical:alcohol_feed" and in_is_rest and in_reason == "vertical_restaurants")
        or (not in_is_rest and in_reason == "non_restaurant_vertical:alcohol_feed" and ex_is_rest and ex_reason == "vertical_restaurants")
    ):
        return True, "vertical_restaurants_overrides_alcohol_feed"
    if not ex_is_rest:
        return False, ex_reason
    if not in_is_rest:
        return False, in_reason
    if "review_flower_merchant" in (ex_reason, in_reason):
        return True, "review_flower_merchant"
    # Both say restaurant; prefer stronger verified vertical evidence over weaker defaults.
    if "vertical_restaurants" in in_reason and "vertical_restaurants" not in ex_reason:
        return True, in_reason
    if "business_vertical_id" in in_reason and "business_vertical_id" not in ex_reason:
        return True, in_reason
    return True, ex_reason or in_reason


def merge_store_records(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge an incoming store observation into an existing record without losing metadata."""
    merged = dict(existing)

    # Scalar fields where a non-null incoming value enriches a missing/empty existing value.
    enrich_fields = (
        "store_url",
        "business_id",
        "place_id",
        "brand_id",
        "brand_name",
        "chain_id",
        "chain_name",
        "street_address",
        "city",
        "state",
        "postal_code",
        "phone",
        "latitude",
        "longitude",
        "distance_miles",
        "price_range",
        "rating",
        "delivery_available",
        "pickup_available",
        "is_currently_available",
        "next_open_time",
        "next_close_time",
        "delivery_fee_amount",
        "delivery_fee_str",
        "eta_str",
        "image_url",
        "is_retail_flag",
        "business_vertical_id",
        "primary_vertical_id",
        "uri_prefix",
    )
    for key in enrich_fields:
        ex_val = merged.get(key)
        in_val = incoming.get(key)
        if ex_val in (None, "") and in_val not in (None, ""):
            merged[key] = in_val

    # Prefer a cleaner/longer name if existing is blank.
    if not merged.get("name") and incoming.get("name"):
        merged["name"] = incoming["name"]

    # Prefer description containing cuisine info ("•") over bare price-only or ETA-only strings.
    ex_desc = merged.get("description") or ""
    in_desc = incoming.get("description") or ""
    if in_desc and (not ex_desc or (len(incoming.get("cuisines") or []) > len(merged.get("cuisines") or []))):
        merged["description"] = in_desc

    # Prefer larger exact rating_count if both exist.
    ex_rc = merged.get("rating_count")
    in_rc = incoming.get("rating_count")
    if in_rc is not None and (ex_rc is None or in_rc > ex_rc):
        merged["rating_count"] = in_rc

    # Prefer a non-zero business_vertical_id or explicit "0" over None.
    ex_bvid = merged.get("business_vertical_id")
    in_bvid = incoming.get("business_vertical_id")
    if in_bvid not in (None, "") and (ex_bvid in (None, "") or (ex_bvid == "0" and in_bvid != "0")):
        merged["business_vertical_id"] = in_bvid

    # If either says is_retail_flag=True, preserve True.
    if incoming.get("is_retail_flag") is True:
        merged["is_retail_flag"] = True

    # If either observation confirms delivery or pickup availability, preserve True.
    if incoming.get("delivery_available") is True:
        merged["delivery_available"] = True
    if incoming.get("pickup_available") is True:
        merged["pickup_available"] = True

    # If either has a non-"store" uri_prefix (like "convenience/store"), preserve it.
    in_uri_prefix = incoming.get("uri_prefix")
    if in_uri_prefix and in_uri_prefix != "store" and merged.get("uri_prefix") in (None, "", "store"):
        merged["uri_prefix"] = in_uri_prefix

    merged["cuisines"] = _merge_str_lists(merged.get("cuisines") or [], incoming.get("cuisines") or [])
    merged["primary_vertical_ids"] = _merge_str_lists(
        merged.get("primary_vertical_ids") or [], incoming.get("primary_vertical_ids") or []
    )
    merged["discovered_via"] = _merge_str_lists(
        merged.get("discovered_via") or [], incoming.get("discovered_via") or []
    )
    merged["featured_items"] = _merge_featured_items(
        merged.get("featured_items") or [], incoming.get("featured_items") or []
    )

    is_rest, reason = _pick_classification(merged, incoming)
    merged["is_restaurant"] = is_rest
    merged["classification_reason"] = reason
    if is_rest and reason == "vertical_restaurants_overrides_alcohol_feed":
        merged["is_retail_flag"] = False

    merged["last_seen_at"] = incoming.get("last_seen_at") or utc_now_iso()
    if not merged.get("first_seen_at"):
        merged["first_seen_at"] = incoming.get("first_seen_at") or merged["last_seen_at"]

    ex_extra = dict(merged.get("raw_extra") or {})
    for k, v in (incoming.get("raw_extra") or {}).items():
        if k not in ex_extra or ex_extra[k] in (None, "", []):
            ex_extra[k] = v
    # A storefront score and its denominator belong to one observation. In
    # particular a newly hidden Slice score must not survive from an older row.
    platform = incoming.get("platform")
    extra = incoming.get("raw_extra") or {}
    observed = (incoming.get("rating") is not None or incoming.get("rating_count") is not None
                or (platform == "slice" and extra.get("rating_should_display") is False)
                or (platform == "menufy" and "rating_source" in extra)
                or (platform == "toast" and extra.get("rating_observed_at")))
    if platform in ("slice", "menufy", "toast", "beyondmenu") and observed:
        merged["rating"] = incoming.get("rating")
        merged["rating_count"] = incoming.get("rating_count")
        for key in ("rating_should_display", "rating_source", "menufy_rating_pct", "menufy_votes"):
            if key in extra:
                ex_extra[key] = extra[key]
    if platform == "toast":
        # A second card without a rating field cannot refresh the age of the first.
        source = incoming if observed else existing
        ex_extra["rating_observed_at"] = (source.get("raw_extra") or {}).get("rating_observed_at") or source.get("last_seen_at")
    merged["raw_extra"] = ex_extra
    return merged


# Provisional food-adjacent non-restaurant verticals that may still house a prepared-food counter
# (e.g. La Bodega bvid=67, Meijer Deli bvid=68, Kroger Sushi bvid=69, Sheetz bvid=100, Smokey's bvid=168).
# Intended only as a cross-source review shortlist; still includes plain grocery/c-store chains and needs
# refinement with cross-source agreement (Google Maps/Overture/UE) and menu/featured-item evidence.
DOORDASH_HYBRID_FOOD_COUNTER_BVIDS: frozenset[str] = frozenset({"67", "68", "69", "100", "168"})


def is_hybrid_food_counter_candidate(record: dict[str, Any]) -> bool:
    """Return True if an excluded non-restaurant store sits in a food-adjacent vertical worth cross-source review."""
    if record.get("is_restaurant") is not False:
        return False
    platform = str(record.get("platform") or "").lower()
    reason = str(record.get("classification_reason") or "").lower()
    bvid = str(record.get("business_vertical_id") or "").strip()

    if platform == "doordash":
        if bvid in DOORDASH_HYBRID_FOOD_COUNTER_BVIDS:
            return True
        if bvid and bvid not in ("0", "None"):
            return False
        return any(tok in reason for tok in ("convenience", "grocery", "alcohol"))

    if platform == "grubhub":
        return any(tok in reason for tok in ("convenience", "grocery", "alcohol"))

    if platform == "ubereats":
        return any(tok in reason for tok in ("convenience_feed", "alcohol_feed", "grocery"))

    return False
