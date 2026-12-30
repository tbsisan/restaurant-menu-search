"""Uber Eats browse-discovery adapter for MarketplaceBrowseEngine.

Extracts structured store records directly from Uber Eats' JSON API responses
(`/_p/api/getFeedV1`, `/_p/api/getSearchFeedV1`, `/_p/api/getFeedByIdV1`, and
`/_p/api/getSearchHomeV2`) without DOM card scraping.

Strategy for high restaurant recall + clean retail exclusion (Option 2):
1. Paginate `/feed` ("All stores") via humanized 'Show more' clicks so even
   untagged/niche restaurants are captured, while immediately tagging stores in
   retail homepage carousels (`MerchantCollectionSeeAllPlugin` + 'Stores near
   you') as non-restaurants.
2. Do a quick single-load pass over Uber Eats' non-restaurant sidebar feeds
   (`convenience_feed`, `shop_feed`, `alcohol_feed`, `pharmacy_feed`,
   `retail_feed`, `flowers_feed`, `pet_supplies_feed`, `baby_feed`,
   `personal_care_feed`, `electronics_feed`) to build an exact `storeUuid`
   exclusion set for any retail/convenience/liquor stores mixed into `/feed`.
3. Browse restaurant homepage "See all" collections (`Popular in your
   area`, `National favorites`, `Under $2 Delivery Fee`, `Late Night Cravings`,
   `Offers for late night`, etc.).
4. Browse all food cuisines via `/search?pl=...&q=<Cuisine>&vertical=RESTAURANTS`,
   which Uber Eats filters toward restaurants and enriches with
   branch-disambiguated names and preview dishes.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from .adapter import MarketplaceAdapter
from .models import DiscoveredStore, PageInterruption, SurfaceTarget, is_walgreens_storefront, utc_now_iso

if TYPE_CHECKING:
    from .engine import MarketplaceBrowseEngine

UBEREATS_BASE = "https://www.ubereats.com"

# Non-restaurant Uber Eats sidebar feeds (used to tag exact non-restaurant storeUuids).
DEFAULT_EXCLUSION_FEEDS: tuple[tuple[str, str], ...] = (
    ("convenience_feed", "Convenience"),
    ("shop_feed", "Grocery"),
    ("alcohol_feed", "Alcohol"),
    ("pharmacy_feed", "Health"),
    ("retail_feed", "Retail"),
    ("flowers_feed", "Flowers"),
    ("pet_supplies_feed", "Pet"),
    ("baby_feed", "Baby"),
    ("personal_care_feed", "Personal Care"),
    ("electronics_feed", "Electronics"),
)

# Carousel plugins on /feed that are purely retail/grocery/flowers.
RETAIL_CAROUSEL_PLUGINS: frozenset[str] = frozenset(
    {
        "MerchantCollectionSeeAllPlugin",
        "FeaturedStoresSeeAllPlugin",
    }
)

# Homepage carousel plugins that mix CVS/7-Eleven/Speedway/Walgreens with restaurants;
# we still read their cards on /feed (cleaned by the sidebar exclusion pass), but skip
# spending extra "See all" surface hops on them.
MIXED_SEE_ALL_PLUGINS: frozenset[str] = frozenset(
    {
        "PromotedRestaurantsIGSeeAllPlugin",
        "TBCMiniStores",
        "QuickEatsIGSeeAllPlugin",
    }
)

# Keywords indicating a carousel or shortcut is strictly non-restaurant retail/grocery/convenience.
# Do NOT include generic promo words ("offers", "deals") here, because restaurant promo carousels
# like "Today's offers" and "Offers for late night" contain real restaurants.
NON_RESTAURANT_LABEL_KEYWORDS: tuple[str, ...] = (
    "grocer",
    "retail",
    "flower",
    "floral",
    "apparel",
    "shoes",
    "convenience",
    "quick essentials",
    "household",
    "essentials",
    "pharmacy",
    "drugstore",
    "alcohol",
    "liquor",
    "beer",
    "wine",
    "spirits",
    "pet ",
    "pets",
    "pet supplies",
    "baby",
    "personal care",
    "electronics",
    "gift",
    "beauty",
    "health &",
    "health and",
    "office",
    "hardware",
    "stores near you",
)

# Generic promo/deal labels to skip when building cuisine shortcuts or mixed See All surfaces
# (without falsely marking stores inside them as non-restaurants).
SKIP_PROMO_SURFACE_KEYWORDS: tuple[str, ...] = (
    "latest deals",
    "featured deals",
    "today's offers",
    "today’s offers",
    "most loved deals",
)

# Supplementary restaurant cuisines searched under vertical=RESTAURANTS in addition to
# Uber Eats' dynamic top-bar shortcuts and getSearchHomeV2 categories.
SUPPLEMENTARY_RESTAURANT_CUISINES: tuple[str, ...] = (
    "Chinese",
    "Thai",
    "Indian",
    "Japanese",
    "Sushi",
    "Korean",
    "Vietnamese",
    "Mediterranean",
    "Middle Eastern",
    "Greek",
    "Halal",
    "Steak",
    "Chicken",
    "Coney Island",
    "Diner",
    "Deli",
    "Soup",
    "Ramen",
    "Noodles",
    "Boba",
    "Dessert",
    "Vegan",
    "Vegetarian",
    "Soul Food",
    "Caribbean",
)


def decode_pl_param(pl: str | None) -> dict[str, Any]:
    """Decode Uber Eats' base64/URL-encoded `pl` location query parameter."""
    if not pl:
        return {}
    try:
        raw = unquote(pl).strip()
        pad = "=" * ((4 - len(raw) % 4) % 4)
        decoded = base64.b64decode(raw + pad).decode("utf-8", errors="replace")
        text = unquote(decoded)
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _extract_address_tokens(address: str) -> tuple[str, str | None]:
    parts = [p.strip() for p in address.split(",") if p.strip()]
    city = parts[0] if parts else address.strip()
    state = None
    if len(parts) >= 2:
        # Take leading 2-letter state or region token (e.g. "MI" from "MI 48195" or "MI")
        m = re.match(r"^([A-Za-z]{2,})\b", parts[1])
        if m and m.group(1).upper() not in ("USA", "US", "UNITED"):
            state = m.group(1)
    return city, state


def _matches_existing_feed_location(
    address: str,
    pl_info: dict[str, Any],
    header_txt: str,
    saved_location: dict[str, Any] | None = None,
) -> str | None:
    """Return a match label if the current /feed `pl` already matches `address`."""
    first_token, state_token = _extract_address_tokens(address)
    pl_addr = str(pl_info.get("address") or "").strip()

    # 1. Checkpoint match: Uber Places often snaps a city query to a nearby landmark
    #    whose short name doesn't contain the city token (e.g. "Shisha Wholesale USA"
    #    for "Wayne, MI 48184, USA"). Trust the saved checkpoint when target address
    #    and place reference / coordinates agree.
    if isinstance(saved_location, dict):
        saved_addr = str(saved_location.get("address") or "").strip().lower()
        saved_pl = saved_location.get("pl_decoded") if isinstance(saved_location.get("pl_decoded"), dict) else {}
        if saved_addr and saved_addr == address.strip().lower() and saved_pl:
            cur_ref = str(pl_info.get("reference") or "").strip()
            saved_ref = str(saved_pl.get("reference") or "").strip()
            if cur_ref and saved_ref and cur_ref == saved_ref:
                return pl_addr or str(saved_pl.get("address") or first_token)
            cur_lat = _parse_float(pl_info.get("latitude"))
            cur_lon = _parse_float(pl_info.get("longitude"))
            sav_lat = _parse_float(saved_pl.get("latitude"))
            sav_lon = _parse_float(saved_pl.get("longitude"))
            if (
                cur_lat is not None
                and cur_lon is not None
                and sav_lat is not None
                and sav_lon is not None
                and abs(cur_lat - sav_lat) <= 0.02
                and abs(cur_lon - sav_lon) <= 0.02
            ):
                return pl_addr or str(saved_pl.get("address") or first_token)

    # 2. Text match against decoded `pl` address + page header
    combined_existing = f"{pl_addr} {header_txt or ''}"
    has_other_state = bool(
        state_token
        and re.search(r",\s*([A-Z]{2})\b", combined_existing)
        and not re.search(rf"\b{re.escape(state_token)}\b", combined_existing, flags=re.I)
    )
    if first_token.lower() in combined_existing.lower() and not has_other_state:
        return pl_addr or first_token
    return None
def _parse_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if num == num else None
    except (TypeError, ValueError):
        return None


def _parse_rating_count(raw: Any, accessibility_text: str = "") -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        m = re.search(r"(\d[\d,]*)", raw)
        if m:
            try:
                return int(m.group(1).replace(",", ""))
            except ValueError:
                pass
    if accessibility_text:
        m = re.search(r"based on (?:more than )?(\d[\d,]*)\s+review", accessibility_text, flags=re.I)
        if m:
            try:
                return int(m.group(1).replace(",", ""))
            except ValueError:
                pass
    return None


def _extract_text(obj: Any) -> str:
    if isinstance(obj, str):
        return obj.strip()
    if isinstance(obj, dict):
        txt = obj.get("text")
        if isinstance(txt, str):
            return txt.strip()
        if isinstance(txt, dict):
            return _extract_text(txt)
        acc = obj.get("accessibilityText")
        if isinstance(acc, str):
            return acc.strip()
    return ""


def _parse_plugin_from_action_url(action_url: str) -> str:
    if not action_url:
        return ""
    parsed = urlparse(action_url)
    qs = parse_qs(parsed.query)
    if qs.get("id"):
        return str(qs["id"][0]).strip()
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[0] == "feeds":
        return parts[1]
    return ""


def _deeplink_to_web_feed_url(action_url: str) -> str | None:
    """Convert ubereats://eatswebfeed?...&id=<plugin>&serializedRequestContext=<ctx> to HTTPS."""
    if not action_url:
        return None
    if action_url.startswith("https://") or action_url.startswith("http://"):
        return action_url
    if action_url.startswith("/"):
        return f"{UBEREATS_BASE}{action_url}"
    if not action_url.startswith("ubereats://"):
        return None
    parsed = urlparse(action_url)
    qs = parse_qs(parsed.query)
    plugin = (qs.get("id") or [""])[0].strip()
    if not plugin:
        return None
    ctx = (qs.get("serializedRequestContext") or [""])[0]
    if ctx:
        return f"{UBEREATS_BASE}/feeds/{plugin}?ctx={quote(ctx, safe='')}"
    return f"{UBEREATS_BASE}/feeds/{plugin}"


def is_non_restaurant_ubereats_label(label: str) -> bool:
    low = (label or "").strip().lower()
    if not low:
        return False
    if low == "health":
        return True
    return any(kw in low for kw in NON_RESTAURANT_LABEL_KEYWORDS)


def is_promo_or_mixed_surface_label(label: str) -> bool:
    low = (label or "").strip().lower()
    return any(kw in low for kw in SKIP_PROMO_SURFACE_KEYWORDS)


def _clean_store_url(action_url: str | None) -> str | None:
    if not action_url or not isinstance(action_url, str):
        return None
    url = action_url.strip()
    if not url:
        return None
    if url.startswith("/"):
        url = f"{UBEREATS_BASE}{url}"
    elif not url.startswith("http"):
        return None
    parsed = urlparse(url)
    if not parsed.path.startswith("/store/"):
        return None
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def _pick_image_url(store: dict[str, Any]) -> str | None:
    img = store.get("image")
    if isinstance(img, dict):
        items = img.get("items")
        if isinstance(items, list) and items:
            # Prefer a medium-resolution image (~550-750px) when available
            best = None
            for it in items:
                if isinstance(it, dict) and it.get("url"):
                    w = it.get("width") or 0
                    if 450 <= w <= 850:
                        return str(it["url"]).strip()
                    if best is None:
                        best = str(it["url"]).strip()
            return best
        if isinstance(img.get("url"), str) and img["url"].strip():
            return img["url"].strip()
    return None


def _extract_endorsement_badges(store: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for end in store.get("endorsements") or []:
        if not isinstance(end, dict):
            continue
        btype = (((end.get("viewData") or {}).get("metadata") or {}).get("badge_type"))
        if isinstance(btype, str) and btype.strip():
            out.append(btype.strip())
    return out


def _extract_signpost_texts(store: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for sp in store.get("signposts") or []:
        if isinstance(sp, dict):
            txt = str(sp.get("text") or "").strip()
            if txt:
                out.append(txt)
    return out


def _normalize_ubereats_store(
    store: dict[str, Any],
    *,
    surface_label: str,
    dishes: list[dict[str, Any]] | None = None,
    forced_non_restaurant_reason: str | None = None,
    verified_restaurants_vertical: bool = False,
) -> DiscoveredStore | None:
    if not isinstance(store, dict):
        return None
    uuid = str(store.get("storeUuid") or store.get("uuid") or "").strip()
    name = _extract_text(store.get("title"))
    if not uuid or not name:
        return None

    store_url = _clean_store_url(store.get("actionUrl"))

    mm = store.get("mapMarker") if isinstance(store.get("mapMarker"), dict) else {}
    lat = _parse_float(mm.get("latitude"))
    lng = _parse_float(mm.get("longitude"))

    tracking = store.get("tracking") if isinstance(store.get("tracking"), dict) else {}
    meta_info = tracking.get("metaInfo") if isinstance(tracking.get("metaInfo"), dict) else {}
    store_payload = tracking.get("storePayload") if isinstance(tracking.get("storePayload"), dict) else {}

    rating_obj = store.get("rating") if isinstance(store.get("rating"), dict) else {}
    rating_info = store_payload.get("ratingInfo") if isinstance(store_payload.get("ratingInfo"), dict) else {}
    rating = _parse_float(rating_info.get("storeRatingScore"))
    if rating is None:
        rating = _parse_float(rating_obj.get("text"))
    if rating is not None:
        rating = round(rating, 2)
    rating_count = _parse_rating_count(
        rating_info.get("ratingCount"),
        str(rating_obj.get("accessibilityText") or ""),
    )

    # Availability & delivery status
    is_orderable = store_payload.get("isOrderable")
    avail_state = str(store_payload.get("storeAvailablityState") or "").strip() or None
    delivery_avail = False if avail_state == "TOO_FAR_TO_DELIVER" else True

    # ETA
    eta_str = None
    etd_info = store_payload.get("etdInfo") if isinstance(store_payload.get("etdInfo"), dict) else {}
    eta_range = etd_info.get("dropoffETARange") if isinstance(etd_info.get("dropoffETARange"), dict) else {}
    if eta_range.get("min") is not None and eta_range.get("max") is not None:
        eta_str = f"{eta_range['min']}-{eta_range['max']} min"
    else:
        for m in store.get("meta") or []:
            if isinstance(m, dict) and m.get("badgeType") == "ETD":
                txt = str(m.get("text") or "").strip()
                if txt and "unavailable" not in txt.lower():
                    eta_str = txt
                    break

    # Next open time hint from meta2 (e.g., "Opens 8:00 AM • Schedule ahead" / "Available at 6:00 AM")
    next_open_time = None
    for m2 in store.get("meta2") or []:
        if isinstance(m2, dict):
            txt = str(m2.get("text") or "").strip()
            if txt and any(w in txt.lower() for w in ("opens", "available at", "available ")):
                next_open_time = txt
                break

    # Preview dishes on getSearchFeedV1 REGULAR_STORE_WITH_ITEMS
    featured_items: list[dict[str, Any]] = []
    for d in (dishes or [])[:10]:
        if isinstance(d, dict) and d.get("title"):
            featured_items.append(
                {
                    "card_id": str(d["dishUuid"]).strip() if d.get("dishUuid") else None,
                    "name": str(d["title"]).strip(),
                    "price": str(d["price"]).strip() if d.get("price") else None,
                }
            )

    # Walgreens can appear even in the restaurant vertical with no retail tags.
    if not forced_non_restaurant_reason and is_walgreens_storefront(name):
        forced_non_restaurant_reason = "non_restaurant_name:pharmacy"
    if forced_non_restaurant_reason:
        is_restaurant = False
        classification_reason = forced_non_restaurant_reason
        is_retail_flag = True
        primary_vertical = forced_non_restaurant_reason.split(":", 1)[-1].upper()
    elif verified_restaurants_vertical:
        is_restaurant = True
        classification_reason = "vertical_restaurants"
        is_retail_flag = False
        primary_vertical = "RESTAURANT"
    else:
        is_restaurant = True
        classification_reason = "feed_default"
        is_retail_flag = False
        vtype = str(meta_info.get("verticalType") or "").strip()
        primary_vertical = vtype if vtype and vtype.upper() != "UNKNOWN" else "UNKNOWN"

    # Extract optional branch hint if search title carries "(12841 Michigan Ave)"
    branch_title = name if ("(" in name and ")" in name) else None
    ts = utc_now_iso()

    return DiscoveredStore(
        platform="ubereats",
        store_id=uuid,
        name=name,
        store_url=store_url,
        latitude=lat,
        longitude=lng,
        rating=rating,
        rating_count=rating_count,
        delivery_available=delivery_avail,
        is_currently_available=bool(is_orderable) if isinstance(is_orderable, bool) else None,
        next_open_time=next_open_time,
        eta_str=eta_str,
        image_url=_pick_image_url(store),
        featured_items=featured_items,
        is_restaurant=is_restaurant,
        classification_reason=classification_reason,
        is_retail_flag=is_retail_flag,
        business_vertical_id=primary_vertical,
        primary_vertical_id=primary_vertical,
        primary_vertical_ids=[primary_vertical] if primary_vertical != "UNKNOWN" else [],
        uri_prefix="store",
        discovered_via=[surface_label],
        first_seen_at=ts,
        last_seen_at=ts,
        raw_extra={
            "availability_state": avail_state,
            "endorsements": _extract_endorsement_badges(store),
            "signposts": _extract_signpost_texts(store),
            "branch_title": branch_title,
            "is_store_opening_soon": store.get("isStoreOpeningSoon"),
        },
    )


def extract_ubereats_stores(
    payload: Any,
    *,
    url: str = "",
    surface_label: str = "homepage",
) -> list[DiscoveredStore]:
    """Extract normalized stores from Uber Eats getFeedV1 / getSearchFeedV1 / getFeedByIdV1 JSON."""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return []

    is_exclusion_surface = surface_label.startswith("exclude:")
    excl_feed_id = surface_label.split(":", 1)[1] if is_exclusion_surface else ""
    verified_restaurants = surface_label.startswith("cuisine:") or surface_label.startswith("see_all:")

    stores: list[DiscoveredStore] = []
    seen_uuids_in_payload: set[str] = set()

    def _add(
        st_obj: dict[str, Any],
        *,
        dishes: list[dict[str, Any]] | None = None,
        forced_reason: str | None = None,
        verified_rest: bool = False,
        via_label: str = surface_label,
    ) -> None:
        rec = _normalize_ubereats_store(
            st_obj,
            surface_label=via_label,
            dishes=dishes,
            forced_non_restaurant_reason=forced_reason,
            verified_restaurants_vertical=verified_rest,
        )
        if rec is None:
            return
        # Allow both a non-restaurant carousel signal and a regular card in same payload
        # (storage merge will keep non-restaurant sticky), but avoid exact duplicates.
        dedupe_key = f"{rec.store_id}:{rec.is_restaurant}:{rec.classification_reason}"
        if dedupe_key in seen_uuids_in_payload:
            return
        seen_uuids_in_payload.add(dedupe_key)
        stores.append(rec)

    feed_items = data.get("feedItems")
    if isinstance(feed_items, list):
        for item in feed_items:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "")

            if itype in ("REGULAR_STORE", "MINI_STORE") and isinstance(item.get("store"), dict):
                _add(
                    item["store"],
                    forced_reason=f"non_restaurant_vertical:{excl_feed_id}" if is_exclusion_surface else None,
                    verified_rest=verified_restaurants and not is_exclusion_surface,
                )
            elif itype == "REGULAR_STORE_WITH_ITEMS" and isinstance(item.get("store"), dict):
                _add(
                    item["store"],
                    dishes=item.get("dishes") if isinstance(item.get("dishes"), list) else None,
                    forced_reason=f"non_restaurant_vertical:{excl_feed_id}" if is_exclusion_surface else None,
                    verified_rest=verified_restaurants and not is_exclusion_surface,
                )
            elif itype == "REGULAR_CAROUSEL" and isinstance(item.get("carousel"), dict):
                car = item["carousel"]
                hdr = car.get("header") if isinstance(car.get("header"), dict) else {}
                title = _extract_text(hdr.get("title"))
                cta = hdr.get("callToAction") if isinstance(hdr.get("callToAction"), dict) else {}
                plugin = _parse_plugin_from_action_url(str(cta.get("actionUrl") or cta.get("link") or ""))
                car_is_retail = (
                    is_exclusion_surface
                    or plugin in RETAIL_CAROUSEL_PLUGINS
                    or is_non_restaurant_ubereats_label(title)
                )
                forced = None
                if is_exclusion_surface:
                    forced = f"non_restaurant_vertical:{excl_feed_id}"
                elif car_is_retail:
                    forced = f"non_restaurant_carousel:{title or plugin or 'retail'}"
                for st_obj in car.get("stores") or []:
                    if isinstance(st_obj, dict):
                        _add(
                            st_obj,
                            forced_reason=forced,
                            verified_rest=verified_restaurants and not car_is_retail,
                        )
            elif itype == "FEATURED_STORES" and isinstance(item.get("payload"), dict):
                p = item["payload"]
                hdr = p.get("header") if isinstance(p.get("header"), dict) else {}
                title = _extract_text(hdr.get("title"))
                forced = (
                    f"non_restaurant_vertical:{excl_feed_id}"
                    if is_exclusion_surface
                    else f"non_restaurant_carousel:{title or 'featured_stores'}"
                )
                for st_obj in p.get("stores") or []:
                    if isinstance(st_obj, dict):
                        _add(st_obj, forced_reason=forced, verified_rest=False)

    # Fallback: storesMap if ever populated
    smap = data.get("storesMap")
    if isinstance(smap, dict):
        for st_obj in smap.values():
            if isinstance(st_obj, dict):
                _add(
                    st_obj,
                    forced_reason=f"non_restaurant_vertical:{excl_feed_id}" if is_exclusion_surface else None,
                    verified_rest=verified_restaurants and not is_exclusion_surface,
                )

    return stores


class UberEatsBrowseAdapter(MarketplaceAdapter):
    """Uber Eats implementation of MarketplaceAdapter."""

    platform_name = "ubereats"
    home_url = "https://www.ubereats.com/"
    supports_tab_recycle = True

    def __init__(
        self,
        *,
        include_exclusion_feeds: bool = True,
        include_supplementary_cuisines: bool = True,
    ) -> None:
        self.include_exclusion_feeds = include_exclusion_feeds
        self.include_supplementary_cuisines = include_supplementary_cuisines
        self._pl_param: str | None = None
        self._last_has_more: bool | None = None
        self._last_offset: int | None = None
        self._sidebar_exclusion_feeds: list[tuple[str, str]] = []
        self._cuisine_shortcuts: list[tuple[str, str]] = []  # (label, query_val)
        self._search_home_categories: list[str] = []
        self._restaurant_see_all: list[tuple[str, str, str]] = []  # (title, plugin, web_url)

    def should_capture_response(self, url: str, resource_type: str, content_type: str) -> bool:
        low_url = url.lower()
        if "ubereats.com" not in low_url:
            return False
        ct = (content_type or "").lower()
        if resource_type not in ("fetch", "xhr") or "json" not in ct:
            return False
        return any(
            hint in low_url
            for hint in (
                "/_p/api/getfeedv1",
                "/_p/api/getsearchfeedv1",
                "/_p/api/getfeedbyidv1",
                "/_p/api/getsearchhomev2",
            )
        )

    def _capture_metadata_from_payload(self, url: str, parsed: Any) -> None:
        if not isinstance(parsed, dict):
            return
        data = parsed.get("data")
        if not isinstance(data, dict):
            return
        low_url = url.lower()

        # Capture pagination meta (only from feed/search responses, not getSearchHomeV2)
        if any(ep in low_url for ep in ("getfeedv1", "getsearchfeedv1", "getfeedbyidv1")):
            meta = data.get("meta")
            if isinstance(meta, dict):
                if isinstance(meta.get("hasMore"), bool):
                    self._last_has_more = meta["hasMore"]
                if isinstance(meta.get("offset"), int):
                    self._last_offset = meta["offset"]

        # Extract pl location blob from cacheKey if we don't have it yet
        cache_key = data.get("cacheKey")
        if isinstance(cache_key, str) and "/" in cache_key and not self._pl_param:
            candidate = cache_key.split("/", 1)[0].strip()
            if len(candidate) > 20 and candidate.startswith("JT"):
                self._pl_param = candidate

        # Extract sidebar non-restaurant feeds & top-bar cuisine shortcuts from feedHeader
        fh = data.get("feedHeader")
        if isinstance(fh, dict) and isinstance(fh.get("headerFeedItems"), list):
            for hitem in fh["headerFeedItems"]:
                if not isinstance(hitem, dict):
                    continue
                sfp = (hitem.get("payload") or {}).get("sortAndFiltersPayload")
                if not isinstance(sfp, dict):
                    continue
                sf_type = str(sfp.get("type") or "")
                for grp in sfp.get("sortAndFilters") or []:
                    for val in (grp.get("values") or []) if isinstance(grp, dict) else []:
                        for opt in (val.get("options") or []) if isinstance(val, dict) else []:
                            if not isinstance(opt, dict):
                                continue
                            label = _extract_text(opt.get("title")) or str(opt.get("value") or "").strip()
                            action = opt.get("action") if isinstance(opt.get("action"), dict) else {}

                            if sf_type == "multiVerticalDesktopSidebar":
                                gfa = action.get("getFeedAction")
                                if isinstance(gfa, dict):
                                    fid = str(gfa.get("feedID") or "").strip()
                                    if fid and fid not in ("offershub",) and not any(
                                        x[0] == fid for x in self._sidebar_exclusion_feeds
                                    ):
                                        self._sidebar_exclusion_feeds.append((fid, label or fid))

                            elif sf_type == "cuisines":
                                qval = str(opt.get("value") or label).strip()
                                if action.get("type") == "deepLinkAction":
                                    continue
                                if label and qval and not is_non_restaurant_ubereats_label(label):
                                    if not any(x[0].lower() == label.lower() for x in self._cuisine_shortcuts):
                                        self._cuisine_shortcuts.append((label, qval))

        # Extract pure-restaurant "See all" carousels from /feed getFeedV1
        if "getfeedv1" in low_url and isinstance(data.get("feedItems"), list):
            for item in data["feedItems"]:
                if not isinstance(item, dict) or item.get("type") != "REGULAR_CAROUSEL":
                    continue
                car = item.get("carousel") if isinstance(item.get("carousel"), dict) else {}
                hdr = car.get("header") if isinstance(car.get("header"), dict) else {}
                title = _extract_text(hdr.get("title"))
                cta = hdr.get("callToAction") if isinstance(hdr.get("callToAction"), dict) else {}
                raw_link = str(cta.get("actionUrl") or cta.get("link") or "").strip()
                plugin = _parse_plugin_from_action_url(raw_link)
                web_url = _deeplink_to_web_feed_url(raw_link)
                if not title or not web_url:
                    continue
                if plugin in RETAIL_CAROUSEL_PLUGINS or plugin in MIXED_SEE_ALL_PLUGINS:
                    continue
                if is_non_restaurant_ubereats_label(title) or is_promo_or_mixed_surface_label(title):
                    continue
                if not any(x[0].lower() == title.lower() for x in self._restaurant_see_all):
                    self._restaurant_see_all.append((title, plugin, web_url))

        # Extract getSearchHomeV2 RESTAURANTS categories
        if "getsearchhomev2" in low_url:
            vshr = data.get("verticalSearchHomeResults")
            if isinstance(vshr, dict):
                rest_cats = vshr.get("RESTAURANTS") or vshr.get("ALL") or []
                for entry in rest_cats:
                    if not isinstance(entry, dict) or entry.get("type") == "sectionTitle":
                        continue
                    title = str(entry.get("titleTerm") or entry.get("title") or "").strip()
                    if (
                        title
                        and not is_non_restaurant_ubereats_label(title)
                        and not is_promo_or_mixed_surface_label(title)
                    ):
                        if title.lower() not in {c.lower() for c in self._search_home_categories}:
                            self._search_home_categories.append(title)

    def parse_response(
        self,
        url: str,
        content_type: str,
        body_bytes: bytes,
        *,
        surface_label: str,
    ) -> list[DiscoveredStore]:
        try:
            parsed = json.loads(body_bytes.decode("utf-8", errors="replace"))
        except Exception:
            return []
        self._capture_metadata_from_payload(url, parsed)
        if "getsearchhomev2" in url.lower():
            return []
        return extract_ubereats_stores(parsed, url=url, surface_label=surface_label)

    def should_scroll_surface(self, target: SurfaceTarget) -> bool:
        # Whenever Uber Eats' latest feed/search response explicitly reports hasMore=False,
        # all items on this surface are already downloaded; skip further scrolling.
        if self._last_has_more is False:
            return False
        return True

    def reconcile_stores(self, stores: dict[str, dict[str, Any]]) -> int:
        """Propagate non-restaurant retail brand names across duplicate chain branches on /feed.

        Sidebar exclusion feeds (e.g. retail_feed, shop_feed) often return only the closest
        branch of a retail chain like Family Dollar, Five Below, Lowe's, or Sally Beauty,
        while /feed 'All stores' lists additional branches with different storeUuids.
        Only unverified 'feed_default' stores are reconciled; stores verified via
        vertical=RESTAURANTS or restaurant-only collections are never flipped.
        """
        def _base_name(raw: str) -> str:
            cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", (raw or "").strip())
            return re.sub(r"\s+", " ", cleaned).strip().lower()

        excluded_names: set[str] = set()
        for rec in stores.values():
            if not rec.get("is_restaurant", True):
                bn = _base_name(str(rec.get("name") or ""))
                if len(bn) >= 3:
                    excluded_names.add(bn)
        if not excluded_names:
            return 0

        flipped = 0
        for rec in stores.values():
            if not rec.get("is_restaurant", True):
                continue
            if rec.get("classification_reason") != "feed_default":
                continue
            bn = _base_name(str(rec.get("name") or ""))
            if bn in excluded_names:
                rec["is_restaurant"] = False
                rec["is_retail_flag"] = True
                rec["classification_reason"] = "non_restaurant_chain_match"
                flipped += 1
        return flipped

    def detect_interruption(
        self,
        url: str,
        title: str,
        body_text: str,
        last_status: int | None,
    ) -> PageInterruption | None:
        low_url = (url or "").lower()
        low_title = (title or "").lower()
        low_body = (body_text or "")[:3000].lower()

        if last_status == 429:
            return PageInterruption(
                kind="rate_limited",
                detail="Received HTTP 429 from Uber Eats",
                url=url,
                status_code=429,
            )

        challenge_markers = (
            "verify you are human",
            "are you a robot",
            "unusual traffic",
            "arkose",
            "funcaptcha",
            "just a moment",
            "attention required",
            "access denied",
            "security check",
            "press & hold",
            "press and hold",
            "complete the puzzle",
        )
        if any(m in low_title or m in low_body for m in challenge_markers):
            return PageInterruption(
                kind="challenge",
                detail=f"Anti-bot/CAPTCHA challenge detected on Uber Eats (title={title!r})",
                url=url,
                status_code=last_status,
            )

        if last_status == 403 and "ubereats.com" in low_url:
            return PageInterruption(
                kind="blocked",
                detail=f"HTTP 403 block on {url}",
                url=url,
                status_code=403,
            )

        if "auth.uber.com" in low_url or "/login-redirect" in urlparse(low_url).path:
            return PageInterruption(
                kind="login_required",
                detail="Redirected to Uber Eats sign-in page",
                url=url,
                status_code=last_status,
            )

        return None

    async def dismiss_known_blockers(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[str]:
        dismissed: list[str] = []
        for sel in (
            'button[aria-label="Close savings banner"]',
            'div[role="dialog"] button[aria-label="Close"]',
            'div[role="dialog"] button:has-text("No thanks")',
            'div[role="dialog"] button:has-text("Not now")',
            'div[role="dialog"] button:has-text("Accept")',
            '#onetrust-accept-btn-handler',
        ):
            btn = page.locator(sel).first
            try:
                if await btn.is_visible():
                    dialog = page.locator('div[role="dialog"]').first
                    dtxt = (await dialog.inner_text()) if await dialog.is_visible() else ""
                    if any(w in dtxt.lower() for w in ("human", "captcha", "verify", "robot", "puzzle", "hold")):
                        continue
                    await engine.human_click_locator(page, btn)
                    dismissed.append(sel)
                    await engine.pacer.sleep_seconds(0.8, context="blocker_dismiss")
                    break
            except Exception:
                continue
        return dismissed

    def _extract_pl_from_url(self, url: str) -> str | None:
        qs = parse_qs(urlparse(url).query)
        pl = (qs.get("pl") or [""])[0].strip()
        return pl or None

    async def set_location(
        self, page: Any, address: str, engine: "MarketplaceBrowseEngine"
    ) -> dict[str, Any]:
        """Enter the delivery address on Uber Eats landing page and land on /feed."""
        # When reusing a warmed profile for a fresh run on a new anchor, clear ONLY the
        # saved location/mode cookies so Uber Eats opens the landing address picker in
        # delivery mode instead of redirecting to an old anchor's /feed (preserving all
        # anti-bot and session cookies).
        if not engine.storage.state.get("location_result"):
            for cname in ("uev2.loc", "uev2.diningMode"):
                try:
                    await page.context.clear_cookies(name=cname)
                except Exception:
                    pass

        await page.goto(self.home_url, wait_until="domcontentloaded", timeout=60000)
        await engine.pacer.sleep_seconds(max(3.5, engine.pacer.sample_nav_settle()), context="nav_settle")
        await engine.check_interruption(page)
        await self.dismiss_known_blockers(page, engine)

        first_token, state_token = _extract_address_tokens(address)
        if "/feed" in page.url:
            await engine.drain_responses()
            pl = self._extract_pl_from_url(page.url)
            if pl:
                self._pl_param = pl
            pl_info = decode_pl_param(self._pl_param)
            header_txt = await page.evaluate("() => (document.querySelector('header')?.innerText || '').slice(0, 600)")
            saved_loc = engine.storage.state.get("location_result")
            matched = _matches_existing_feed_location(address, pl_info, header_txt, saved_loc)
            if matched:
                return {
                    "address": address,
                    "matched_existing": matched,
                    "pl_decoded": pl_info,
                    "has_pl": bool(self._pl_param),
                    "url": page.url,
                }
            # Open address modal on /feed if switching to a different address, or clear location cookies & reload landing
            modal_opened = False
            for opener_sel in (
                'header a[href*="address"]',
                'header button[data-testid*="location" i]',
                'header button[aria-label*="address" i]',
            ):
                opener = page.locator(opener_sel).first
                try:
                    if await opener.is_visible():
                        await engine.human_click_locator(page, opener)
                        await engine.pacer.sleep_seconds(1.2, context="address_modal_open")
                        modal_opened = True
                        break
                except Exception:
                    continue
            if not modal_opened:
                for cname in ("uev2.loc", "uev2.diningMode"):
                    try:
                        await page.context.clear_cookies(name=cname)
                    except Exception:
                        pass
                await page.goto(self.home_url, wait_until="domcontentloaded", timeout=60000)
                await engine.pacer.sleep_seconds(max(3.0, engine.pacer.sample_nav_settle()), context="nav_settle")
                await engine.check_interruption(page)
                await self.dismiss_known_blockers(page, engine)

        input_selectors = (
            'input[placeholder*="Enter your address" i]',
            'input[aria-label*="Enter your address" i]',
            'input[placeholder*="delivery address" i]',
            'input[aria-label*="delivery address" i]',
            '#seo-address-entry-input',
            'input[placeholder*="Search for an address" i]',
            'input[role="combobox"]:not([placeholder*="Uber Eats" i]):not([aria-label*="Uber Eats" i])',
        )
        addr_input = None
        for sel in input_selectors:
            loc = page.locator(sel).first
            try:
                await loc.wait_for(state="visible", timeout=5000)
                addr_input = loc
                break
            except Exception:
                continue
        if addr_input is None:
            raise RuntimeError(f"Could not find Uber Eats address input on {page.url}")

        # Keep full address (including state & country) so autocomplete stays in the requested market.
        await engine.human_type_locator(page, addr_input, address.strip())
        await engine.pacer.sleep_seconds(2.5, context="autocomplete_wait")

        # Prefer autocomplete options matching BOTH city and state tokens!
        option_selectors: list[str] = []
        if state_token:
            option_selectors.extend(
                [
                    f'div[data-ref="search-results"] li[role="option"]:has-text("{first_token}"):has-text("{state_token}")',
                    f'ul[role="listbox"] li[role="option"]:has-text("{first_token}"):has-text("{state_token}")',
                    f'[role="option"]:has-text("{first_token}"):has-text("{state_token}")',
                ]
            )
        option_selectors.extend(
            [
                f'div[data-ref="search-results"] li[role="option"]:has-text("{first_token}")',
                f'ul[role="listbox"] li[role="option"]:has-text("{first_token}")',
                f'[role="option"]:has-text("{first_token}")',
                'div[data-ref="search-results"] li[role="option"]',
                '[role="option"]',
            ]
        )
        clicked_option = None
        for sel in option_selectors:
            opt = page.locator(sel).first
            try:
                await opt.wait_for(state="visible", timeout=2500)
                clicked_option = (
                    (await opt.get_attribute("aria-label"))
                    or (await opt.inner_text())
                    or ""
                ).strip().replace("\n", ", ")
                await engine.human_click_locator(page, opt)
                break
            except Exception:
                continue

        if clicked_option is None:
            await page.keyboard.press("ArrowDown")
            await engine.pacer.sleep_seconds(0.35, context="address_key")
            await page.keyboard.press("Enter")
            clicked_option = "(keyboard_enter)"

        await engine.pacer.sleep_seconds(1.5, context="address_select_settle")

        # Click "Search here" / "Find Food" submit button if still on landing page
        for submit_sel in (
            'button:has-text("Search here")',
            'button:has-text("Find Food")',
            'button[aria-label="Search"]',
            'button[type="submit"]',
        ):
            if "/feed" in page.url:
                break
            btn = page.locator(submit_sel).first
            try:
                if await btn.is_visible():
                    await engine.human_click_locator(page, btn)
                    break
            except Exception:
                continue

        for _ in range(25):
            if "/feed" in page.url:
                break
            await asyncio.sleep(1.0)

        await engine.pacer.sleep_seconds(max(4.0, engine.pacer.sample_nav_settle()), context="home_hydrate")
        await engine.check_interruption(page)
        await self.dismiss_known_blockers(page, engine)
        await engine.drain_responses()

        pl = self._extract_pl_from_url(page.url)
        if pl:
            self._pl_param = pl

        if "/feed" not in page.url:
            raise RuntimeError(f"Failed to reach Uber Eats /feed after setting address; url={page.url}")

        pl_info = decode_pl_param(self._pl_param)
        resolved_text = f"{clicked_option} {pl_info.get('address') or ''}"
        if state_token and not re.search(rf"\b{re.escape(state_token)}\b", resolved_text, flags=re.I):
            raise RuntimeError(
                f"Uber Eats resolved to wrong region for {address!r}: suggestion={clicked_option!r}, "
                f"pl={pl_info!r}, url={page.url}"
            )

        return {
            "address": address,
            "selected_suggestion": clicked_option,
            "pl_decoded": pl_info,
            "has_pl": bool(self._pl_param),
            "url": page.url,
        }

    def _build_home_feed_url(self) -> str:
        params: list[tuple[str, str]] = [("diningMode", "DELIVERY")]
        if self._pl_param:
            params.append(("pl", self._pl_param))
        return f"{UBEREATS_BASE}/feed?{urlencode(params)}"

    def _build_restaurant_search_url(self, query: str) -> str:
        params: list[tuple[str, str]] = []
        if self._pl_param:
            params.append(("pl", self._pl_param))
        params.append(("q", query))
        params.append(("vertical", "RESTAURANTS"))
        return f"{UBEREATS_BASE}/search?{urlencode(params)}"

    async def discover_surfaces(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[SurfaceTarget]:
        """Discover /feed, sidebar exclusion feeds, pure-restaurant See All feeds, and vertical=RESTAURANTS cuisines."""
        if not self._pl_param:
            pl = self._extract_pl_from_url(page.url)
            if pl:
                self._pl_param = pl

        # Also harvest DOM "See all" links as a secondary source of exact HTTPS hrefs
        try:
            dom_see_all = await page.evaluate(
                """() => Array.from(document.querySelectorAll('a[aria-label]'))
                .filter(a => /^see all /i.test(a.getAttribute('aria-label') || ''))
                .map(a => ({
                    aria: a.getAttribute('aria-label') || '',
                    href: a.getAttribute('href') || '',
                }))"""
            )
        except Exception:
            dom_see_all = []

        dom_see_all_by_title: dict[str, str] = {}
        for row in dom_see_all or []:
            aria = str(row.get("aria") or "").strip()
            href = str(row.get("href") or "").strip()
            title = re.sub(r"^see all\s+", "", aria, flags=re.I).strip()
            if title and href.startswith("/feeds/"):
                dom_see_all_by_title[title.lower()] = f"{UBEREATS_BASE}{href}"

        targets: list[SurfaceTarget] = [
            SurfaceTarget(
                surface_id="homepage",
                kind="homepage",
                label="Uber Eats /feed (All stores)",
                url=self._build_home_feed_url(),
                href="/feed",
            )
        ]
        seen_ids: set[str] = {"homepage"}

        # 1. Non-restaurant sidebar exclusion feeds (quick 1-page sweep when hasMore=False)
        if self.include_exclusion_feeds:
            excl_feeds = list(self._sidebar_exclusion_feeds) or list(DEFAULT_EXCLUSION_FEEDS)
            for fid, label in excl_feeds:
                sid = f"exclude:{fid}"
                if sid in seen_ids:
                    continue
                seen_ids.add(sid)
                targets.append(
                    SurfaceTarget(
                        surface_id=sid,
                        kind="exclusion",
                        label=f"Exclude vertical: {label}",
                        url=f"{UBEREATS_BASE}/feeds/{fid}",
                        href=f"/feeds/{fid}",
                    )
                )

        # 2. Food cuisines searched under vertical=RESTAURANTS
        cuisine_queries: list[tuple[str, str]] = []
        seen_norm: set[str] = set()

        def _canonical_cuisine_key(text: str) -> str:
            low = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
            aliases = {
                "desserts": "dessert",
                "sandwiches": "sandwich",
                "smoothies": "smoothie",
                "salads": "salad",
                "bubble tea": "boba",
                "breakfast and brunch": "breakfast",
                "ice cream and frozen yogurt": "ice cream",
                "barbecue": "bbq",
            }
            return aliases.get(low, low)

        def _add_cuisine(label: str, query_val: str) -> None:
            norm = _canonical_cuisine_key(label)
            qnorm = _canonical_cuisine_key(query_val)
            if not norm or norm in seen_norm or qnorm in seen_norm:
                return
            if is_non_restaurant_ubereats_label(label) or is_non_restaurant_ubereats_label(query_val):
                return
            seen_norm.add(norm)
            seen_norm.add(qnorm)
            cuisine_queries.append((label, query_val))

        for label, qval in self._cuisine_shortcuts:
            _add_cuisine(label, qval)
        for cat in self._search_home_categories:
            _add_cuisine(cat, cat)
        if self.include_supplementary_cuisines:
            for extra in SUPPLEMENTARY_RESTAURANT_CUISINES:
                _add_cuisine(extra, extra)

        for label, qval in cuisine_queries:
            slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or "cuisine"
            sid = f"cuisine:{slug}"
            if sid in seen_ids:
                continue
            seen_ids.add(sid)
            targets.append(
                SurfaceTarget(
                    surface_id=sid,
                    kind="top_bar",
                    label=f"Cuisine (Restaurants): {label}",
                    url=self._build_restaurant_search_url(qval),
                    aria_label=label,
                )
            )

        # 3. Pure-restaurant "See all" feeds from /feed carousels
        for title, plugin, web_url in self._restaurant_see_all:
            slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_") or "collection"
            sid = f"see_all:{slug}"
            if sid in seen_ids:
                continue
            seen_ids.add(sid)
            final_url = dom_see_all_by_title.get(title.lower()) or web_url
            targets.append(
                SurfaceTarget(
                    surface_id=sid,
                    kind="see_all",
                    label=f"See all: {title}",
                    url=final_url,
                    aria_label=f"See all {title}",
                    href=f"/feeds/{plugin}" if plugin else None,
                )
            )

        return targets

    async def open_surface(
        self, page: Any, target: SurfaceTarget, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        if target.kind == "homepage":
            if "/feed" in page.url and "scq=" not in page.url and "/feeds/" not in page.url:
                await engine.drain_responses()
                return True
            self._last_has_more = None
            self._last_offset = None
            await self.return_home(page, engine)
            return True

        self._last_has_more = None
        self._last_offset = None

        # Prefer humanized sidebar click for exclusion feeds when sidebar link is visible
        if target.kind == "exclusion" and target.href:
            link = page.locator(f'a[href="{target.href}"]').first
            try:
                if await link.is_visible():
                    await engine.human_click_locator(page, link)
                    await engine.pacer.sleep_seconds(max(2.8, engine.pacer.sample_nav_settle()), context="nav_settle")
                    await engine.drain_responses()
                    if target.href in page.url:
                        return True
            except Exception:
                pass

        await page.goto(target.url, wait_until="domcontentloaded", timeout=60000)
        await engine.pacer.sleep_seconds(max(3.2, engine.pacer.sample_nav_settle()), context="nav_settle")
        await engine.drain_responses()
        return True

    async def advance_pagination(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        """Scroll Uber Eats' bottom 'Show more' button into a safe viewport band and click it."""
        if self._last_has_more is False:
            return False

        btn = page.locator('button:has-text("Show more")').first
        try:
            if await btn.count() == 0 or not await btn.is_visible():
                return False
            if await btn.is_disabled():
                return False
        except Exception:
            return False

        # Position button cleanly below Uber Eats' ~90px sticky top header
        for _ in range(8):
            box = await btn.bounding_box()
            vp_h = await page.evaluate("() => window.innerHeight")
            if not box:
                return False
            cy = box["y"] + box["height"] / 2.0
            if 130 <= cy <= vp_h - 70:
                break
            if cy < 130:
                await engine.human_wheel(page, -max(180, int(vp_h * 0.45 - cy)), ticks=2)
            else:
                await engine.human_wheel(page, max(180, int(cy - vp_h * 0.55)), ticks=2)
            await engine.pacer.sleep_seconds(0.45, context="scroll_to_show_more")

        box = await btn.bounding_box()
        vp_h = await page.evaluate("() => window.innerHeight")
        if not box or box["y"] < 100 or box["y"] > vp_h - 15:
            return False

        await engine.human_click_locator(page, btn)
        await engine.pacer.sleep_seconds(3.0, context="show_more_settle")
        await engine.drain_responses()
        return True

    async def return_home(self, page: Any, engine: "MarketplaceBrowseEngine") -> None:
        engine._current_surface_label = "homepage"
        home_url = self._build_home_feed_url()
        await page.goto(home_url, wait_until="domcontentloaded", timeout=60000)
        await engine.pacer.sleep_seconds(max(3.0, engine.pacer.sample_nav_settle()), context="return_home")
        await engine.drain_responses()
