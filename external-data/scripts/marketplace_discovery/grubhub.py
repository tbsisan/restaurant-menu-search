"""Grubhub browse-discovery adapter for MarketplaceBrowseEngine.

Extracts structured store records directly from Grubhub's REST JSON responses
(`api-gtm.grubhub.com/topics-gateway/v1/topic/content` and
`api-gtm.grubhub.com/restaurants/search/search_listing`) without DOM card
scraping, supporting both open-now and `facet=open_now:false` (open + closed)
discovery plus humanized 'See more' pagination.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote_plus, urlencode, urlparse

from .adapter import MarketplaceAdapter
from .models import DiscoveredStore, PageInterruption, SurfaceTarget, grubhub_flower_shop, utc_now_iso

if TYPE_CHECKING:
    from .engine import MarketplaceBrowseEngine

GRUBHUB_BASE = "https://www.grubhub.com"

# Explicit non-restaurant Grubhub merchant_types values (upper-cased).
NON_RESTAURANT_MERCHANT_TYPES: frozenset[str] = frozenset(
    {
        "ALCOHOL_STORE",
        "CONVENIENCE",
        "GROCERY",
        "PHARMACY",
        "RETAIL",
        "FLOWER_SHOP",
        "PET_STORE",
        "LIQUOR",
        "C_STORE",
        "HEALTH_AND_BEAUTY",
        "HOME_GOODS",
        "ELECTRONICS",
        "GIFTS",
        "HARDWARE",
        "TOBACCO",
        "VAPE",
    }
)

# Non-restaurant cuisine/ribbon labels to skip when building surfaces or classifying.
NON_RESTAURANT_CUISINE_LABELS: frozenset[str] = frozenset(
    {
        "alcohol",
        "beer",
        "wine",
        "liquor",
        "spirits",
        "convenience",
        "grocery",
        "groceries",
        "pharmacy",
        "drugstore",
        "retail",
        "flowers",
        "floral",
        "pets",
        "pet supplies",
        "personal care",
        "household",
        "baby",
        "electronics",
        "tobacco",
        "gifts",
        "gift card",
        "beauty",
        "home goods",
    }
)

# Food/restaurant cuisine cues that distinguish real eateries from convenience/liquor stores.
RESTAURANT_CUISINE_CUES: frozenset[str] = frozenset(
    {
        "american",
        "mexican",
        "pizza",
        "italian",
        "fast food",
        "chinese",
        "chicken",
        "burgers",
        "sandwiches",
        "breakfast",
        "salads",
        "wings",
        "coffee",
        "coffee and tea",
        "dessert",
        "donuts",
        "steak",
        "bakery",
        "vegetarian",
        "healthy",
        "seafood",
        "tacos",
        "burritos",
        "wraps",
        "ice cream",
        "smoothies",
        "cafe",
        "sushi",
        "thai",
        "indian",
        "japanese",
        "korean",
        "mediterranean",
        "middle eastern",
        "greek",
        "vietnamese",
        "bbq",
        "barbecue",
        "tex-mex",
        "halal",
        "ramen",
        "noodles",
        "pasta",
        "deli",
        "diner",
        "calzones",
        "subs",
        "soup",
        "hamburgers",
        "dinner",
        "lunch specials",
        "soul food",
        "cajun",
        "caribbean",
        "french",
        "spanish",
        "latin",
    }
)

# Official Grubhub `facet=cuisine:` tags observed across Metro Detroit restaurants that often
# omit from the time-of-day top-30 ribbon, giving niche cuisines their own fresh 200-card bucket.
SUPPLEMENTARY_GRUBHUB_CUISINES: tuple[str, ...] = (
    "Breakfast",
    "Chinese",
    "Indian",
    "Thai",
    "Japanese",
    "Sushi",
    "Middle Eastern",
    "Halal",
    "Greek",
    "BBQ",
    "Steak",
    "Deli",
    "Diner",
    "Korean",
    "Soul Food",
    "Bubble Tea",
    "Subs",
    "Pasta",
    "Noodles",
    "Vegan",
    "Mediterranean",
    "Southern",
    "Latin American",
    "Caribbean",
)

# Lightweight Pickup pass (`orderMethod=pickup&locationMode=PICKUP`): catches pickup-only
# (`delivery=False, pickup=True`) restaurants and un-deduped nearby branches.
PICKUP_PASS_CUISINES: tuple[str, ...] = (
    "Pizza",
    "American",
    "Mexican",
    "Sandwiches",
    "Burgers",
    "Chinese",
    "Chicken",
    "Breakfast",
    "Middle Eastern",
    "Italian",
    "Seafood",
    "Fast Food",
)


def _parse_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if num == num else None
    except (TypeError, ValueError):
        return None


def _parse_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    try:
        return int(round(float(str(val).strip())))
    except (TypeError, ValueError):
        return None


def _cents_to_dollars(money: Any) -> tuple[float | None, str | None]:
    if not isinstance(money, dict):
        return None, None
    raw = money.get("price")
    if raw is None or isinstance(raw, bool):
        return None, None
    try:
        dollars = round(int(raw) / 100.0, 2)
    except (TypeError, ValueError):
        return None, None
    return dollars, f"${dollars:.2f}"


def _build_media_url(ent: dict[str, Any]) -> str | None:
    mi = ent.get("media_image")
    if isinstance(mi, dict) and mi.get("base_url") and mi.get("public_id"):
        fmt = mi.get("format") or "jpg"
        base = str(mi["base_url"]).rstrip("/")
        return f"{base}/{mi['public_id']}.{fmt}"
    for key in ("logo", "restaurant_cdn_image_url"):
        val = ent.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def classify_grubhub_store(
    *,
    merchant_types: list[str],
    cuisines: list[str],
    name: str = "",
) -> tuple[bool, str]:
    """Classify a Grubhub entity as restaurant vs convenience/alcohol/grocery/retail."""
    upper_types = [str(t).strip().upper() for t in (merchant_types or []) if str(t).strip()]
    bad_types = [t for t in upper_types if t in NON_RESTAURANT_MERCHANT_TYPES]
    if bad_types:
        return False, f"non_restaurant_merchant_type:{','.join(sorted(set(bad_types)))}"

    low_cuisines = {str(c).strip().lower() for c in (cuisines or []) if str(c).strip()}
    if low_cuisines:
        bad_cuis = sorted(low_cuisines & NON_RESTAURANT_CUISINE_LABELS)
        # Convenience/Alcohol tagged stores (e.g., 7-Eleven with ['Convenience', 'Alcohol', 'Pizza', 'Snacks'])
        if "convenience" in low_cuisines or "grocery" in low_cuisines or "pharmacy" in low_cuisines:
            return False, f"non_restaurant_cuisine:{','.join(bad_cuis)}"
        if bad_cuis and not (low_cuisines & RESTAURANT_CUISINE_CUES):
            return False, f"non_restaurant_cuisine:{','.join(bad_cuis)}"

    if grubhub_flower_shop(name, upper_types):
        return True, "review_flower_merchant"
    return True, "merchant_types_present" if upper_types else "merchant_types_empty"


def _normalize_grubhub_entity(ent: dict[str, Any], *, surface_label: str) -> DiscoveredStore | None:
    if not isinstance(ent, dict):
        return None
    rid = ent.get("restaurant_id")
    name = str(ent.get("name") or "").strip()
    if not rid or not name:
        return None
    store_id = str(rid).strip()

    url_path = str(ent.get("merchant_url_path") or "").strip().strip("/")
    store_url = f"{GRUBHUB_BASE}/restaurant/{url_path}/{store_id}" if url_path else f"{GRUBHUB_BASE}/restaurant/{store_id}"

    addr = ent.get("address") if isinstance(ent.get("address"), dict) else {}
    phone_obj = ent.get("phone_number") if isinstance(ent.get("phone_number"), dict) else {}
    phone_raw = str(phone_obj.get("phone_number") or "").strip() or None

    ratings = ent.get("ratings") if isinstance(ent.get("ratings"), dict) else {}
    rating = _parse_float(ratings.get("rating_bayesian10_point"))
    if rating is None:
        rating = _parse_float(ratings.get("actual_rating_value"))
    if rating is None:
        rating = _parse_float(ratings.get("rating_value"))
    if rating is not None:
        rating = round(rating, 2)
    rating_count = _parse_int(ratings.get("rating_count"))

    cuisines = [str(c).strip() for c in (ent.get("cuisines") or []) if str(c).strip()]
    merchant_types = [str(t).strip().upper() for t in (ent.get("merchant_types") or []) if str(t).strip()]
    is_restaurant, reason = classify_grubhub_store(merchant_types=merchant_types, cuisines=cuisines, name=name)

    fee_amt, fee_str = _cents_to_dollars(ent.get("delivery_fee"))
    min_amt, _ = _cents_to_dollars(ent.get("delivery_minimum"))

    eta_low = _parse_int(ent.get("delivery_time_estimate_lower_bound"))
    eta_high = _parse_int(ent.get("delivery_time_estimate_upper_bound"))
    eta_est = _parse_int(ent.get("delivery_time_estimate"))
    if eta_low is not None and eta_high is not None and eta_high > eta_low:
        eta_str = f"{eta_low}-{eta_high} min"
    elif eta_est is not None:
        eta_str = f"{eta_est} min"
    else:
        eta_str = None

    # Optional preview menu items returned on search cards
    featured_items: list[dict[str, Any]] = []
    for mi in (ent.get("menu_items") or [])[:10]:
        if isinstance(mi, dict) and mi.get("name"):
            _, price_str = _cents_to_dollars(mi.get("price"))
            featured_items.append(
                {
                    "card_id": str(mi["id"]) if mi.get("id") is not None else None,
                    "name": str(mi["name"]).strip(),
                    "price": price_str,
                }
            )

    pickup_avail = ent.get("pickup")
    if pickup_avail is None:
        pickup_avail = ent.get("pickup_offered")

    bvid = ",".join(sorted(set(merchant_types))) if merchant_types else "0"
    ts = utc_now_iso()

    return DiscoveredStore(
        platform="grubhub",
        store_id=store_id,
        name=name,
        store_url=store_url,
        business_id=str(ent["merchant_id"]) if ent.get("merchant_id") else None,
        place_id=str(ent["restaurant_hash"]) if ent.get("restaurant_hash") else None,
        brand_id=str(ent["brand_id"]) if ent.get("brand_id") else None,
        brand_name=str(ent["brand_name"]) if ent.get("brand_name") else None,
        chain_id=str(ent["chain_id"]) if ent.get("chain_id") else None,
        chain_name=str(ent["chain_name"]) if ent.get("chain_name") else None,
        street_address=str(addr["street_address"]).strip() if addr.get("street_address") else None,
        city=str(addr["address_locality"]).strip() if addr.get("address_locality") else None,
        state=str(addr["address_region"]).strip() if addr.get("address_region") else None,
        postal_code=str(addr["postal_code"]).strip() if addr.get("postal_code") else None,
        phone=phone_raw,
        latitude=_parse_float(addr.get("latitude")),
        longitude=_parse_float(addr.get("longitude")),
        distance_miles=_parse_float(ent.get("distance_from_location")),
        description=", ".join(cuisines) if cuisines else None,
        cuisines=cuisines,
        price_range=_parse_int(ent.get("price_rating")),
        rating=rating,
        rating_count=rating_count,
        delivery_available=bool(ent["delivery"]) if isinstance(ent.get("delivery"), bool) else None,
        pickup_available=bool(pickup_avail) if isinstance(pickup_avail, bool) else None,
        is_currently_available=bool(ent["open"]) if isinstance(ent.get("open"), bool) else None,
        next_open_time=None,
        next_close_time=str(ent["next_closed_at"]) if ent.get("next_closed_at") else None,
        delivery_fee_amount=fee_amt,
        delivery_fee_str=fee_str,
        eta_str=eta_str,
        image_url=_build_media_url(ent),
        featured_items=featured_items,
        is_restaurant=is_restaurant,
        classification_reason=reason,
        is_retail_flag=not is_restaurant,
        business_vertical_id=bvid,
        primary_vertical_id=merchant_types[0] if merchant_types else "RESTAURANT",
        primary_vertical_ids=merchant_types,
        uri_prefix="restaurant",
        discovered_via=[surface_label],
        first_seen_at=ts,
        last_seen_at=ts,
        raw_extra={
            "delivery_minimum_amount": min_amt,
            "delivery_type": ent.get("delivery_type"),
            "pickup_time_estimate": _parse_int(ent.get("pickup_time_estimate")),
            "time_zone": ent.get("time_zone"),
            "restaurant_tags": ent.get("restaurant_tags") or [],
            "actual_rating_value": _parse_float(ratings.get("actual_rating_value")),
        },
    )


def extract_grubhub_stores(payload: Any, *, surface_label: str) -> list[DiscoveredStore]:
    """Extract normalized stores from Grubhub topics-gateway or search_listing JSON."""
    if not isinstance(payload, dict):
        return []
    entities: list[dict[str, Any]] = []

    # Shape A: topics-gateway/v1/topic/content
    obj = payload.get("object")
    if isinstance(obj, dict):
        data = obj.get("data")
        if isinstance(data, dict) and isinstance(data.get("content"), list):
            for item in data["content"]:
                if isinstance(item, dict) and isinstance(item.get("entity"), dict):
                    entities.append(item["entity"])

    # Shape B: restaurants/search/search_listing (and restaurants/search when pageSize > 0)
    if isinstance(payload.get("results"), list):
        for item in payload["results"]:
            if isinstance(item, dict):
                entities.append(item)
    sr = payload.get("search_result")
    if isinstance(sr, dict) and isinstance(sr.get("results"), list):
        for item in sr["results"]:
            if isinstance(item, dict):
                entities.append(item)
    sponsored = payload.get("sponsored_result")
    if isinstance(sponsored, dict) and isinstance(sponsored.get("results"), list):
        for item in sponsored["results"]:
            if isinstance(item, dict):
                entities.append(item)

    stores: list[DiscoveredStore] = []
    for ent in entities:
        st = _normalize_grubhub_entity(ent, surface_label=surface_label)
        if st is not None:
            stores.append(st)
    return stores


def is_non_restaurant_grubhub_label(label: str) -> bool:
    low = (label or "").strip().lower()
    return low in NON_RESTAURANT_CUISINE_LABELS or any(
        kw in low for kw in ("grocery", "convenience", "alcohol", "liquor", "pharmacy", "retail", "instacart")
    )


class GrubhubBrowseAdapter(MarketplaceAdapter):
    """Grubhub implementation of MarketplaceAdapter."""

    platform_name = "grubhub"
    home_url = "https://www.grubhub.com/"
    supports_tab_recycle = True

    def __init__(
        self,
        *,
        include_closed: bool = True,
        include_homepage: bool = False,
        include_supplementary_cuisines: bool = True,
        include_pickup_pass: bool = True,
        include_pickup_cuisines: bool = True,
        max_cuisines: int | None = None,
    ) -> None:
        self.include_closed = include_closed
        self.include_homepage = include_homepage
        self.include_supplementary_cuisines = include_supplementary_cuisines
        self.include_pickup_pass = include_pickup_pass
        self.include_pickup_cuisines = include_pickup_cuisines
        self.max_cuisines = max(0, int(max_cuisines)) if max_cuisines is not None else None
        self._location_coords: dict[str, Any] = {}
        self._cuisine_facets: list[dict[str, Any]] = []
        self._saw_include_closed_facets: bool = False
        self._ribbon_items: list[dict[str, Any]] = []
        self._last_pager: dict[str, Any] | None = None
        self._last_has_more: bool | None = None
        self._suppress_store_capture: bool = False

    def should_capture_response(self, url: str, resource_type: str, content_type: str) -> bool:
        low_url = url.lower()
        if "api-gtm.grubhub.com" not in low_url:
            return False
        if any(skip in low_url for skip in ("clickstream", "subscription/placements", "/auth/")):
            return False
        ct = (content_type or "").lower()
        if resource_type not in ("fetch", "xhr") or "json" not in ct:
            return False
        return any(
            hint in low_url
            for hint in (
                "/topics-gateway/v1/topic/content",
                "/restaurants/search/search_listing",
                "/restaurants/search?",
                "/geocode?",
            )
        )

    def _capture_metadata_from_url_and_payload(self, url: str, parsed: Any) -> None:
        # Extract lat/lng/geohash from query params when Grubhub calls /restaurants/search
        qs = parse_qs(urlparse(url).query)
        loc_param = (qs.get("location") or [None])[0]
        if loc_param:
            m = re.search(r"POINT\(\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s*\)", loc_param)
            if m:
                self._location_coords["longitude"] = m.group(1)
                self._location_coords["latitude"] = m.group(2)
        if qs.get("geohash"):
            self._location_coords["geohash"] = qs["geohash"][0]

        # Extract geocode coordinates
        if "/geocode?" in url and isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            lat = parsed[0].get("latitude")
            lng = parsed[0].get("longitude")
            if lat and lng:
                self._location_coords.setdefault("latitude", str(lat))
                self._location_coords.setdefault("longitude", str(lng))

        if not isinstance(parsed, dict):
            return

        # Extract pagination status from search_listing or topics-gateway
        if isinstance(parsed.get("pager"), dict):
            self._last_pager = dict(parsed["pager"])
        elif isinstance((parsed.get("object") or {}).get("data"), dict):
            pag = parsed["object"]["data"].get("pagination")
            if isinstance(pag, dict) and pag.get("total_pages", 1) > 1:
                self._last_pager = {
                    "current_page": pag.get("current"),
                    "total_pages": pag.get("total_pages"),
                }

        # Track search_listing pagination exhaustion (ignore page_size==0 metadata calls)
        if "/restaurants/search/search_listing" in url.lower():
            st = parsed.get("stats")
            if isinstance(st, dict):
                ps = _parse_int(st.get("page_size")) or 0
                rc = _parse_int(st.get("result_count"))
                tr = _parse_int(st.get("total_results"))
                if ps > 0 and rc is not None:
                    self._last_has_more = not (rc < ps or (tr is not None and tr <= ps))

        # Merge cuisine facets from /restaurants/search metadata responses so
        # open_now:true (/lets-eat) and open_now:false (/search) facets combine.
        sr = parsed.get("search_result")
        if isinstance(sr, dict) and isinstance(sr.get("facet_list"), list):
            low_url = url.lower()
            is_include_closed_url = "open_now%3afalse" in low_url or "open_now:false" in low_url
            for facet in sr["facet_list"]:
                if isinstance(facet, dict) and facet.get("id") == "cuisine":
                    vals = facet.get("values") or []
                    if vals:
                        if is_include_closed_url:
                            self._saw_include_closed_facets = True
                        by_low = {f["value"].lower(): f for f in self._cuisine_facets}
                        for v in vals:
                            if not isinstance(v, dict) or not v.get("value"):
                                continue
                            name = str(v["value"]).strip()
                            cnt = _parse_int(v.get("count")) or 0
                            frag = str(v.get("link_fragment") or "").strip()
                            low_name = name.lower()
                            if low_name in by_low:
                                by_low[low_name]["count"] = max(by_low[low_name]["count"], cnt)
                                if frag and not by_low[low_name].get("link_fragment"):
                                    by_low[low_name]["link_fragment"] = frag
                            else:
                                entry = {"value": name, "count": cnt, "link_fragment": frag}
                                self._cuisine_facets.append(entry)
                                by_low[low_name] = entry

        # Extract navigation_ribbon cuisine items from /lets-eat
        if "navigation_ribbon" in url.lower():
            content = ((parsed.get("object") or {}).get("data") or {}).get("content") or []
            items: list[dict[str, Any]] = []
            for entry in content:
                ent = entry.get("entity") if isinstance(entry, dict) else None
                if isinstance(ent, dict) and ent.get("title"):
                    items.append(
                        {
                            "title": str(ent["title"]).strip(),
                            "link": str(ent.get("link") or "").strip(),
                        }
                    )
            if items:
                self._ribbon_items = items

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
        self._capture_metadata_from_url_and_payload(url, parsed)
        if self._suppress_store_capture:
            return []
        return extract_grubhub_stores(parsed, surface_label=surface_label)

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
                detail="Received HTTP 429 from Grubhub",
                url=url,
                status_code=429,
            )

        challenge_markers = (
            "press & hold",
            "press and hold",
            "access to this page has been denied",
            "just a moment",
            "verify you are human",
            "attention required",
            "px-captcha",
            "perimeterx",
            "unusual activity",
            "before we continue",
        )
        if any(m in low_title or m in low_body for m in challenge_markers):
            return PageInterruption(
                kind="challenge",
                detail=f"Anti-bot/CAPTCHA challenge detected on Grubhub (title={title!r})",
                url=url,
                status_code=last_status,
            )

        if last_status == 403 and "www.grubhub.com" in low_url:
            return PageInterruption(
                kind="blocked",
                detail=f"HTTP 403 block on {url}",
                url=url,
                status_code=403,
            )

        if "/login" in urlparse(low_url).path:
            return PageInterruption(
                kind="login_required",
                detail="Redirected to Grubhub sign-in page",
                url=url,
                status_code=last_status,
            )

        return None

    async def dismiss_known_blockers(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[str]:
        dismissed: list[str] = []
        for sel in (
            'button[data-testid="dismiss-modal"]',
            'div[role="dialog"] button[aria-label="Close"]',
            'div[role="dialog"] button:has-text("No thanks")',
            'div[role="dialog"] button:has-text("Not now")',
            'div[role="dialog"] button:has-text("Continue")',
            '#onetrust-accept-btn-handler',
        ):
            btn = page.locator(sel).first
            try:
                if await btn.is_visible():
                    dialog = page.locator('div[role="dialog"]').first
                    dtxt = (await dialog.inner_text()) if await dialog.is_visible() else ""
                    if any(w in dtxt.lower() for w in ("human", "captcha", "verify", "hold", "puzzle")):
                        continue
                    await engine.human_click_locator(page, btn)
                    dismissed.append(sel)
                    await engine.pacer.sleep_seconds(0.8, context="blocker_dismiss")
                    break
            except Exception:
                continue
        return dismissed

    async def set_location(
        self, page: Any, address: str, engine: "MarketplaceBrowseEngine"
    ) -> dict[str, Any]:
        """Enter the delivery address on Grubhub landing page and land on /lets-eat."""
        parts = [p.strip() for p in address.split(",") if p.strip()]
        first_token = parts[0] if parts else address.strip()
        state_token: str | None = None
        if len(parts) >= 2:
            m_st = re.match(r"^([A-Za-z]{2})\b", parts[1])
            if m_st and m_st.group(1).upper() not in ("US",):
                state_token = m_st.group(1).upper()

        prev_coords: dict[str, Any] = {}
        if hasattr(engine, "storage"):
            prev_loc = engine.storage.state.get("location_result") or {}
            prev_addr = str(prev_loc.get("address") or "") if isinstance(prev_loc, dict) else ""
            if (
                prev_addr
                and first_token.lower() in prev_addr.lower()
                and isinstance(prev_loc.get("coords"), dict)
                and prev_loc["coords"].get("latitude")
                and prev_loc["coords"].get("longitude")
            ):
                prev_coords = dict(prev_loc["coords"])

        def _coords_match(c1: dict[str, Any], c2: dict[str, Any], tol_deg: float = 0.5) -> bool:
            la1, lo1 = _parse_float(c1.get("latitude")), _parse_float(c1.get("longitude"))
            la2, lo2 = _parse_float(c2.get("latitude")), _parse_float(c2.get("longitude"))
            if None in (la1, lo1, la2, lo2):
                return False
            return abs(la1 - la2) <= tol_deg and abs(lo1 - lo2) <= tol_deg

        # Suppress store ingestion until target city/coords are verified (prevents GeoIP leaks).
        self._suppress_store_capture = True
        self._location_coords = {}
        try:
            await page.goto(self.home_url, wait_until="domcontentloaded", timeout=60000)
            await engine.pacer.sleep_seconds(max(3.5, engine.pacer.sample_nav_settle()), context="nav_settle")
            await engine.check_interruption(page)
            await self.dismiss_known_blockers(page, engine)
            await engine.drain_responses()

            # If warm profile already landed on /lets-eat for this city (and coords agree when known), return cleanly.
            if "/lets-eat" in page.url:
                nav_txt = await page.evaluate("() => (document.querySelector('nav')?.innerText || '')")
                coords_ok = (not prev_coords) or (not self._location_coords) or _coords_match(self._location_coords, prev_coords)
                if first_token.lower() in nav_txt.lower() and coords_ok:
                    if not self._location_coords and prev_coords:
                        self._location_coords.update(prev_coords)
                    self._suppress_store_capture = False
                    return {
                        "address": address,
                        "matched_existing": first_token,
                        "coords": dict(self._location_coords),
                        "url": page.url,
                    }

                # Warm profile landed on /lets-eat with a different/expired GeoIP location (e.g. Sacramento).
                # Open the address modal rather than matching /lets-eat's food search box.
                for opener_sel in (
                    'button[data-testid="address-button"]',
                    'button[data-testid*="address" i]',
                    'button[aria-label*="address" i]',
                    'a[href*="address"]',
                ):
                    opener = page.locator(opener_sel).first
                    try:
                        if await opener.is_visible():
                            await engine.human_click_locator(page, opener)
                            await engine.pacer.sleep_seconds(1.2, context="address_modal_open")
                            break
                    except Exception:
                        continue

            input_selectors = (
                'input[data-testid="address-input"]',
                'input[data-testid*="address" i]',
                'input[placeholder*="address" i]',
                'input[aria-label*="address" i]',
                'input[placeholder*="street" i]',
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

            # If on /lets-eat with saved checkpoint coords and no address modal found, reuse exact saved coords
            # (all /search URLs carry explicit latitude/longitude/geohash query parameters).
            if addr_input is None and prev_coords and "/lets-eat" in page.url:
                self._location_coords = dict(prev_coords)
                self._suppress_store_capture = False
                return {
                    "address": address,
                    "reused_checkpoint_coords": True,
                    "coords": dict(self._location_coords),
                    "url": page.url,
                }

            if addr_input is None:
                raise RuntimeError(f"Could not find Grubhub address input on {page.url}")

            # Strip ", USA" if supplied so Grubhub autocomplete matches cleanly (e.g. "Southgate, MI 48195")
            query_addr = re.sub(r",\s*USA\s*$", "", address.strip(), flags=re.I)
            self._location_coords = {}
            await engine.human_type_locator(page, addr_input, query_addr)
            await engine.pacer.sleep_seconds(2.2, context="autocomplete_wait")

            # Prefer autocomplete options matching BOTH city and state tokens!
            option_selectors: list[str] = []
            if state_token:
                option_selectors.extend(
                    [
                        f'[role="option"]:has-text("{first_token}"):has-text("{state_token}")',
                        f'[data-testid*="autocomplete"] li:has-text("{first_token}"):has-text("{state_token}")',
                        f'[data-testid*="autocomplete"] button:has-text("{first_token}"):has-text("{state_token}")',
                        f'ul li:has-text("{first_token}"):has-text("{state_token}")',
                    ]
                )
            option_selectors.extend(
                [
                    f'[role="option"]:has-text("{first_token}")',
                    f'[data-testid*="autocomplete"] li:has-text("{first_token}")',
                    f'[data-testid*="autocomplete"] button:has-text("{first_token}")',
                    f'ul li:has-text("{first_token}")',
                    '[role="option"]',
                ]
            )
            clicked_option = None
            for sel in option_selectors:
                opt = page.locator(sel).first
                try:
                    await opt.wait_for(state="visible", timeout=2500)
                    clicked_option = (await opt.inner_text()).strip().replace("\n", ", ")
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

            # Click "Search nearby" / "Find food" / "Save" if still on landing page or modal
            for submit_sel in (
                'button[data-testid="start-order-search-btn"]',
                'button:has-text("Search nearby")',
                'button:has-text("Find food")',
                'button:has-text("Save")',
                'button[type="submit"]',
            ):
                if "/lets-eat" in page.url or "/search" in page.url:
                    if not await page.locator('div[role="dialog"]').first.is_visible():
                        break
                btn = page.locator(submit_sel).first
                try:
                    if await btn.is_visible():
                        await engine.human_click_locator(page, btn)
                        break
                except Exception:
                    continue

            for _ in range(25):
                if "/lets-eat" in page.url or "/search" in page.url:
                    break
                await asyncio.sleep(1.0)
            await engine.pacer.sleep_seconds(max(3.5, engine.pacer.sample_nav_settle()), context="home_hydrate")
            await engine.check_interruption(page)
            await self.dismiss_known_blockers(page, engine)
            await engine.drain_responses()

            if "/lets-eat" not in page.url and "/search" not in page.url:
                raise RuntimeError(f"Failed to reach Grubhub /lets-eat after setting address; url={page.url}")

            # Fail closed if resolved suggestion or coordinates contradict target state / saved checkpoint
            if state_token and clicked_option and clicked_option != "(keyboard_enter)":
                m_opt_st = re.search(r",\s*([A-Z]{2})\b", clicked_option)
                if m_opt_st and m_opt_st.group(1).upper() != state_token:
                    raise RuntimeError(
                        f"Grubhub resolved to wrong state ({clicked_option!r}) for requested {address!r}"
                    )
            if prev_coords and self._location_coords and not _coords_match(self._location_coords, prev_coords):
                raise RuntimeError(
                    f"Grubhub resolved coords {self._location_coords} disagree with saved checkpoint coords "
                    f"{prev_coords} for {address!r} (selected={clicked_option!r})"
                )

            self._suppress_store_capture = False
            return {
                "address": address,
                "selected_suggestion": clicked_option,
                "coords": dict(self._location_coords),
                "url": page.url,
            }
        except Exception:
            self._suppress_store_capture = False
            raise

    def should_scroll_surface(self, target: SurfaceTarget) -> bool:
        if target.kind == "homepage":
            return True
        if self._last_has_more is False:
            return False
        if self._last_pager:
            cur = _parse_int(self._last_pager.get("current_page"))
            tot = _parse_int(self._last_pager.get("total_pages"))
            if cur is not None and tot is not None and cur >= tot:
                return False
        return True

    async def get_scroll_metrics(self, page: Any) -> dict[str, Any] | None:
        """Detect Grubhub's split-pane scrollable side panel (Pickup map+list view) or fall back to window."""
        return await page.evaluate(
            """() => {
                const vpW = window.innerWidth;
                const vpH = window.innerHeight;
                const winY = Math.round(window.scrollY);
                const winSH = document.documentElement.scrollHeight;
                const winScrolls = winSH > vpH + 40;

                const seen = new Set();
                const candidates = [];
                const pushUnique = (el, preferWhenWindowStatic) => {
                    if (!el || seen.has(el)) return;
                    seen.add(el);
                    candidates.push({ el, preferWhenWindowStatic });
                };

                const sidePanel = document.querySelector(
                    '[data-testid="searchResults-sidePanel"], .searchResults-sidePanel'
                );
                if (sidePanel) pushUnique(sidePanel, true);

                const anchor =
                    document.querySelector('button[data-testid="see-more-button"]') ||
                    document.querySelector('[data-testid="search-result-card"], [data-testid="restaurant-card"]');
                if (anchor) {
                    let p = anchor.parentElement;
                    while (p && p !== document.body && p !== document.documentElement) {
                        pushUnique(p, false);
                        p = p.parentElement;
                    }
                }

                for (const { el, preferWhenWindowStatic } of candidates) {
                    const cs = getComputedStyle(el);
                    if (!['auto', 'scroll', 'overlay'].includes(cs.overflowY)) continue;
                    const elScrolls = el.scrollHeight > el.clientHeight + 40;
                    if (!elScrolls && !(preferWhenWindowStatic && !winScrolls)) continue;
                    const r = el.getBoundingClientRect();
                    const left = Math.max(0, r.left);
                    const right = Math.min(vpW, r.right);
                    const top = Math.max(0, r.top);
                    const bottom = Math.min(vpH, r.bottom);
                    if (right - left < 180 || bottom - top < 180) continue;
                    return {
                        is_container: true,
                        y: Math.round(el.scrollTop),
                        h: Math.round(el.clientHeight),
                        sh: Math.round(el.scrollHeight),
                        rect: {
                            left,
                            right,
                            top,
                            bottom,
                            width: right - left,
                            height: bottom - top,
                        },
                        vp_w: vpW,
                        vp_h: vpH,
                    };
                }

                return {
                    is_container: false,
                    y: winY,
                    h: vpH,
                    sh: winSH,
                    rect: null,
                    vp_w: vpW,
                    vp_h: vpH,
                };
            }"""
        )

    def _build_search_url(
        self,
        *,
        cuisine_facet: str | None = None,
        query_text: str | None = None,
        order_method: str = "delivery",
    ) -> str:
        mode = "pickup" if str(order_method).lower() == "pickup" else "delivery"
        params: list[tuple[str, str]] = [
            ("orderMethod", mode),
            ("locationMode", "PICKUP" if mode == "pickup" else "DELIVERY"),
            ("facetSet", "umamiV6"),
            ("pageSize", "36"),
            ("hideHateos", "true"),
            ("searchMetrics", "true"),
            ("includeOffers", "true"),
            ("sortSetId", "umamiV3"),
            ("countOmittingTimes", "true"),
            ("tab", "all"),
            ("sorts", "default"),
            ("featureControl", "fastTagBadges:true"),
        ]
        if self._location_coords.get("latitude") and self._location_coords.get("longitude"):
            params.append(("latitude", str(self._location_coords["latitude"])))
            params.append(("longitude", str(self._location_coords["longitude"])))
        if self._location_coords.get("geohash"):
            params.append(("geohash", str(self._location_coords["geohash"])))
        if self.include_closed:
            params.append(("facet", "open_now:false"))
        if cuisine_facet:
            params.append(("facet", f"cuisine:{cuisine_facet}"))
        if query_text:
            params.append(("queryText", query_text))
        return f"{GRUBHUB_BASE}/search?{urlencode(params)}"

    async def discover_surfaces(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[SurfaceTarget]:
        """Discover delivery all-restaurants, /lets-eat, dynamic + supplementary cuisines, and pickup pass."""
        # /lets-eat only sends open_now:true facets (omitting cuisines that are currently closed
        # like Seafood/Smoothies/Local Gems). Load unfiltered /search?facet=open_now:false once
        # so Grubhub returns the full open+closed facet_list, then keep the browser right on it
        # for the first surface to avoid a wasted reload.
        all_search_url = self._build_search_url(order_method="delivery")
        loaded_all_search = False
        if not self._cuisine_facets or (self.include_closed and not self._saw_include_closed_facets):
            engine._current_surface_label = "search:all_restaurants"
            self._last_has_more = None
            await page.goto(all_search_url, wait_until="domcontentloaded", timeout=60000)
            await engine.pacer.sleep_seconds(max(3.0, engine.pacer.sample_nav_settle()), context="facet_discovery")
            await engine.drain_responses()
            loaded_all_search = True

        search_all_target = SurfaceTarget(
            surface_id="search:all_restaurants",
            kind="search_all",
            label="Search: All Restaurants (open + closed)" if self.include_closed else "Search: All Restaurants (open now)",
            url=self._build_search_url(order_method="delivery"),
        )
        targets: list[SurfaceTarget] = [search_all_target]
        seen_ids: set[str] = {"search:all_restaurants"}
        if self.include_homepage:
            homepage_target = SurfaceTarget(
                surface_id="homepage",
                kind="homepage",
                label="Grubhub /lets-eat feed",
                url=f"{GRUBHUB_BASE}/lets-eat",
                href="/lets-eat",
            )
            if loaded_all_search:
                targets.append(homepage_target)
            else:
                targets.insert(0, homepage_target)
            seen_ids.add("homepage")

        # Run unfiltered Pickup pass right after all-restaurants & homepage so it is never
        # buried behind 60+ delivery cuisines (catches pickup-only spots and un-deduped nearby branches).
        if self.include_pickup_pass:
            pickup_all_id = "search:pickup_all"
            seen_ids.add(pickup_all_id)
            targets.append(
                SurfaceTarget(
                    surface_id=pickup_all_id,
                    kind="search_all",
                    label=(
                        "Pickup: All Restaurants (open + closed)"
                        if self.include_closed
                        else "Pickup: All Restaurants (open now)"
                    ),
                    url=self._build_search_url(order_method="pickup"),
                )
            )

        # Prefer the rich cuisine facets from /restaurants/search sorted highest-count first
        # so the largest restaurant buckets always run earliest (critical when max_cuisines is set).
        sorted_facets = sorted(
            enumerate(self._cuisine_facets),
            key=lambda pair: (-int(pair[1].get("count") or 0), pair[0]),
        )
        cuisine_candidates: list[tuple[str, str]] = []
        for _, f in sorted_facets:
            val = f.get("value", "")
            if val:
                cuisine_candidates.append((val, "facet"))
        # Merge any additional labels from the /lets-eat navigation ribbon
        seen_names_low = {c[0].lower() for c in cuisine_candidates}
        for item in self._ribbon_items:
            title = item.get("title", "")
            if title and title.lower() not in seen_names_low:
                cuisine_candidates.append((title, "ribbon"))
                seen_names_low.add(title.lower())
        # Append curated official Grubhub cuisine tags absent from the dynamic ribbon
        if self.include_supplementary_cuisines:
            for extra in SUPPLEMENTARY_GRUBHUB_CUISINES:
                if extra.lower() not in seen_names_low:
                    cuisine_candidates.append((extra, "facet"))
                    seen_names_low.add(extra.lower())

        food_cuisines_added = 0
        for label, source in cuisine_candidates:
            slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or "cuisine"
            sid = f"cuisine:{slug}"
            if sid in seen_ids:
                continue
            seen_ids.add(sid)

            skip_reason = "non_restaurant_cuisine" if is_non_restaurant_grubhub_label(label) else None
            if skip_reason is None and self.max_cuisines is not None and food_cuisines_added >= self.max_cuisines:
                continue
            if skip_reason is None:
                food_cuisines_added += 1
            url = (
                self._build_search_url(cuisine_facet=label, order_method="delivery")
                if source == "facet"
                else self._build_search_url(query_text=label, order_method="delivery")
            )
            targets.append(
                SurfaceTarget(
                    surface_id=sid,
                    kind="top_bar",
                    label=f"Cuisine: {label}",
                    url=url,
                    aria_label=label,
                    href=f'category-item-{label}',
                    status="skipped" if skip_reason else "pending",
                    skip_reason=skip_reason,
                )
            )

        # Optional per-cuisine Pickup pass (disabled when include_pickup_cuisines=False for fast runs).
        if self.include_pickup_pass and self.include_pickup_cuisines:
            for label in PICKUP_PASS_CUISINES:
                slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or "cuisine"
                sid = f"pickup:{slug}"
                if sid in seen_ids:
                    continue
                seen_ids.add(sid)
                targets.append(
                    SurfaceTarget(
                        surface_id=sid,
                        kind="top_bar",
                        label=f"Pickup Cuisine: {label}",
                        url=self._build_search_url(cuisine_facet=label, order_method="pickup"),
                        aria_label=f"Pickup {label}",
                    )
                )

        return targets

    async def open_surface(
        self, page: Any, target: SurfaceTarget, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        if target.kind == "homepage":
            if "/lets-eat" not in page.url:
                self._last_pager = None
                self._last_has_more = None
                await self.return_home(page, engine)
            return True

        # If discover_surfaces() already loaded unfiltered delivery search:all_restaurants, stay on it.
        low_cur = (page.url or "").lower()
        already_on_all_search = (
            target.surface_id == "search:all_restaurants"
            and "/search" in low_cur
            and "ordermethod=delivery" in low_cur
            and "cuisine" not in low_cur
            and "querytext=" not in low_cur
            and (not self.include_closed or "open_now%3afalse" in low_cur or "open_now:false" in low_cur)
        )
        if already_on_all_search:
            await engine.drain_responses()
            return True

        self._last_pager = None
        self._last_has_more = None
        # Navigate cleanly to the target search URL (which carries facet=open_now:false + exact cuisine facet)
        await page.goto(target.url, wait_until="domcontentloaded", timeout=60000)
        await engine.pacer.sleep_seconds(max(3.0, engine.pacer.sample_nav_settle()), context="nav_settle")
        await engine.drain_responses()

        # Verify we didn't inherit open_now:true when include_closed=True
        if self.include_closed and "open_now%3Atrue" in page.url:
            pill = page.locator('label[data-testid="toggle-tag"]:has-text("Open Now")').first
            try:
                if await pill.is_visible():
                    await engine.human_click_locator(page, pill)
                    await engine.pacer.sleep_seconds(2.5, context="toggle_open_now")
                    await engine.drain_responses()
            except Exception:
                pass
        return True

    async def advance_pagination(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        """Scroll Grubhub's bottom 'See more' button clear of sticky headers (including split-pane pickup) and click it."""
        if self._last_has_more is False:
            return False
        if self._last_pager:
            cur = _parse_int(self._last_pager.get("current_page"))
            tot = _parse_int(self._last_pager.get("total_pages"))
            if cur is not None and tot is not None and cur >= tot:
                return False

        btn = page.locator('button[data-testid="see-more-button"]').first
        try:
            if await btn.count() == 0 or not await btn.is_visible():
                return False
            if await btn.is_disabled():
                return False
        except Exception:
            return False

        metrics = await self.get_scroll_metrics(page)
        pane_rect = metrics.get("rect") if isinstance(metrics, dict) else None
        if pane_rect:
            await engine.ensure_pointer_in_rect(page, pane_rect)

        vp_h = int((metrics or {}).get("vp_h") or await page.evaluate("() => window.innerHeight"))
        pane_top = float(pane_rect["top"]) if pane_rect else 0.0
        pane_bottom = float(pane_rect["bottom"]) if pane_rect else float(vp_h)
        pane_h = max(200.0, pane_bottom - pane_top)

        safe_top = max(150.0, pane_top + 60.0)
        safe_bottom = min(float(vp_h) - 80.0, pane_bottom - 50.0)
        if safe_bottom <= safe_top + 40.0:
            safe_top = max(125.0, pane_top + 20.0)
            safe_bottom = min(float(vp_h) - 24.0, pane_bottom - 16.0)
        click_min_y = max(125.0, pane_top + 12.0)
        click_max_bottom = min(float(vp_h) - 8.0, pane_bottom - 4.0)

        # Position button safely below Grubhub's ~120px sticky top header inside the active scroll pane.
        prev_cy: float | None = None
        for _ in range(12):
            box = await btn.bounding_box()
            if not box:
                return False
            cy = box["y"] + box["height"] / 2.0
            if safe_top <= cy <= safe_bottom:
                break
            in_clickable_zone = (
                box["y"] >= click_min_y and (box["y"] + box["height"]) <= click_max_bottom
            )
            if prev_cy is not None and abs(cy - prev_cy) < 2.0:
                if in_clickable_zone:
                    break
                fresh_metrics = await self.get_scroll_metrics(page)
                fresh_rect = fresh_metrics.get("rect") if isinstance(fresh_metrics, dict) else None
                if fresh_rect:
                    pane_rect = fresh_rect
                    await engine.ensure_pointer_in_rect(page, pane_rect, force=True)
            prev_cy = cy

            if pane_rect:
                await engine.ensure_pointer_in_rect(page, pane_rect)

            target_cy = (safe_top + safe_bottom) / 2.0
            max_step = max(480, int(pane_h * 1.25))
            if cy < safe_top:
                dy = -min(max_step, max(180, int(target_cy - cy)))
            else:
                dy = min(max_step, max(180, int(cy - target_cy)))
            await engine.human_wheel(page, dy, ticks=3 if abs(dy) > 500 else 2)
            await engine.pacer.sleep_seconds(0.45, context="scroll_to_see_more")

        box = await btn.bounding_box()
        if not box or box["y"] < click_min_y or (box["y"] + box["height"]) > click_max_bottom:
            return False
        if pane_rect and (box["x"] < pane_rect["left"] or (box["x"] + box["width"]) > pane_rect["right"]):
            return False

        await engine.human_click_locator(page, btn)
        await engine.pacer.sleep_seconds(2.8, context="see_more_settle")
        await engine.drain_responses()
        return True

    async def return_home(self, page: Any, engine: "MarketplaceBrowseEngine") -> None:
        engine._current_surface_label = "homepage"
        try:
            logo = page.locator('a[href="/lets-eat"]').first
            if await logo.is_visible():
                await engine.human_click_locator(page, logo)
                for _ in range(10):
                    if "/lets-eat" in page.url:
                        break
                    await asyncio.sleep(0.5)
                if "/lets-eat" in page.url:
                    await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="return_home")
                    await engine.drain_responses()
                    return
        except Exception:
            pass
        await page.goto(f"{GRUBHUB_BASE}/lets-eat", wait_until="domcontentloaded", timeout=60000)
        await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="return_home")
        await engine.drain_responses()
