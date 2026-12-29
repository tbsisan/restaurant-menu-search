"""Slice (slicelife.com) browse-discovery adapter for MarketplaceBrowseEngine.

Intercepts Slice's native JSON search endpoints:
  - `GET  https://consumer.prod.slicelife.com/services/location/location-from-place-id`
  - `POST https://consumer.prod.slicelife.com/services/search/v1/discover/shops`

Typing an address on `https://slicelife.com/` and selecting the matching autocomplete
suggestion lands on `/shop/search?address=...&placeId=...` and triggers a single
`discover/shops` POST returning up to 50 active local pizzerias/restaurants within
10 miles (open + closed, delivery + pickup) with exact coordinates, street address,
phone, ratings, delivery fee, ETA, and even the shop's own Slice-powered `domain_name`.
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

SLICE_BASE = "https://slicelife.com"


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


def _format_eta(eta: Any) -> str | None:
    if not isinstance(eta, dict):
        return None
    mn = _parse_int(eta.get("min_delivery"))
    mx = _parse_int(eta.get("max_delivery"))
    if mn is None or mx is None:
        mn = _parse_int(eta.get("min_pickup"))
        mx = _parse_int(eta.get("max_pickup"))
    if mn is not None and mx is not None and mx > 0:
        return f"{mn}-{mx} min"
    return None


def _normalize_slice_shop(obj: dict[str, Any], *, surface_label: str) -> DiscoveredStore | None:
    """Normalize a single item from Slice's `discover/shops` `data[]` array."""
    if not isinstance(obj, dict):
        return None
    store_id = str(obj.get("id") or obj.get("shop_id") or "").strip()
    name = str(obj.get("name") or obj.get("title") or "").strip()
    if not store_id or not name:
        return None

    web_slug = str(obj.get("web_slug") or "").strip().lstrip("/")
    slug = str(obj.get("slug") or "").strip()
    store_url = f"{SLICE_BASE}/restaurants/{web_slug}/menu" if web_slug else None

    loc = obj.get("location") if isinstance(obj.get("location"), dict) else {}
    lat = _parse_float(loc.get("latitude"))
    lng = _parse_float(loc.get("longitude"))

    # Cuisines
    cuisines: list[str] = []
    seen_c: set[str] = set()
    style = str(obj.get("cuisine_style") or "").strip()
    if style:
        cuisines.append(style)
        seen_c.add(style.lower())
    for c in obj.get("cuisines") or []:
        cname = str(c.get("name") if isinstance(c, dict) else c or "").strip()
        if cname and cname.lower() not in seen_c:
            seen_c.add(cname.lower())
            cuisines.append(cname)

    # Rating
    rinfo = obj.get("rating_info") if isinstance(obj.get("rating_info"), dict) else {}
    rcount = _parse_int(rinfo.get("count"))
    rval = _parse_float(rinfo.get("value") if rinfo.get("value") is not None else rinfo.get("display"))
    visible = rinfo.get("should_display")
    rating = round(rval, 2) if (rval is not None and (rcount is None or rcount > 0) and 0 < rval <= 5) else None
    if visible is False:
        rating = None

    # Delivery / pickup availability & fee
    dinfo = obj.get("delivery_info") if isinstance(obj.get("delivery_info"), dict) else {}
    fee_amount = _parse_float(dinfo.get("fee_amount"))
    fee_str = f"${fee_amount:.2f}" if fee_amount is not None else None
    is_open_del = obj.get("is_open_for_delivery")
    is_open_pick = obj.get("is_open_for_pickup")
    delivery_avail = bool(
        dinfo.get("delivers_to_user")
        or is_open_del
        or obj.get("schedule_delivery")
        or obj.get("delivery_provider")
    )
    pickup_avail = bool(is_open_pick or obj.get("schedule_pickup") or obj.get("pickup_minimum") is not None)
    is_avail = (
        bool(is_open_del or is_open_pick)
        if (isinstance(is_open_del, bool) or isinstance(is_open_pick, bool))
        else None
    )

    next_open = obj.get("next_opening_pickup") or obj.get("next_opening_delivery")
    next_open_str = str(next_open).strip() if next_open else None
    image_url = str(obj.get("hero_image_url") or obj.get("image_url") or "").strip() or None
    phone = str(obj.get("phone") or "").strip() or None
    street = str(obj.get("address") or "").strip() or None
    city = str(obj.get("city") or "").strip() or None
    state = str(obj.get("state") or "").strip() or None
    postal = str(obj.get("zip_code") or "").strip() or None

    ts = utc_now_iso()
    return DiscoveredStore(
        platform="slice",
        store_id=store_id,
        name=name,
        store_url=store_url,
        street_address=street,
        city=city,
        state=state,
        postal_code=postal,
        phone=phone,
        latitude=lat,
        longitude=lng,
        distance_miles=_parse_float(obj.get("distance_to_user")),
        cuisines=cuisines,
        rating=rating,
        rating_count=rcount,
        delivery_fee_str=fee_str,
        delivery_fee_amount=fee_amount,
        delivery_available=delivery_avail,
        pickup_available=pickup_avail,
        is_currently_available=is_avail,
        next_open_time=next_open_str,
        eta_str=_format_eta(obj.get("eta")),
        image_url=image_url,
        is_restaurant=True,
        classification_reason="slice_pizzeria_marketplace",
        is_retail_flag=False,
        business_vertical_id="RESTAURANT",
        primary_vertical_id="RESTAURANT",
        primary_vertical_ids=["RESTAURANT"],
        uri_prefix="restaurants",
        discovered_via=[surface_label],
        first_seen_at=ts,
        last_seen_at=ts,
        raw_extra={
            "rating_should_display": visible if isinstance(visible, bool) else None,
            "shop_id": _parse_int(obj.get("shop_id")),
            "slug": slug or None,
            "web_slug": web_slug or None,
            "domain_name": str(obj.get("domain_name") or "").strip() or None,
            "delivery_provider": str(obj.get("delivery_provider") or "").strip() or None,
            "minimum_order": _parse_float(dinfo.get("minimum_order")),
            "is_acquired": obj.get("is_acquired"),
            "has_menu": obj.get("has_menu"),
            "has_coupons": obj.get("has_coupons"),
            "discount_percent": _parse_float(obj.get("discount_percent")),
            "accepts_scheduled_orders": obj.get("accepts_scheduled_orders"),
            "third_party_delivery_enabled": obj.get("third_party_delivery_enabled"),
            "timezone": obj.get("timezone"),
        },
    )


def extract_slice_shops(payload: Any, *, surface_label: str = "homepage") -> list[DiscoveredStore]:
    """Extract normalized stores from Slice's `discover/shops` JSON payload."""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    stores: list[DiscoveredStore] = []
    seen: set[str] = set()
    for item in data:
        rec = _normalize_slice_shop(item, surface_label=surface_label)
        if rec is None or rec.store_id in seen:
            continue
        seen.add(rec.store_id)
        stores.append(rec)
    return stores


class SliceBrowseAdapter(MarketplaceAdapter):
    """Slice (slicelife.com) implementation of MarketplaceAdapter."""

    platform_name = "slice"
    home_url = f"{SLICE_BASE}/"

    def __init__(self) -> None:
        self._location_info: dict[str, Any] = {}
        self._search_url: str | None = None
        self._last_total_results: int | None = None
        self._saw_discover_shops: bool = False

    def should_capture_response(self, url: str, resource_type: str, content_type: str) -> bool:
        low_url = url.lower()
        ct = (content_type or "").lower()
        if "slicelife.com" not in low_url or "json" not in ct:
            return False
        if "/services/search/v1/discover/shops" in low_url:
            return True
        if "/services/location/location-from-place-id" in low_url:
            return True
        return False

    def parse_response(
        self,
        url: str,
        content_type: str,
        body_bytes: bytes,
        *,
        surface_label: str,
    ) -> list[DiscoveredStore]:
        low_url = url.lower()
        try:
            parsed = json.loads(body_bytes.decode("utf-8", errors="replace"))
        except Exception:
            return []
        if not isinstance(parsed, dict):
            return []

        if "/services/location/location-from-place-id" in low_url:
            if parsed.get("latitude") is not None and parsed.get("longitude") is not None:
                self._location_info = {
                    "full_address_string": parsed.get("full_address_string"),
                    "city": parsed.get("city"),
                    "state": parsed.get("state"),
                    "zip_code": parsed.get("zip_code"),
                    "latitude": _parse_float(parsed.get("latitude")),
                    "longitude": _parse_float(parsed.get("longitude")),
                }
            return []

        if "/services/search/v1/discover/shops" in low_url:
            self._saw_discover_shops = True
            meta = parsed.get("meta") if isinstance(parsed.get("meta"), dict) else {}
            pag = meta.get("pagination") if isinstance(meta.get("pagination"), dict) else {}
            self._last_total_results = _parse_int(pag.get("total_results"))
            return extract_slice_shops(parsed, surface_label=surface_label)

        return []

    def should_scroll_surface(self, target: SurfaceTarget) -> bool:
        # Slice /shop/search fetches up to 50 shops within 10 miles in one discover/shops
        # POST with no pagination controls beyond 50; multi-anchor overlap handles >50 metros.
        return False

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
                detail="HTTP 429 rate limited on Slice",
                url=url,
                status_code=429,
            )
        if any(
            m in low_title or m in low_body
            for m in (
                "just a moment",
                "attention required",
                "verify you are human",
                "checking your browser",
                "access denied",
                "perimeterx",
                "px-captcha",
                "bot detection",
            )
        ):
            return PageInterruption(
                kind="challenge",
                detail=f"Slice anti-bot challenge (title={title!r})",
                url=url,
                status_code=last_status,
            )
        if last_status == 403:
            return PageInterruption(
                kind="blocked",
                detail="HTTP 403 blocked on Slice",
                url=url,
                status_code=403,
            )
        if "/login" in low_url or "/sign-in" in low_url:
            return PageInterruption(
                kind="login_required",
                detail=f"Redirected to Slice login: {url}",
                url=url,
                status_code=last_status,
            )
        return None

    async def dismiss_known_blockers(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[str]:
        dismissed: list[str] = []
        for label, sel in (
            ("cookie_accept", "button#onetrust-accept-btn-handler, button:has-text('Accept All')"),
            ("close_modal", "button[aria-label='Close dialog']:visible"),
        ):
            try:
                loc = page.locator(sel).first
                if await loc.count() > 0 and await loc.is_visible():
                    await engine.human_click_locator(page, loc)
                    await engine.pacer.sleep_seconds(0.8, context=f"dismiss_{label}")
                    dismissed.append(label)
            except Exception:
                pass
        return dismissed

    async def set_location(
        self, page: Any, address: str, engine: "MarketplaceBrowseEngine"
    ) -> dict[str, Any]:
        city_token, state_token = _extract_address_tokens(address)
        saved_loc = engine.storage.state.get("location_result")
        if (
            isinstance(saved_loc, dict)
            and str(saved_loc.get("address") or "").strip().lower() == address.strip().lower()
            and str(saved_loc.get("search_url") or "").startswith(f"{SLICE_BASE}/shop/search")
        ):
            saved_url = str(saved_loc["search_url"])
            self._saw_discover_shops = False
            await page.goto(saved_url, wait_until="domcontentloaded", timeout=45000)
            await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
            for _ in range(16):
                await engine.drain_responses()
                if self._saw_discover_shops:
                    break
                await asyncio.sleep(0.5)
            await engine.check_interruption(page)
            if self._saw_discover_shops:
                self._search_url = page.url
                return {
                    **saved_loc,
                    "resumed": True,
                    "total_results": self._last_total_results,
                }

        self._saw_discover_shops = False
        self._location_info = {}
        await page.goto(self.home_url, wait_until="domcontentloaded", timeout=45000)
        await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
        await engine.check_interruption(page)
        await self.dismiss_known_blockers(page, engine)

        inp = page.locator("input[aria-label='Enter an address'], input[placeholder='Enter an address']").first
        await inp.wait_for(state="visible", timeout=20000)
        await engine.human_type_locator(page, inp, address)

        # Poll up to ~8s for autocomplete suggestions matching target city + state (fail-closed state check)
        clicked_label: str | None = None
        candidates = page.locator(
            ".pac-container .pac-item, .pac-item, [role='option'], [role='listbox'] li, [role='listbox'] button, ul[class*='suggest'] li, ul[class*='auto'] li"
        )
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
            # Fallback: keyboard ArrowDown + Enter on autocomplete
            await page.keyboard.press("ArrowDown")
            await asyncio.sleep(0.4)
            await page.keyboard.press("Enter")
            clicked_label = f"keyboard_fallback:{address}"

        # Wait up to 15s for navigation to /shop/search and discover/shops POST response
        for step in range(30):
            await engine.drain_responses()
            if "/shop/search" in (page.url or "") and self._saw_discover_shops:
                break
            if step == 6 and "/shop/search" not in (page.url or ""):
                for btn_sel in ("button:has-text('Find Pizza')", "button:has-text('Search')", "button[type='submit']"):
                    btn = page.locator(btn_sel).first
                    try:
                        if await btn.count() > 0 and await btn.is_visible():
                            await engine.human_click_locator(page, btn)
                            break
                    except Exception:
                        pass
            await asyncio.sleep(0.5)

        await engine.check_interruption(page)
        if not self._saw_discover_shops:
            raise RuntimeError(
                f"Slice discover/shops API did not fire after setting location={address!r} (url={page.url!r})"
            )

        # Verify state match if geocoded location was captured
        got_state = str(self._location_info.get("state") or "").strip().upper()
        if state_token and got_state and got_state != state_token:
            raise RuntimeError(
                f"Slice location state mismatch: requested {state_token!r} for {address!r}, got {self._location_info!r}"
            )

        self._search_url = page.url
        return {
            "address": address,
            "picked_suggestion": clicked_label,
            "search_url": self._search_url,
            "geocoded": self._location_info,
            "total_results": self._last_total_results,
        }

    async def discover_surfaces(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[SurfaceTarget]:
        city = self._location_info.get("city") or "Search"
        state = self._location_info.get("state") or ""
        label = f"Slice Search: {city}, {state}".strip(", ")
        return [
            SurfaceTarget(
                surface_id="homepage",
                kind="homepage",
                label=label,
                url=self._search_url or page.url,
            )
        ]

    async def open_surface(
        self, page: Any, target: SurfaceTarget, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        if target.surface_id == "homepage" and self._saw_discover_shops and "/shop/search" in (page.url or ""):
            return True
        if target.url:
            self._saw_discover_shops = False
            await page.goto(target.url, wait_until="domcontentloaded", timeout=45000)
            await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
            for _ in range(16):
                await engine.drain_responses()
                if self._saw_discover_shops:
                    break
                await asyncio.sleep(0.5)
            return True
        return False

    async def return_home(self, page: Any, engine: "MarketplaceBrowseEngine") -> None:
        if self._search_url and page.url != self._search_url:
            await page.goto(self._search_url, wait_until="domcontentloaded", timeout=45000)
            await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
