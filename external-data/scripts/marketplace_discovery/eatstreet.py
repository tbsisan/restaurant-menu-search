"""EatStreet (eatstreet.com) browse-discovery adapter for MarketplaceBrowseEngine.

Intercepts EatStreet's native JSON restaurant-card API:
  - `GET https://eatstreet.com/api/v2/restaurant-cards/locales/<locale-slug>[?espOrderType=takeout]`
  - `GET https://eatstreet.com/api/v2/locales` (directory of active EatStreet metro locales)

Because EatStreet groups suburbs under metro locales (e.g. `detroit-mi`, `ann-arbor-mi`,
`eastlansing-mi`, `grandrapids-mi` in Michigan), `set_location` checks the requested
`<city>-<state>` locale first and, when a suburb has no standalone EatStreet locale,
resolves the matching state metro locale (e.g. `detroit-mi` for Detroit/Downriver cities)
and captures both delivery and takeout (`?espOrderType=takeout`) surfaces.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

from .adapter import MarketplaceAdapter
from .models import DiscoveredStore, PageInterruption, SurfaceTarget, utc_now_iso

if TYPE_CHECKING:
    from .engine import MarketplaceBrowseEngine

EATSTREET_BASE = "https://eatstreet.com"

# Known Detroit-metro Downriver suburbs mapped to EatStreet's `detroit-mi` locale
_METRO_DETROIT_CITIES: frozenset[str] = frozenset(
    {
        "allen park",
        "belleville",
        "brownstown",
        "canton",
        "dearborn",
        "dearborn heights",
        "detroit",
        "ecorse",
        "flat rock",
        "garden city",
        "gibraltar",
        "grosse ile",
        "inkster",
        "lincoln park",
        "livonia",
        "melvindale",
        "new boston",
        "river rouge",
        "riverview",
        "rockwood",
        "romulus",
        "southgate",
        "taylor",
        "trenton",
        "wayne",
        "westland",
        "woodhaven",
        "wyandotte",
    }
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


def _slugify_locale(city: str, state: str | None) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (city or "").lower()).strip("-")
    if state:
        return f"{base}-{state.lower()}"
    return base


def _format_eta(mn: Any, mx: Any, pickup_eta: Any = None) -> str | None:
    mn_i = _parse_int(mn)
    mx_i = _parse_int(mx)
    if mn_i is not None and mx_i is not None and mx_i > 0:
        return f"{mn_i}-{mx_i} min"
    if isinstance(pickup_eta, str) and pickup_eta.strip():
        return pickup_eta.strip()
    return None


def _normalize_eatstreet_card(
    obj: dict[str, Any],
    *,
    locale_slug: str = "",
    locale_state: str | None = None,
    surface_label: str = "homepage",
) -> DiscoveredStore | None:
    if not isinstance(obj, dict):
        return None
    rid = obj.get("id")
    name = str(obj.get("name") or "").strip()
    if rid is None or not name:
        return None

    store_id = str(rid).strip()
    vanity = str(obj.get("vanityUrl") or "").strip()
    if vanity and locale_slug:
        v_clean = vanity if vanity.startswith("/") else f"/{vanity}"
        store_url = f"{EATSTREET_BASE}/{locale_slug}/restaurants{v_clean}"
    elif vanity:
        store_url = f"{EATSTREET_BASE}{vanity if vanity.startswith('/') else '/' + vanity}"
    else:
        store_url = None

    loc = obj.get("location") if isinstance(obj.get("location"), dict) else {}
    lat = _parse_float(loc.get("latitude"))
    lng = _parse_float(loc.get("longitude"))

    cuisines: list[str] = []
    seen_c: set[str] = set()
    for c in obj.get("cuisines") or []:
        cs = str(c or "").strip()
        if cs and cs.lower() not in seen_c:
            seen_c.add(cs.lower())
            cuisines.append(cs)

    oa = obj.get("orderingAvailability") if isinstance(obj.get("orderingAvailability"), dict) else {}
    filters = {str(f).upper() for f in (obj.get("filters") or [])}
    deliv_state = str(oa.get("delivery") or "").upper()
    take_state = str(oa.get("takeout") or "").upper()
    deliv_avail = ("OFFERS_DELIVERY" in filters) or (bool(deliv_state) and deliv_state != "UNAVAILABLE")
    pick_avail = ("OFFERS_PICKUP" in filters) or (bool(take_state) and take_state != "UNAVAILABLE")
    is_open_now = (
        "OPEN_NOW" in filters
        or deliv_state == "OPEN_NOW"
        or take_state == "OPEN_NOW"
    )
    if obj.get("isPaused") is True or obj.get("paused") is True:
        is_open_now = False

    fee_str = str(obj.get("deliveryFee") or "").strip() or None
    fee_amt = _parse_float(obj.get("baseDeliveryFee"))
    image_url = str(obj.get("highlightedImage") or obj.get("logo") or "").strip() or None

    ts = utc_now_iso()
    return DiscoveredStore(
        platform="eatstreet",
        store_id=store_id,
        name=name,
        store_url=store_url,
        state=locale_state,
        latitude=lat,
        longitude=lng,
        cuisines=cuisines,
        delivery_fee_str=fee_str,
        delivery_fee_amount=fee_amt,
        delivery_available=deliv_avail,
        pickup_available=pick_avail,
        is_currently_available=is_open_now,
        eta_str=_format_eta(obj.get("minDeliveryEta"), obj.get("maxDeliveryEta"), obj.get("pickupEta")),
        image_url=image_url,
        is_restaurant=True,
        classification_reason="eatstreet_restaurant_marketplace",
        is_retail_flag=False,
        business_vertical_id="RESTAURANT",
        primary_vertical_id="RESTAURANT",
        primary_vertical_ids=["RESTAURANT"],
        uri_prefix="restaurants",
        discovered_via=[surface_label],
        first_seen_at=ts,
        last_seen_at=ts,
        raw_extra={
            "locale_slug": locale_slug or None,
            "vanity_url": vanity or None,
            "franchise": obj.get("franchise"),
            "ordering_availability": oa or None,
            "pickup_min": _parse_float(obj.get("pickupMin")),
            "coupon_count": _parse_int(obj.get("couponCount")),
            "future_ordering": obj.get("futureOrdering"),
            "is_paused": obj.get("isPaused"),
        },
    )


def extract_eatstreet_cards(
    payload: Any,
    *,
    url: str = "",
    surface_label: str = "homepage",
) -> list[DiscoveredStore]:
    """Extract normalized stores from EatStreet `/api/v2/restaurant-cards/...` JSON."""
    if not isinstance(payload, dict):
        return []
    cards = payload.get("cards")
    if not isinstance(cards, list):
        return []

    locale_obj = payload.get("locale") if isinstance(payload.get("locale"), dict) else {}
    locale_slug = str(locale_obj.get("url") or "").strip()
    if not locale_slug and "/locales/" in url.lower():
        locale_slug = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    locale_state = str(locale_obj.get("state") or "").strip().upper() or None
    if not locale_state and locale_slug and "-" in locale_slug:
        tail = locale_slug.rsplit("-", 1)[-1]
        if len(tail) == 2 and tail.isalpha():
            locale_state = tail.upper()

    stores: list[DiscoveredStore] = []
    seen: set[str] = set()
    for raw in cards:
        rec = _normalize_eatstreet_card(
            raw,
            locale_slug=locale_slug,
            locale_state=locale_state,
            surface_label=surface_label,
        )
        if rec is None or rec.store_id in seen:
            continue
        seen.add(rec.store_id)
        stores.append(rec)
    return stores


class EatStreetBrowseAdapter(MarketplaceAdapter):
    """EatStreet (`eatstreet.com`) implementation of MarketplaceAdapter."""

    platform_name = "eatstreet"
    home_url = f"{EATSTREET_BASE}/"

    def __init__(self, *, include_takeout_mode: bool = True) -> None:
        self.include_takeout_mode = include_takeout_mode
        self._locale_slug: str = ""
        self._saw_cards_api: bool = False
        self._last_cards_count: int = 0

    def should_capture_response(self, url: str, resource_type: str, content_type: str) -> bool:
        low_url = url.lower()
        ct = (content_type or "").lower()
        return "eatstreet.com/api/v2/restaurant-cards/" in low_url and "json" in ct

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
        stores = extract_eatstreet_cards(parsed, url=url, surface_label=surface_label)
        self._saw_cards_api = True
        self._last_cards_count = len(stores)
        return stores

    def should_scroll_surface(self, target: SurfaceTarget) -> bool:
        # EatStreet returns all cards for the locale in a single `/api/v2/restaurant-cards/locales/<slug>` response.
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
            return PageInterruption(kind="rate_limited", detail="HTTP 429 on EatStreet", url=url, status_code=429)
        if any(
            m in low_title or m in low_body
            for m in ("just a moment", "attention required", "verify you are human", "access denied", "cloudflare")
        ) and "eatstreet" not in low_title:
            return PageInterruption(kind="challenge", detail=f"EatStreet challenge (title={title!r})", url=url, status_code=last_status)
        if last_status == 403:
            return PageInterruption(kind="blocked", detail="HTTP 403 on EatStreet", url=url, status_code=403)
        return None

    async def dismiss_known_blockers(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[str]:
        dismissed: list[str] = []
        # EatStreet renders a CIPA consent banner + `.cipa-overlay` blocking clicks until dismissed
        for label, sel in (
            ("cipa_banner", "cipa-banner button, .cipa-overlay"),
            ("cookie_accept", "button#onetrust-accept-btn-handler"),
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
        direct_slug = _slugify_locale(city_token, state_token)
        # If city is a Detroit-metro Downriver suburb, map directly to EatStreet's `detroit-mi` metro locale
        if state_token == "MI" and city_token.lower() in _METRO_DETROIT_CITIES:
            candidate_slugs = ["detroit-mi"]
        else:
            candidate_slugs = [direct_slug]
            if state_token == "MI" and "detroit-mi" not in candidate_slugs:
                candidate_slugs.append("detroit-mi")

        chosen_slug = candidate_slugs[0]
        for slug in candidate_slugs:
            self._saw_cards_api = False
            self._last_cards_count = 0
            target_url = f"{EATSTREET_BASE}/{slug}/restaurants"
            await page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
            await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
            for _ in range(20):
                await engine.drain_responses()
                if self._saw_cards_api:
                    break
                await asyncio.sleep(0.5)
            await engine.check_interruption(page)
            await self.dismiss_known_blockers(page, engine)
            chosen_slug = slug
            if self._last_cards_count > 0:
                break

        self._locale_slug = chosen_slug
        return {
            "address": address,
            "locale_slug": self._locale_slug,
            "url": page.url,
            "cards_count": self._last_cards_count,
        }

    async def discover_surfaces(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[SurfaceTarget]:
        base = f"{EATSTREET_BASE}/{self._locale_slug}/restaurants"
        surfaces = [
            SurfaceTarget(
                surface_id="homepage",
                kind="homepage",
                label=f"EatStreet Delivery: {self._locale_slug}",
                url=base,
            )
        ]
        if self.include_takeout_mode:
            surfaces.append(
                SurfaceTarget(
                    surface_id="mode:takeout",
                    kind="mode",
                    label=f"EatStreet Takeout: {self._locale_slug}",
                    url=f"{base}?espPageNumber=1&espOrderType=takeout",
                )
            )
        return surfaces

    async def open_surface(
        self, page: Any, target: SurfaceTarget, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        if target.surface_id == "homepage" and self._saw_cards_api:
            return True
        if target.url:
            self._saw_cards_api = False
            await page.goto(target.url, wait_until="domcontentloaded", timeout=45000)
            await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
            for _ in range(20):
                await engine.drain_responses()
                if self._saw_cards_api:
                    break
                await asyncio.sleep(0.5)
            return True
        return False

    async def return_home(self, page: Any, engine: "MarketplaceBrowseEngine") -> None:
        return None
