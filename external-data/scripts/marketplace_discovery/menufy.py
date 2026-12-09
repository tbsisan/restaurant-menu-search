"""Menufy (order.menufy.com) browse-discovery adapter for MarketplaceBrowseEngine.

Menufy (HungerRush's consumer ordering portal at `https://order.menufy.com/`) accepts
an address in `#address` and fires `POST https://order.menufy.com/locations` returning
a single clean JSON payload containing every nearby Menufy restaurant with exact `Lat`/`Lon`,
street address, custom `DomainUrl` (e.g. `https://www.Thaiplacemi.com/order`), `GooglePlaceId`,
Google review ratings, delivery fee, minimum order, pickup/delivery flags, open status,
and cuisines.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import TYPE_CHECKING, Any

from .adapter import MarketplaceAdapter
from .chownow import _pick_best_suggestion_index
from .models import DiscoveredStore, PageInterruption, SurfaceTarget, utc_now_iso

if TYPE_CHECKING:
    from .engine import MarketplaceBrowseEngine

MENUFY_BASE = "https://order.menufy.com"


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


def _normalize_menufy_location(
    obj: dict[str, Any],
    *,
    surface_label: str,
    default_state: str | None = None,
) -> DiscoveredStore | None:
    if not isinstance(obj, dict):
        return None
    loc_id = obj.get("LocationId")
    name = str(obj.get("Name") or "").strip()
    if loc_id is None or not name:
        return None

    store_id = str(loc_id).strip()
    domain_url = str(obj.get("DomainUrl") or "").strip()
    domain = str(obj.get("Domain") or "").strip()
    store_url = domain_url or (f"https://{domain}" if domain else None)

    lat = _parse_float(obj.get("Lat"))
    lng = _parse_float(obj.get("Lon"))
    street = str(obj.get("Address") or "").strip() or None

    cuisines: list[str] = []
    seen_c: set[str] = set()
    raw_cuis = obj.get("AllCuisines")
    if isinstance(raw_cuis, list):
        for c in raw_cuis:
            cs = str(c or "").strip()
            if cs and cs.lower() not in seen_c:
                seen_c.add(cs.lower())
                cuisines.append(cs)
    elif isinstance(obj.get("Cuisines"), str):
        for c in obj["Cuisines"].split(","):
            cs = c.strip()
            if cs and cs.lower() not in seen_c:
                seen_c.add(cs.lower())
                cuisines.append(cs)

    # Prefer GoogleReviewsRating (0-5 scale); fallback to Menufy percentage Rating / 20
    g_rating = _parse_float(obj.get("GoogleReviewsRating"))
    g_count = _parse_int(obj.get("GoogleReviewsCount"))
    if g_rating is not None and g_rating > 0:
        rating = round(g_rating, 2)
        rating_count = g_count
    else:
        m_pct = _parse_float(obj.get("Rating"))
        m_votes = _parse_int(obj.get("TotalVotes"))
        rating = round(m_pct / 20.0, 2) if (m_pct is not None and m_pct > 0 and (m_votes is None or m_votes > 0)) else None
        rating_count = m_votes

    fee_str = str(obj.get("DeliveryFee") or "").strip() or None
    fee_amt = _parse_float(obj.get("DeliveryFeeDecimal"))
    if fee_amt is None and obj.get("FreeDelivery") is True:
        fee_amt = 0.0
        fee_str = fee_str or "Free"

    open_flag = obj.get("Open")
    is_avail = bool(open_flag) if open_flag is not None else None
    next_open = str(obj.get("NextOpen") or "").strip() or None
    image_url = str(obj.get("LogoUrl") or obj.get("LogoSmallUrl") or "").strip() or None

    ts = utc_now_iso()
    return DiscoveredStore(
        platform="menufy",
        store_id=store_id,
        name=name,
        store_url=store_url,
        street_address=street,
        state=default_state,
        latitude=lat,
        longitude=lng,
        distance_miles=_parse_float(obj.get("Distance")),
        cuisines=cuisines,
        rating=rating,
        rating_count=rating_count,
        delivery_fee_str=fee_str,
        delivery_fee_amount=fee_amt,
        delivery_available=bool(obj.get("Delivery")),
        pickup_available=bool(obj.get("Carryout")),
        is_currently_available=is_avail,
        next_open_time=next_open,
        image_url=image_url,
        is_restaurant=True,
        classification_reason="menufy_restaurant_marketplace",
        is_retail_flag=False,
        business_vertical_id="RESTAURANT",
        primary_vertical_id="RESTAURANT",
        primary_vertical_ids=["RESTAURANT"],
        uri_prefix="",
        discovered_via=[surface_label],
        first_seen_at=ts,
        last_seen_at=ts,
        raw_extra={
            "domain": domain or None,
            "google_place_id": str(obj.get("GooglePlaceId") or "").strip() or None,
            "delivery_minimum": _parse_float(obj.get("DeliveryMinimum")),
            "within_delivery": bool(obj.get("WithinDelivery")) if obj.get("WithinDelivery") is not None else None,
            "curbside_pickup": bool(obj.get("CurbsidePickup")),
            "menufy_rating_pct": _parse_float(obj.get("Rating")),
            "menufy_votes": _parse_int(obj.get("TotalVotes")),
            "coupons": bool(obj.get("Coupons")),
            "quick_deals": bool(obj.get("QuickDeals")),
        },
    )


def extract_menufy_locations(
    payload: Any,
    *,
    surface_label: str = "homepage",
    default_state: str | None = None,
) -> list[DiscoveredStore]:
    """Extract normalized stores from `POST https://order.menufy.com/locations` JSON."""
    if not isinstance(payload, dict):
        return []
    locs = payload.get("Locations")
    if not isinstance(locs, list):
        return []
    stores: list[DiscoveredStore] = []
    seen: set[str] = set()
    for item in locs:
        rec = _normalize_menufy_location(item, surface_label=surface_label, default_state=default_state)
        if rec is None or rec.store_id in seen:
            continue
        seen.add(rec.store_id)
        stores.append(rec)
    return stores


class MenufyBrowseAdapter(MarketplaceAdapter):
    """Menufy (`order.menufy.com`) implementation of MarketplaceAdapter."""

    platform_name = "menufy"
    home_url = f"{MENUFY_BASE}/"

    def __init__(self) -> None:
        self._target_state: str | None = None
        self._saw_locations: bool = False
        self._last_count: int = 0
        self._location_ready: bool = False

    def should_capture_response(self, url: str, resource_type: str, content_type: str) -> bool:
        low_url = url.lower()
        ct = (content_type or "").lower()
        return "order.menufy.com/locations" in low_url and "json" in ct

    def parse_response(
        self,
        url: str,
        content_type: str,
        body_bytes: bytes,
        *,
        surface_label: str,
    ) -> list[DiscoveredStore]:
        if "order.menufy.com/locations" not in url.lower():
            return []
        # Ignore any GeoIP-initial load before set_location enters the target address
        if not self._location_ready:
            return []
        try:
            parsed = json.loads(body_bytes.decode("utf-8", errors="replace"))
        except Exception:
            return []
        stores = extract_menufy_locations(
            parsed,
            surface_label=surface_label,
            default_state=self._target_state,
        )
        self._saw_locations = True
        self._last_count = len(stores)
        return stores

    def should_scroll_surface(self, target: SurfaceTarget) -> bool:
        # Menufy returns all nearby locations in a single POST /locations payload.
        return False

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
            return PageInterruption(kind="rate_limited", detail="HTTP 429 on Menufy", url=url, status_code=429)
        if any(
            m in low_title or m in low_body
            for m in ("just a moment", "attention required", "verify you are human", "access denied", "cloudflare")
        ) and "menufy" not in low_title:
            return PageInterruption(kind="challenge", detail=f"Menufy challenge (title={title!r})", url=url, status_code=last_status)
        if last_status == 403:
            return PageInterruption(kind="blocked", detail="HTTP 403 on Menufy", url=url, status_code=403)
        return None

    async def dismiss_known_blockers(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[str]:
        return []

    async def set_location(
        self, page: Any, address: str, engine: "MarketplaceBrowseEngine"
    ) -> dict[str, Any]:
        city_token, state_token = _extract_address_tokens(address)
        self._target_state = state_token
        self._saw_locations = False
        self._location_ready = False

        await page.goto(self.home_url, wait_until="domcontentloaded", timeout=45000)
        await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
        await engine.check_interruption(page)

        inp = page.locator("#address, input[placeholder*='Enter your address' i]").first
        await inp.wait_for(state="visible", timeout=20000)
        self._location_ready = True
        await engine.human_type_locator(page, inp, address)

        # Poll up to ~6s for Google Places suggestions over proxy, then submit #FindBtn
        clicked_label: str | None = None
        candidates = page.locator(".pac-container .pac-item, [role='option']")
        has_street_num = bool(re.match(r"^\d+\s+", address.strip()))
        for _ in range(12):
            await asyncio.sleep(0.5)
            cnt = await candidates.count()
            if cnt == 0:
                continue
            visible_els: list[tuple[Any, str]] = []
            for idx in range(min(cnt, 15)):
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
                try:
                    await best_el.click(timeout=3000)
                    clicked_label = best_txt
                except Exception:
                    pass
                break

        if clicked_label is None:
            await page.keyboard.press("ArrowDown")
            await asyncio.sleep(0.35)
            await page.keyboard.press("Enter")
            clicked_label = f"keyboard_fallback:{address}"

        # Menufy requires submitting #search-form (#FindBtn) to trigger POST /locations
        await asyncio.sleep(0.8)
        await engine.drain_responses()
        if not self._saw_locations:
            find_btn = page.locator("#FindBtn, #search-form button[type='submit'], button:has-text('Find')").first
            try:
                if await find_btn.count() > 0 and await find_btn.is_visible():
                    await engine.human_click_locator(page, find_btn)
                else:
                    await page.keyboard.press("Enter")
            except Exception:
                await page.keyboard.press("Enter")

        for _ in range(30):
            await engine.drain_responses()
            if self._saw_locations:
                break
            await asyncio.sleep(0.5)

        await engine.check_interruption(page)
        if not self._saw_locations:
            raise RuntimeError(f"Menufy POST /locations did not fire for address={address!r}")

        return {
            "address": address,
            "picked_suggestion": clicked_label,
            "locations_returned": self._last_count,
        }

    async def discover_surfaces(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[SurfaceTarget]:
        return [
            SurfaceTarget(
                surface_id="homepage",
                kind="homepage",
                label="Menufy Nearby Locations",
                url=page.url,
            )
        ]

    async def open_surface(
        self, page: Any, target: SurfaceTarget, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        return target.surface_id == "homepage"

    async def return_home(self, page: Any, engine: "MarketplaceBrowseEngine") -> None:
        return None
