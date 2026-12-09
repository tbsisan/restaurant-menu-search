"""Go Halal Food (gohalalfood.com) browse-discovery adapter for MarketplaceBrowseEngine.

Intercepts Go Halal Food's clean paginated JSON REST API:
  - `GET https://api.gohalalfood.com/restaurants?page=N&limit=12&state=<ST>&latitude=...&longitude=...&sortOrder=asc`

Entering a target address on `https://gohalalfood.com/` lands on `/home`, which lists
all halal restaurants sorted by ascending distance (`sortOrder=asc`; API `distance` is in
kilometers and normalized to `distance_miles` here) via automatic infinite scroll across the
platform's national listing pool (~339 locations). Non-restaurant verticals such as Halal
Grocery Shops and Islamic Books are tagged `is_restaurant=False`.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

from .adapter import MarketplaceAdapter
from .chownow import _pick_best_suggestion_index
from .models import DiscoveredStore, PageInterruption, SurfaceTarget, utc_now_iso

if TYPE_CHECKING:
    from .engine import MarketplaceBrowseEngine

GOHALALFOOD_BASE = "https://gohalalfood.com"

NON_RESTAURANT_KEYWORDS: tuple[str, ...] = (
    "grocery",
    "grocer",
    "islamic book",
    "bookstore",
    "books",
    "supermarket",
    "meat market",
    "butcher",
    "halal market",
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
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _extract_address_tokens(address: str) -> tuple[str, str | None]:
    parts = [p.strip() for p in (address or "").split(",") if p.strip()]
    city = parts[0] if parts else (address or "").strip()
    state = None
    if len(parts) >= 2:
        m = re.match(r"^([A-Za-z]{2})\b", parts[1])
        if m and m.group(1).upper() not in ("US",):
            state = m.group(1).upper()
    return city, state


def _classify_gohalalfood_store(obj: dict[str, Any]) -> tuple[bool, str]:
    hay = " ".join(
        str(obj.get(k) or "") for k in ("category", "business_type", "cuisine_type", "name")
    ).lower()
    for kw in NON_RESTAURANT_KEYWORDS:
        if kw in hay:
            return False, f"non_restaurant_keyword:{kw}"
    return True, "gohalalfood_restaurant_marketplace"


def _normalize_gohalalfood_restaurant(
    obj: dict[str, Any],
    *,
    surface_label: str = "homepage",
) -> DiscoveredStore | None:
    if not isinstance(obj, dict):
        return None
    rid = str(obj.get("id") or "").strip()
    name = str(obj.get("name") or obj.get("doing_business_as") or "").strip()
    if not rid or not name:
        return None

    slug = str(obj.get("slug") or "").strip().lstrip("/")
    store_url = f"{GOHALALFOOD_BASE}/restaurant/{slug}/{rid}" if slug else None

    lat = _parse_float(obj.get("latitude"))
    lng = _parse_float(obj.get("longitude"))

    # Parse structured street/city/state/zip (falling back to address_json if needed)
    street = str(obj.get("street_address") or "").strip() or None
    city = str(obj.get("city") or "").strip() or None
    state = str(obj.get("state") or "").strip().upper() or None
    postal = str(obj.get("zip_code") or "").strip() or None
    addr_json_raw = obj.get("address_json")
    if isinstance(addr_json_raw, str) and addr_json_raw.strip().startswith("{"):
        try:
            aj = json.loads(addr_json_raw)
            if isinstance(aj, dict):
                if isinstance(aj.get("street_address"), list) and aj["street_address"]:
                    aj_st = ", ".join(str(x).strip() for x in aj["street_address"] if str(x).strip())
                    if aj_st:
                        street = aj_st
                city = city or (str(aj.get("city") or "").strip() or None)
                state = state or (str(aj.get("state") or "").strip().upper() or None)
                postal = postal or (str(aj.get("zip_code") or "").strip() or None)
        except Exception:
            pass

    cuisines: list[str] = []
    ct_raw = obj.get("cuisine_type")
    if isinstance(ct_raw, str) and ct_raw.strip():
        cuisines = [c.strip() for c in re.split(r"[,/|]+", ct_raw) if c.strip()]
    elif isinstance(ct_raw, list):
        cuisines = [str(c).strip() for c in ct_raw if str(c).strip()]

    avg_rating = _parse_float(obj.get("average_rating"))
    rating = round(avg_rating, 2) if (avg_rating is not None and avg_rating > 0) else None

    otype = str(obj.get("order_type") or "").upper()
    deliv_avail = otype in ("BOTH", "DELIVERY") if otype else None
    pick_avail = otype in ("BOTH", "PICKUP", "TAKEOUT") if otype else None
    is_open = obj.get("is_open") if isinstance(obj.get("is_open"), bool) else None
    image_url = str(obj.get("banner_image") or obj.get("profile_photo") or obj.get("logo") or "").strip() or None

    dist_km = _parse_float(obj.get("distance"))
    dist_mi = round(dist_km * 0.621371, 2) if dist_km is not None else None

    is_rest, reason = _classify_gohalalfood_store(obj)
    ts = utc_now_iso()
    return DiscoveredStore(
        platform="gohalalfood",
        store_id=rid,
        name=name,
        store_url=store_url,
        street_address=street,
        city=city,
        state=state,
        postal_code=postal,
        phone=str(obj.get("phone") or "").strip() or None,
        latitude=lat,
        longitude=lng,
        distance_miles=dist_mi,
        description=str(obj.get("description") or "").strip() or None,
        cuisines=cuisines,
        rating=rating,
        delivery_available=deliv_avail,
        pickup_available=pick_avail,
        is_currently_available=is_open,
        image_url=image_url,
        is_restaurant=is_rest,
        classification_reason=reason,
        is_retail_flag=not is_rest,
        business_vertical_id="RESTAURANT" if is_rest else "RETAIL",
        primary_vertical_id="RESTAURANT" if is_rest else "RETAIL",
        primary_vertical_ids=["RESTAURANT"] if is_rest else ["RETAIL"],
        uri_prefix="restaurant",
        discovered_via=[surface_label],
        first_seen_at=ts,
        last_seen_at=ts,
        raw_extra={
            "slug": slug or None,
            "distance_km": dist_km,
            "website": str(obj.get("website") or obj.get("website_link") or "").strip() or None,
            "menu_source": obj.get("menu_source"),
            "menu_source_link": obj.get("menu_source_link"),
            "accepting_orders": obj.get("accepting_orders"),
            "order_type": otype or None,
            "business_type": obj.get("business_type"),
            "category": obj.get("category"),
            "catering_enabled": obj.get("catering_enabled"),
            "clover_enabled": obj.get("clover_enabled"),
        },
    )


def extract_gohalalfood_restaurants(
    payload: Any,
    *,
    url: str = "",
    surface_label: str = "homepage",
) -> tuple[list[DiscoveredStore], dict[str, Any]]:
    """Extract normalized stores + pagination info from `api.gohalalfood.com/restaurants` JSON."""
    if not isinstance(payload, dict):
        return [], {}
    data_wrap = payload.get("data")
    if isinstance(data_wrap, dict):
        items = data_wrap.get("data")
        total = _parse_int(data_wrap.get("total"))
    elif isinstance(data_wrap, list):
        items = data_wrap
        total = _parse_int(payload.get("total"))
    else:
        return [], {}

    if not isinstance(items, list):
        return [], {}

    qs = parse_qs(urlparse(url).query)
    page_num = _parse_int((qs.get("page") or [None])[0]) or 1
    limit = _parse_int((qs.get("limit") or [None])[0]) or len(items) or 12

    stores: list[DiscoveredStore] = []
    seen: set[str] = set()
    for raw in items:
        rec = _normalize_gohalalfood_restaurant(raw, surface_label=surface_label)
        if rec is None or rec.store_id in seen:
            continue
        seen.add(rec.store_id)
        stores.append(rec)

    has_more = bool(items) and (total is None or (page_num * limit) < total)
    pag = {
        "page": page_num,
        "limit": limit,
        "returned": len(items),
        "total": total,
        "has_more": has_more,
    }
    return stores, pag


class GoHalalFoodBrowseAdapter(MarketplaceAdapter):
    """Go Halal Food (`gohalalfood.com`) implementation of MarketplaceAdapter."""

    platform_name = "gohalalfood"
    home_url = f"{GOHALALFOOD_BASE}/"

    def __init__(self, *, max_distance_miles: float | None = 25.0) -> None:
        self.max_distance_miles = max_distance_miles
        self._location_ready: bool = False
        self._saw_api: bool = False
        self._last_pag: dict[str, Any] = {}
        self._passed_distance_cap: bool = False

    def should_capture_response(self, url: str, resource_type: str, content_type: str) -> bool:
        low_url = url.lower()
        ct = (content_type or "").lower()
        if "api.gohalalfood.com/restaurants" not in low_url or "json" not in ct:
            return False
        # Skip global `/with-active-offers` promo dump; capture only location-sorted `/restaurants` pages
        path = urlparse(low_url).path.rstrip("/")
        return path == "/restaurants"

    def parse_response(
        self,
        url: str,
        content_type: str,
        body_bytes: bytes,
        *,
        surface_label: str,
    ) -> list[DiscoveredStore]:
        if not self._location_ready:
            return []
        try:
            parsed = json.loads(body_bytes.decode("utf-8", errors="replace"))
        except Exception:
            return []
        stores, pag = extract_gohalalfood_restaurants(parsed, url=url, surface_label=surface_label)
        if pag:
            self._last_pag = pag
        self._saw_api = True
        # Results are sorted ascending by distance (`sortOrder=asc`); stop scrolling once
        # every item on the page exceeds `max_distance_miles` (if configured).
        if self.max_distance_miles is not None and stores:
            dists = [s.distance_miles for s in stores if s.distance_miles is not None]
            if dists and min(dists) > self.max_distance_miles:
                self._passed_distance_cap = True
        return stores

    def should_scroll_surface(self, target: SurfaceTarget) -> bool:
        if self._passed_distance_cap:
            return False
        if not self._last_pag:
            return True
        return bool(self._last_pag.get("has_more", False))

    def detect_interruption(
        self,
        url: str,
        title: str,
        body_text: str,
        last_status: int | None,
    ) -> PageInterruption | None:
        low_title = (title or "").lower()
        low_body = (body_text or "")[:3000].lower()
        if last_status == 429:
            return PageInterruption(kind="rate_limited", detail="HTTP 429 on Go Halal Food", url=url, status_code=429)
        if any(
            m in low_title or m in low_body
            for m in ("just a moment", "attention required", "verify you are human", "access denied", "cloudflare")
        ) and "halal" not in low_title:
            return PageInterruption(kind="challenge", detail=f"Go Halal Food challenge (title={title!r})", url=url, status_code=last_status)
        if last_status == 403:
            return PageInterruption(kind="blocked", detail="HTTP 403 on Go Halal Food", url=url, status_code=403)
        return None

    async def dismiss_known_blockers(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[str]:
        return []

    async def set_location(
        self, page: Any, address: str, engine: "MarketplaceBrowseEngine"
    ) -> dict[str, Any]:
        city_token, state_token = _extract_address_tokens(address)
        self._location_ready = False
        self._saw_api = False
        self._last_pag = {}
        self._passed_distance_cap = False

        await page.goto(self.home_url, wait_until="domcontentloaded", timeout=45000)
        await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
        await engine.check_interruption(page)

        inp = page.locator("input[placeholder*='Enter address' i], input[placeholder*='address' i], input[type='text']").first
        await inp.wait_for(state="visible", timeout=20000)
        self._location_ready = True
        await engine.human_type_locator(page, inp, address)

        # Wait up to ~8s for Google Places / custom autocomplete suggestions to render over proxy
        clicked_label: str | None = None
        candidates = page.locator("[role='option'], .pac-item, ul li, div[class*='suggest'] *")
        has_street_num = bool(re.match(r"^\d+\s+", address.strip()))
        for _ in range(16):
            await asyncio.sleep(0.5)
            cnt = await candidates.count()
            visible_els: list[tuple[Any, str]] = []
            for idx in range(min(cnt, 25)):
                el = candidates.nth(idx)
                try:
                    if not await el.is_visible():
                        continue
                    txt = re.sub(r"\s+", " ", (await el.inner_text(timeout=1500) or "").strip())
                    if txt and len(txt) <= 120:
                        visible_els.append((el, txt))
                except Exception:
                    continue
            best_idx = _pick_best_suggestion_index(
                [t for _, t in visible_els],
                city_token=city_token,
                state_token=state_token,
                has_street_number=has_street_num,
            )
            if best_idx is not None:
                best_el, best_txt = visible_els[best_idx]
                await engine.human_click_locator(page, best_el)
                clicked_label = best_txt
                break

        if clicked_label is None:
            exact = f"{city_token}, {state_token}" if state_token else city_token
            loc = page.locator(f"text={exact}").first
            if await loc.count() > 0 and await loc.is_visible():
                clicked_label = re.sub(r"\s+", " ", (await loc.inner_text() or "").strip())
                await engine.human_click_locator(page, loc)
            else:
                await page.keyboard.press("ArrowDown")
                await asyncio.sleep(0.35)
                await page.keyboard.press("Enter")
                clicked_label = f"keyboard_fallback:{address}"

        for step in range(30):
            await engine.drain_responses()
            if self._saw_api:
                break
            if step == 6 and urlparse(page.url).path.rstrip("/") == "":
                # Retry Enter / submit button if suggestion selection populated input without auto-submitting
                for btn_sel in ("button:has-text('Find')", "button:has-text('Search')", "button[type='submit']"):
                    btn = page.locator(btn_sel).first
                    try:
                        if await btn.count() > 0 and await btn.is_visible():
                            await engine.human_click_locator(page, btn)
                            break
                    except Exception:
                        pass
            await asyncio.sleep(0.5)

        await engine.check_interruption(page)
        if not self._saw_api:
            raise RuntimeError(f"Go Halal Food /restaurants API did not fire for address={address!r} (url={page.url!r})")

        return {
            "address": address,
            "picked_suggestion": clicked_label,
            "url": page.url,
            "pagination": dict(self._last_pag),
        }

    async def discover_surfaces(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[SurfaceTarget]:
        return [
            SurfaceTarget(
                surface_id="homepage",
                kind="homepage",
                label="Go Halal Food Nearby Restaurants",
                url=page.url,
            )
        ]

    async def open_surface(
        self, page: Any, target: SurfaceTarget, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        return target.surface_id == "homepage"

    async def return_home(self, page: Any, engine: "MarketplaceBrowseEngine") -> None:
        return None
