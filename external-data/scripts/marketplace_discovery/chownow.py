"""ChowNow (chownow.com) browse-discovery adapter for MarketplaceBrowseEngine.

Intercepts ChowNow's clean consumer REST API:
  - `GET https://api.chownow.com/api/restaurant?pf=1&...&u_lat=...&u_lon=...&limit=30`

Returns structured restaurant objects with exact `id`, `restaurant_company_id`,
canonical ordering URL (`https://www.chownow.com/order/<company_id>/locations/<id>`),
full street address, city, state, ZIP, exact lat/lon, phone, cuisines, pickup/delivery
flags, next open times, and pagination metadata (`total`, `next`, `offset`, `limit`).
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from .adapter import MarketplaceAdapter
from .models import DiscoveredStore, PageInterruption, SurfaceTarget, utc_now_iso

if TYPE_CHECKING:
    from .engine import MarketplaceBrowseEngine

CHOWNOW_BASE = "https://www.chownow.com"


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


def _pick_chownow_image(media: Any) -> str | None:
    if isinstance(media, dict):
        for k in ("hero", "cover", "logo", "thumbnail", "image", "url"):
            v = media.get(k)
            if isinstance(v, str) and v.startswith("http"):
                return v
            if isinstance(v, dict):
                for subk in ("url", "src", "large", "medium"):
                    sv = v.get(subk)
                    if isinstance(sv, str) and sv.startswith("http"):
                        return sv
    return None


def _normalize_chownow_restaurant(obj: dict[str, Any], *, surface_label: str) -> DiscoveredStore | None:
    if not isinstance(obj, dict):
        return None
    loc_id = str(obj.get("id") or "").strip()
    name = str(obj.get("name") or obj.get("short_name") or "").strip()
    if not loc_id or not name:
        return None

    company_id = str(obj.get("restaurant_company_id") or "").strip()
    store_url = (
        f"{CHOWNOW_BASE}/order/{company_id}/locations/{loc_id}"
        if company_id
        else f"{CHOWNOW_BASE}/order/locations/{loc_id}"
    )

    addr = obj.get("address") if isinstance(obj.get("address"), dict) else {}
    street = str(addr.get("street_address1") or "").strip() or None
    if street and addr.get("street_address2"):
        street = f"{street} {str(addr['street_address2']).strip()}".strip()
    city = str(addr.get("city") or "").strip() or None
    state = str(addr.get("state") or "").strip().upper() or None
    postal = str(addr.get("zip") or "").strip() or None
    lat = _parse_float(addr.get("latitude"))
    lng = _parse_float(addr.get("longitude"))

    cuisines: list[str] = []
    seen_c: set[str] = set()
    pc = obj.get("primary_cuisine")
    if isinstance(pc, str) and pc.strip():
        cuisines.append(pc.strip())
        seen_c.add(pc.strip().lower())
    for c in obj.get("cuisines") or []:
        cname = str(c.get("name") if isinstance(c, dict) else c or "").strip()
        if cname and cname.lower() not in seen_c:
            seen_c.add(cname.lower())
            cuisines.append(cname)

    deliv_avail = obj.get("is_delivery_available")
    pick_avail = obj.get("is_pickup_available")
    next_open = obj.get("next_pickup_time") or obj.get("next_delivery_time")

    ts = utc_now_iso()
    return DiscoveredStore(
        platform="chownow",
        store_id=loc_id,
        name=name,
        store_url=store_url,
        chain_id=company_id or None,
        street_address=street,
        city=city,
        state=state,
        postal_code=postal,
        phone=str(obj.get("phone") or "").strip() or None,
        latitude=lat,
        longitude=lng,
        distance_miles=_parse_float(obj.get("distance")),
        cuisines=cuisines,
        delivery_available=bool(deliv_avail) if isinstance(deliv_avail, bool) else None,
        pickup_available=bool(pick_avail) if isinstance(pick_avail, bool) else None,
        next_open_time=str(next_open).strip() if next_open else None,
        image_url=_pick_chownow_image(obj.get("media")),
        is_restaurant=True,
        classification_reason="chownow_restaurant_marketplace",
        is_retail_flag=False,
        business_vertical_id="RESTAURANT",
        primary_vertical_id="RESTAURANT",
        primary_vertical_ids=["RESTAURANT"],
        uri_prefix="order",
        discovered_via=[surface_label],
        first_seen_at=ts,
        last_seen_at=ts,
        raw_extra={
            "restaurant_company_id": company_id or None,
            "short_name": obj.get("short_name"),
            "is_curbside_available": obj.get("is_curbside_available"),
            "has_automatic_discount": obj.get("has_automatic_discount"),
            "discount_label": obj.get("default_automatic_discount_label"),
            "low_cost_delivery_label": obj.get("low_cost_delivery_label"),
        },
    )


def extract_chownow_restaurants(
    payload: Any,
    *,
    surface_label: str = "homepage",
) -> tuple[list[DiscoveredStore], dict[str, Any]]:
    """Extract normalized stores + pagination info from `api.chownow.com/api/restaurant` JSON."""
    if not isinstance(payload, dict):
        return [], {}
    items = payload.get("restaurants")
    if not isinstance(items, list):
        return [], {}
    stores: list[DiscoveredStore] = []
    seen: set[str] = set()
    for raw in items:
        rec = _normalize_chownow_restaurant(raw, surface_label=surface_label)
        if rec is None or rec.store_id in seen:
            continue
        seen.add(rec.store_id)
        stores.append(rec)
    pag = {
        "total": _parse_int(payload.get("total")),
        "offset": _parse_int(payload.get("offset")),
        "limit": _parse_int(payload.get("limit")),
        "has_next": bool(payload.get("next")),
    }
    return stores, pag


def _pick_best_suggestion_index(
    texts: list[str],
    *,
    city_token: str,
    state_token: str | None,
    has_street_number: bool = False,
) -> int | None:
    """Prefer exact city+state matches over street-name lookalikes like 'Southgate DrivePlainwell, MI'."""
    ct = re.escape(city_token)
    st = re.escape(state_token) if state_token else ""
    exact_re = re.compile(rf"^{ct}[\s,]+{st}\b" if st else rf"^{ct}\b", flags=re.I)
    road_re = re.compile(
        rf"\b{ct}\s+(?:dr|drive|rd|road|st|street|ave|avenue|ln|lane|blvd|boulevard|ct|court|way|pl|place|pkwy|parkway|cir|circle|ter|terrace|trl|trail|mill)\b",
        flags=re.I,
    )

    # Split concatenated Google Places spans like "Southgate DrivePlainwell, MI" or "SouthgateMI, USA"
    norm_texts = [re.sub(r"([a-z])([A-Z])", r"\1 \2", t) for t in texts]

    # Pass 1: exact city + state prefix (e.g. "Southgate, MI, USA" or "SouthgateMI, USA")
    for i, norm in enumerate(norm_texts):
        if exact_re.search(norm):
            if not has_street_number and road_re.search(norm):
                continue
            return i

    # Pass 2: general match containing city + state while skipping street-name lookalikes
    for i, norm in enumerate(norm_texts):
        if city_token.lower() not in norm.lower():
            continue
        if st and not re.search(rf"\b{st}\b", norm, flags=re.I):
            continue
        if not has_street_number and road_re.search(norm):
            continue
        return i
    return None


class ChowNowBrowseAdapter(MarketplaceAdapter):
    """ChowNow (`chownow.com`) implementation of MarketplaceAdapter."""

    platform_name = "chownow"
    home_url = f"{CHOWNOW_BASE}/"

    def __init__(self) -> None:
        self._saw_api: bool = False
        self._location_ready: bool = False
        self._last_pag: dict[str, Any] = {}
        self._search_url: str | None = None

    def should_capture_response(self, url: str, resource_type: str, content_type: str) -> bool:
        low_url = url.lower()
        ct = (content_type or "").lower()
        if "api.chownow.com/api/restaurant" not in low_url or "json" not in ct:
            return False
        path = urlparse(low_url).path.rstrip("/")
        return path == "/api/restaurant"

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
        stores, pag = extract_chownow_restaurants(parsed, surface_label=surface_label)
        if pag:
            self._last_pag = pag
        self._saw_api = True
        return stores

    def should_scroll_surface(self, target: SurfaceTarget) -> bool:
        return bool(self._last_pag.get("has_next", False))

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
            return PageInterruption(kind="rate_limited", detail="HTTP 429 on ChowNow", url=url, status_code=429)
        if any(
            m in low_title or m in low_body
            for m in ("just a moment", "attention required", "verify you are human", "access denied", "cloudflare")
        ) and "chownow" not in low_title:
            return PageInterruption(kind="challenge", detail=f"ChowNow challenge (title={title!r})", url=url, status_code=last_status)
        if last_status == 403:
            return PageInterruption(kind="blocked", detail="HTTP 403 on ChowNow", url=url, status_code=403)
        return None

    async def dismiss_known_blockers(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[str]:
        dismissed: list[str] = []
        for label, sel in (
            ("cookie_accept", "button#onetrust-accept-btn-handler, button:has-text('Accept All')"),
        ):
            try:
                loc = page.locator(sel).first
                if await loc.count() > 0 and await loc.is_visible():
                    await engine.human_click_locator(page, loc)
                    await engine.pacer.sleep_seconds(0.6, context=f"dismiss_{label}")
                    dismissed.append(label)
            except Exception:
                pass
        return dismissed

    async def set_location(
        self, page: Any, address: str, engine: "MarketplaceBrowseEngine"
    ) -> dict[str, Any]:
        city_token, state_token = _extract_address_tokens(address)
        self._saw_api = False
        self._last_pag = {}
        self._location_ready = False

        await page.goto(self.home_url, wait_until="domcontentloaded", timeout=45000)
        await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
        await engine.check_interruption(page)
        await self.dismiss_known_blockers(page, engine)

        inp = page.locator("input[placeholder*='Enter city' i], input[placeholder*='address' i], input[type='search']").first
        await inp.wait_for(state="visible", timeout=20000)
        self._location_ready = True
        await engine.human_type_locator(page, inp, address)

        # Wait up to ~8s for Google Places (.pac-item) / listbox suggestions to render over proxy
        clicked_label: str | None = None
        candidates = page.locator(".pac-container .pac-item, .pac-item, [role='option'], [role='listbox'] li")
        has_street_num = bool(re.match(r"^\d+\s+", address.strip()))
        for _ in range(16):
            await asyncio.sleep(0.5)
            cnt = await candidates.count()
            if cnt == 0:
                continue
            visible_els: list[tuple[Any, str]] = []
            for idx in range(min(cnt, 20)):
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
            await page.keyboard.press("ArrowDown")
            await asyncio.sleep(0.35)
            await page.keyboard.press("Enter")
            clicked_label = f"keyboard_fallback:{address}"

        for _ in range(30):
            await engine.drain_responses()
            if self._saw_api:
                break
            await asyncio.sleep(0.5)

        await engine.check_interruption(page)
        if not self._saw_api:
            raise RuntimeError(f"ChowNow /api/restaurant did not fire for address={address!r} (url={page.url!r})")

        self._search_url = page.url
        return {
            "address": address,
            "picked_suggestion": clicked_label,
            "search_url": self._search_url,
            "pagination": dict(self._last_pag),
        }

    async def discover_surfaces(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[SurfaceTarget]:
        return [
            SurfaceTarget(
                surface_id="homepage",
                kind="homepage",
                label="ChowNow Nearby Restaurants",
                url=self._search_url or page.url,
            )
        ]

    async def open_surface(
        self, page: Any, target: SurfaceTarget, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        return target.surface_id == "homepage"

    async def return_home(self, page: Any, engine: "MarketplaceBrowseEngine") -> None:
        return None
