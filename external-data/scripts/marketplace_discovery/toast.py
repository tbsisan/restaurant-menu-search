"""Toast Local (toast.app) browse-discovery adapter for MarketplaceBrowseEngine.

Extracts structured restaurant records directly from Toast Local's Next.js App
Router RSC Flight responses (`text/html` and `text/x-component`) without DOM
card scraping or scrolling.

Key Toast Local characteristics verified via browser capture:
- Every restaurant on toast.app is a Toast POS restaurant (100% restaurants,
  zero retail/grocery/convenience noise).
- `/pickup/search`, `/delivery/search`, and `/reserve/search` each embed all
  ~80-122 map-area restaurants (including closed restaurants, exact lat/lon,
  canonical Toast `guid`, `managementSetGuid`, `shortUrl`, ratings, pricing,
  and reservation hours) directly in the initial response. Clicking "Next"
  pages client-side with zero additional network requests, so
  `should_scroll_surface()` returns False.
- Because `/pickup/search` and `/delivery/search` cap around 100-122 results
  per query, sweeping Toast's 23 `&cuisine=<slug>` server-side filters breaks
  past the cap cleanly.
- `shortUrl` maps directly to both `https://toast.app/r/<shortUrl>` and
  `https://order.toasttab.com/online/<shortUrl>` (stored in
  `raw_extra["toast_order_url"]` for direct menu harvesting).
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlencode, urlparse

from .adapter import MarketplaceAdapter
from .doordash import parse_flight_rows, parse_flight_stream
from .models import DiscoveredStore, PageInterruption, SurfaceTarget, utc_now_iso

if TYPE_CHECKING:
    from .engine import MarketplaceBrowseEngine

TOAST_BASE = "https://toast.app"

# All 23 cuisine slugs exposed in Toast Local's Cuisine filter menu.
TOAST_CUISINES: tuple[tuple[str, str], ...] = (
    ("american", "American"),
    ("mexican", "Mexican"),
    ("italian", "Italian"),
    ("chinese", "Chinese"),
    ("japanese", "Japanese"),
    ("pizza", "Pizza"),
    ("burgers", "Burgers"),
    ("sushi", "Sushi"),
    ("seafood", "Seafood"),
    ("thai", "Thai"),
    ("bars-and-lounges", "Bars & Lounges"),
    ("bbq", "BBQ"),
    ("breakfast-and-brunch", "Breakfast & Brunch"),
    ("cafe", "Cafe"),
    ("desserts", "Desserts"),
    ("greek", "Greek"),
    ("indian", "Indian"),
    ("korean", "Korean"),
    ("mediterranean", "Mediterranean"),
    ("middle-eastern", "Middle Eastern"),
    ("salad", "Salad"),
    ("sandwiches", "Sandwiches"),
    ("southern", "Southern"),
)

# Broader cuisines also checked on /reserve/search in case a dense metro exceeds 100 reserve listings.
TOAST_RESERVE_CUISINES: tuple[tuple[str, str], ...] = (
    ("american", "American"),
    ("bars-and-lounges", "Bars & Lounges"),
    ("italian", "Italian"),
    ("mexican", "Mexican"),
    ("seafood", "Seafood"),
    ("pizza", "Pizza"),
    ("breakfast-and-brunch", "Breakfast & Brunch"),
    ("japanese", "Japanese"),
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


def _extract_address_tokens(address: str) -> tuple[str, str | None]:
    parts = [p.strip() for p in address.split(",") if p.strip()]
    city = parts[0] if parts else address.strip()
    state = None
    if len(parts) >= 2:
        m = re.match(r"^([A-Za-z]{2,})\b", parts[1])
        if m and m.group(1).upper() not in ("USA", "US", "UNITED"):
            state = m.group(1)
    return city, state


def _parse_price_range(price_tier: Any) -> int | None:
    if isinstance(price_tier, dict):
        lbl = str(price_tier.get("label") or "").strip()
        if lbl and set(lbl) <= {"$"}:
            return len(lbl)
    return None


def _extract_short_url(obj: dict[str, Any]) -> str | None:
    short = str(obj.get("shortUrl") or "").strip().strip("/")
    if short:
        return short
    href = str(obj.get("href") or "").strip()
    if href.startswith("/r/"):
        slug = href[3:].split("/", 1)[0].split("?", 1)[0].strip()
        if slug:
            return slug
    return None


def _pick_image_url(obj: dict[str, Any]) -> str | None:
    gfi = obj.get("guestFacingInfo") if isinstance(obj.get("guestFacingInfo"), dict) else {}
    for key in ("bannerImage", "backgroundImage"):
        img = gfi.get(key)
        if isinstance(img, dict):
            for sz in ("medium", "large", "small", "url"):
                if isinstance(img.get(sz), str) and img[sz].strip():
                    return img[sz].strip()
        elif isinstance(img, str) and img.strip():
            return img.strip()
    bc = obj.get("bookingConfig") if isinstance(obj.get("bookingConfig"), dict) else {}
    if isinstance(bc.get("bookingProfilePicUrl"), str) and bc["bookingProfilePicUrl"].strip():
        return bc["bookingProfilePicUrl"].strip()
    if isinstance(obj.get("imageUrl"), str) and obj["imageUrl"].strip():
        return obj["imageUrl"].strip()
    return None


def _normalize_toast_restaurant(obj: dict[str, Any], *, surface_label: str) -> DiscoveredStore | None:
    if not isinstance(obj, dict):
        return None
    guid = str(obj.get("guid") or obj.get("restaurantGuid") or "").strip()
    if not guid or len(guid) < 16:
        return None

    gfi = obj.get("guestFacingInfo") if isinstance(obj.get("guestFacingInfo"), dict) else {}
    bc = obj.get("bookingConfig") if isinstance(obj.get("bookingConfig"), dict) else {}
    short_url = _extract_short_url(obj)

    name = str(
        gfi.get("restaurantDisplayName")
        or obj.get("restaurantName")
        or bc.get("name")
        or ""
    ).strip()
    if not name:
        return None

    loc = obj.get("location") if isinstance(obj.get("location"), dict) else {}
    lat = _parse_float(loc.get("latitude"))
    lng = _parse_float(loc.get("longitude"))
    city = str(loc.get("city") or obj.get("locationName") or "").strip() or None
    state = str(loc.get("state") or "").strip() or None
    street = str(loc.get("address1") or loc.get("street") or "").strip() or None
    postal = str(loc.get("zipCode") or loc.get("postalCode") or "").strip() or None

    cat = str(gfi.get("categoryType") or obj.get("category") or "").strip()
    cuisines = [cat] if cat else []

    # Ratings
    rating = None
    rating_count = None
    agg = obj.get("aggregatedExperienceRatingForDisplay")
    if isinstance(agg, dict) and isinstance(agg.get("average"), dict):
        avg = _parse_float(agg["average"].get("average"))
        if avg is not None:
            rating = round(avg, 2)
        rating_count = _parse_int(agg["average"].get("count"))
    elif isinstance(obj.get("rating"), dict):
        avg = _parse_float(obj["rating"].get("average") or obj["rating"].get("value"))
        if avg is not None:
            rating = round(avg, 2)
        rating_count = _parse_int(obj["rating"].get("count"))

    # Fulfillment & availability
    sched = obj.get("schedule") if isinstance(obj.get("schedule"), dict) else {}
    asap_del = sched.get("asapAvailableForDelivery") if isinstance(sched.get("asapAvailableForDelivery"), bool) else None
    asap_take = sched.get("asapAvailableForTakeout") if isinstance(sched.get("asapAvailableForTakeout"), bool) else None

    min_del = _parse_int(obj.get("minimumDeliveryTime"))
    min_take = _parse_int(obj.get("minimumTakeoutTime"))
    del_providers = obj.get("deliveryProviders") if isinstance(obj.get("deliveryProviders"), list) else []
    has_enabled_del_provider = any(isinstance(p, dict) and p.get("enabled") is True for p in del_providers)

    delivery_avail: bool | None = None
    if surface_label.startswith("search:delivery") or surface_label.startswith("cuisine:delivery:"):
        delivery_avail = True
    elif has_enabled_del_provider or asap_del is True:
        delivery_avail = True

    pickup_avail: bool | None = None
    if surface_label.startswith("search:pickup") or surface_label.startswith("cuisine:pickup:"):
        pickup_avail = True
    elif asap_take is True or obj.get("onlineOrderingEnabled") is True:
        pickup_avail = True

    is_avail: bool | None = None
    if asap_del is True or asap_take is True:
        is_avail = True
    elif asap_del is False and asap_take is False:
        is_avail = False

    eta_str = None
    if min_del is not None and min_del > 0:
        eta_str = f"{min_del} min"
    elif min_take is not None and min_take > 0:
        eta_str = f"{min_take} min pickup"

    store_url = f"{TOAST_BASE}/r/{short_url}" if short_url else None
    toast_order_url = f"https://order.toasttab.com/online/{short_url}" if short_url else None

    promos: list[str] = []
    pb = obj.get("promoBanners")
    if isinstance(pb, dict):
        for entry in pb.get("promoCodeBanners") or []:
            if isinstance(entry, dict) and entry.get("bannerText"):
                promos.append(str(entry["bannerText"]).strip())

    mgmt_guid = str(obj.get("managementSetGuid") or "").strip() or None
    price_tier = obj.get("priceTier") if isinstance(obj.get("priceTier"), dict) else {}
    ts = utc_now_iso()

    return DiscoveredStore(
        platform="toast",
        store_id=guid,
        name=name,
        store_url=store_url,
        business_id=mgmt_guid,
        chain_id=mgmt_guid,
        street_address=street,
        city=city,
        state=state,
        postal_code=postal,
        latitude=lat,
        longitude=lng,
        distance_miles=_parse_float(obj.get("distanceMiles")),
        description=cat or None,
        cuisines=cuisines,
        price_range=_parse_price_range(price_tier),
        rating=rating,
        rating_count=rating_count,
        delivery_available=delivery_avail,
        pickup_available=pickup_avail,
        is_currently_available=is_avail,
        eta_str=eta_str,
        image_url=_pick_image_url(obj),
        is_restaurant=True,
        classification_reason="toast_restaurant_pos",
        is_retail_flag=False,
        business_vertical_id="RESTAURANT",
        primary_vertical_id="RESTAURANT",
        primary_vertical_ids=["RESTAURANT"],
        uri_prefix="r",
        discovered_via=[surface_label],
        first_seen_at=ts,
        last_seen_at=ts,
        raw_extra={
            "short_url": short_url,
            "toast_order_url": toast_order_url,
            "rating_observed_at": ts if "aggregatedExperienceRatingForDisplay" in obj or "rating" in obj else None,
            "online_ordering_enabled": obj.get("onlineOrderingEnabled"),
            "minimum_delivery_time": min_del,
            "minimum_takeout_time": min_take,
            "time_zone_id": obj.get("timeZoneId"),
            "asap_delivery": asap_del,
            "asap_takeout": asap_take,
            "reservations_listed": bool(bc) or surface_label.startswith("search:reserve") or surface_label.startswith("cuisine:reserve:"),
            "online_reservations_enabled": bc.get("onlineReservationsEnabled") if bc else None,
            "booking_hours": bc.get("bookingHours") if bc else None,
            "price_tier_range": price_tier.get("range"),
            "promo_banners": promos,
        },
    )


def extract_toast_restaurants(rows: Any, *, surface_label: str) -> list[DiscoveredStore]:
    """Walk parsed Next.js Flight rows and extract deduplicated Toast restaurant records."""
    by_guid: dict[str, dict[str, Any]] = {}

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            g = obj.get("guid") or obj.get("restaurantGuid")
            if (
                isinstance(g, str)
                and len(g) >= 16
                and any(k in obj for k in ("guestFacingInfo", "restaurantName", "shortUrl", "location"))
            ):
                # Prefer the richer object if the same restaurant appears twice in a payload
                if g not in by_guid or len(obj) > len(by_guid[g]):
                    by_guid[g] = obj
            for val in obj.values():
                _walk(val)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    _walk(rows)

    stores: list[DiscoveredStore] = []
    for raw in by_guid.values():
        rec = _normalize_toast_restaurant(raw, surface_label=surface_label)
        if rec is not None:
            stores.append(rec)
    return stores


def parse_place_details(payload: Any) -> dict[str, Any]:
    """Parse Toast's `/api/place-details` response into lat/lng/place/city_slug."""
    if not isinstance(payload, dict):
        return {}
    geom = payload.get("geometry") if isinstance(payload.get("geometry"), dict) else {}
    loc = geom.get("location") if isinstance(geom.get("location"), dict) else {}
    lat = _parse_float(loc.get("lat"))
    lng = _parse_float(loc.get("lng"))
    if lat is None or lng is None:
        return {}

    city = None
    state = None
    for comp in payload.get("address_components") or []:
        if not isinstance(comp, dict):
            continue
        types = comp.get("types") or []
        if "locality" in types and not city:
            city = str(comp.get("long_name") or comp.get("short_name") or "").strip()
        elif "administrative_area_level_1" in types and not state:
            state = str(comp.get("short_name") or comp.get("long_name") or "").strip()

    formatted = str(payload.get("formatted_address") or "").strip()
    if city and state:
        place = f"{city}, {state}"
    elif formatted:
        place = re.sub(r",\s*USA\s*$", "", formatted, flags=re.I).strip()
    else:
        place = str(payload.get("name") or "").strip()

    city_slug = None
    if city and state:
        city_slug = re.sub(r"[^a-z0-9]+", "-", f"{city}-{state}".lower()).strip("-")

    return {
        "latitude": lat,
        "longitude": lng,
        "place": place,
        "city": city,
        "state": state,
        "city_slug": city_slug,
        "formatted_address": formatted,
        "place_id": payload.get("place_id"),
    }


class ToastBrowseAdapter(MarketplaceAdapter):
    """Toast Local (toast.app) implementation of MarketplaceAdapter."""

    platform_name = "toast"
    home_url = "https://toast.app/"

    def __init__(self, *, include_reserve_cuisines: bool = True) -> None:
        self.include_reserve_cuisines = include_reserve_cuisines
        self._place_info: dict[str, Any] = {}

    def should_capture_response(self, url: str, resource_type: str, content_type: str) -> bool:
        low_url = url.lower()
        if "toast.app" not in low_url:
            return False
        if any(skip in low_url for skip in ("cdn-cgi/", "/_next/static/", "favicon")):
            return False
        ct = (content_type or "").lower()
        if "/api/place-details" in low_url and "json" in ct:
            return True
        if resource_type == "document" and "html" in ct:
            return True
        if resource_type in ("fetch", "xhr") and ("text/x-component" in ct or "_rsc=" in low_url):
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
        if "/api/place-details" in low_url:
            try:
                parsed = json.loads(body_bytes.decode("utf-8", errors="replace"))
            except Exception:
                return []
            info = parse_place_details(parsed)
            if info:
                self._place_info = info
            return []

        # Ignore GeoIP-based landing restaurants on https://toast.app/ before
        # set_location() resolves /api/place-details for the target address.
        if not self._place_info:
            return []

        text = body_bytes.decode("utf-8", errors="replace")
        ct = (content_type or "").lower()
        if "html" in ct:
            rows = parse_flight_stream(text)
        else:
            rows = parse_flight_rows(text)
        if not rows:
            return []
        return extract_toast_restaurants(rows, surface_label=surface_label)

    def should_scroll_surface(self, target: SurfaceTarget) -> bool:
        # Toast embeds all ~80-122 map-area results in the initial SSR/RSC response;
        # Next button only pages client-side with zero extra network calls.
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
                detail="Received HTTP 429 from Toast Local",
                url=url,
                status_code=429,
            )

        challenge_markers = (
            "just a moment",
            "checking your browser",
            "verify you are human",
            "attention required",
            "cf-turnstile",
            "cloudflare ray id",
            "access denied",
            "unusual activity",
            "press & hold",
            "press and hold",
        )
        if any(m in low_title or m in low_body for m in challenge_markers):
            return PageInterruption(
                kind="challenge",
                detail=f"Anti-bot/Cloudflare challenge detected on Toast Local (title={title!r})",
                url=url,
                status_code=last_status,
            )

        if last_status == 403 and "toast.app" in low_url:
            return PageInterruption(
                kind="blocked",
                detail=f"HTTP 403 block on {url}",
                url=url,
                status_code=403,
            )

        if "auth.toasttab.com" in low_url or "/login" in urlparse(low_url).path:
            return PageInterruption(
                kind="login_required",
                detail="Redirected to Toast sign-in page",
                url=url,
                status_code=last_status,
            )

        return None

    async def dismiss_known_blockers(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[str]:
        dismissed: list[str] = []
        for sel in (
            '#onetrust-accept-btn-handler',
            'button:has-text("Accept All")',
            'div[role="dialog"] button[aria-label="Close"]',
            'div[role="dialog"] button:has-text("Not now")',
        ):
            btn = page.locator(sel).first
            try:
                if await btn.is_visible():
                    dialog = page.locator('div[role="dialog"]').first
                    dtxt = (await dialog.inner_text()) if await dialog.is_visible() else ""
                    if any(w in dtxt.lower() for w in ("human", "captcha", "verify", "cloudflare", "puzzle", "hold")):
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
        """Resolve target address via Toast's Location box + `/api/place-details`."""
        # If resuming a run that already resolved exact coordinates for this address, reuse them cleanly.
        prev_loc = (engine.storage.state.get("location_result") or {}) if hasattr(engine, "storage") else {}
        if (
            prev_loc
            and prev_loc.get("address") == address
            and isinstance(prev_loc.get("place_info"), dict)
            and prev_loc["place_info"].get("latitude") is not None
            and prev_loc["place_info"].get("longitude") is not None
        ):
            self._place_info = dict(prev_loc["place_info"])
            await page.goto(self.home_url, wait_until="domcontentloaded", timeout=60000)
            await engine.pacer.sleep_seconds(max(2.5, engine.pacer.sample_nav_settle()), context="nav_settle")
            await engine.check_interruption(page)
            await self.dismiss_known_blockers(page, engine)
            await engine.drain_responses()
            return {
                "address": address,
                "reused_checkpoint_location": True,
                "place_info": dict(self._place_info),
                "url": page.url,
            }

        await page.goto(self.home_url, wait_until="domcontentloaded", timeout=60000)
        await engine.pacer.sleep_seconds(max(3.5, engine.pacer.sample_nav_settle()), context="nav_settle")
        await engine.check_interruption(page)
        await self.dismiss_known_blockers(page, engine)

        first_token, state_token = _extract_address_tokens(address)

        # If Location input is hidden inside a collapsed search button, click it open first
        loc_input = page.locator('input[placeholder="Location"]').first
        try:
            if not await loc_input.is_visible():
                expand_btn = page.locator('button:has-text("Start search")').first
                if await expand_btn.is_visible():
                    await engine.human_click_locator(page, expand_btn)
                    await engine.pacer.sleep_seconds(0.8, context="expand_search")
        except Exception:
            pass

        # Locate the Location input
        found_input = None
        for sel in (
            'input[placeholder="Location"]',
            'input[placeholder*="Location" i]',
            'input[aria-label*="Location" i]',
        ):
            cand = page.locator(sel).first
            try:
                await cand.wait_for(state="visible", timeout=5000)
                found_input = cand
                break
            except Exception:
                continue
        if found_input is None:
            raise RuntimeError(f"Could not find Toast Location input on {page.url}")

        # Clear any GeoIP prefill via Clear button if visible, then type full address
        try:
            clear_btn = page.locator('button[aria-label="Clear text"]').first
            if await clear_btn.is_visible():
                await engine.human_click_locator(page, clear_btn)
                await engine.pacer.sleep_seconds(0.3, context="clear_location")
        except Exception:
            pass

        self._place_info = {}
        await engine.human_type_locator(page, found_input, address.strip())
        await engine.pacer.sleep_seconds(2.2, context="autocomplete_wait")

        # Select autocomplete option matching city + state
        option_selectors: list[str] = []
        if state_token:
            option_selectors.extend(
                [
                    f'[role="option"]:has-text("{first_token}"):has-text("{state_token}")',
                    f'li:has-text("{first_token}"):has-text("{state_token}")',
                    f'button:has-text("{first_token}"):has-text("{state_token}")',
                ]
            )
        option_selectors.extend(
            [
                f'[role="option"]:has-text("{first_token}")',
                f'li:has-text("{first_token}")',
                f'button:has-text("{first_token}")',
                '[role="option"]',
            ]
        )

        clicked_option = None
        for sel in option_selectors:
            opt = page.locator(sel).first
            try:
                await opt.wait_for(state="visible", timeout=2500)
                txt = (await opt.inner_text()).strip().replace("\n", ", ")
                if "start search" in txt.lower():
                    continue
                clicked_option = txt
                await engine.human_click_locator(page, opt)
                break
            except Exception:
                continue

        if clicked_option is None:
            await page.keyboard.press("ArrowDown")
            await engine.pacer.sleep_seconds(0.35, context="address_key")
            await page.keyboard.press("Enter")
            clicked_option = "(keyboard_enter)"

        # Wait for `/api/place-details` response to arrive and populate self._place_info
        for _ in range(15):
            await engine.drain_responses()
            if self._place_info.get("latitude") is not None:
                break
            await asyncio.sleep(0.5)

        await engine.pacer.sleep_seconds(max(2.5, engine.pacer.sample_nav_settle()), context="home_hydrate")
        await engine.check_interruption(page)
        await engine.drain_responses()

        if self._place_info.get("latitude") is None or self._place_info.get("longitude") is None:
            raise RuntimeError(
                f"Toast did not return /api/place-details coordinates for {address!r} "
                f"(suggestion={clicked_option!r}, url={page.url})"
            )

        resolved_text = f"{clicked_option} {self._place_info.get('formatted_address') or ''} {self._place_info.get('place') or ''}"
        if state_token and not re.search(rf"\b{re.escape(state_token)}\b", resolved_text, flags=re.I):
            raise RuntimeError(
                f"Toast resolved to wrong region for {address!r}: suggestion={clicked_option!r}, "
                f"place_info={self._place_info!r}"
            )

        return {
            "address": address,
            "selected_suggestion": clicked_option,
            "place_info": dict(self._place_info),
            "url": page.url,
        }

    def _build_search_url(self, *, mode: str, cuisine_slug: str | None = None) -> str:
        params: list[tuple[str, str]] = [
            ("lat", str(self._place_info["latitude"])),
            ("long", str(self._place_info["longitude"])),
            ("placeType", "region"),
            ("place", str(self._place_info.get("place") or "")),
        ]
        if cuisine_slug:
            params.append(("cuisine", cuisine_slug))
        return f"{TOAST_BASE}/{mode}/search?{urlencode(params)}"

    async def discover_surfaces(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[SurfaceTarget]:
        """Build Toast search surfaces across pickup, delivery, reserve, and all 23 cuisines."""
        if self._place_info.get("latitude") is None or self._place_info.get("longitude") is None:
            raise RuntimeError("Cannot build Toast search surfaces without resolved place coordinates.")

        targets: list[SurfaceTarget] = [
            SurfaceTarget(
                surface_id="search:pickup",
                kind="search_all",
                label="Toast Pickup: All nearby",
                url=self._build_search_url(mode="pickup"),
            ),
            SurfaceTarget(
                surface_id="search:delivery",
                kind="search_all",
                label="Toast Delivery: All nearby",
                url=self._build_search_url(mode="delivery"),
            ),
            SurfaceTarget(
                surface_id="search:reserve",
                kind="search_all",
                label="Toast Reserve: All nearby",
                url=self._build_search_url(mode="reserve"),
            ),
        ]

        # Sweep all 23 cuisine filters on pickup & delivery (where unfiltered queries cap around 100-122)
        for slug, label in TOAST_CUISINES:
            targets.append(
                SurfaceTarget(
                    surface_id=f"cuisine:pickup:{slug}",
                    kind="top_bar",
                    label=f"Pickup Cuisine: {label}",
                    url=self._build_search_url(mode="pickup", cuisine_slug=slug),
                    aria_label=label,
                )
            )
        for slug, label in TOAST_CUISINES:
            targets.append(
                SurfaceTarget(
                    surface_id=f"cuisine:delivery:{slug}",
                    kind="top_bar",
                    label=f"Delivery Cuisine: {label}",
                    url=self._build_search_url(mode="delivery", cuisine_slug=slug),
                    aria_label=label,
                )
            )
        if self.include_reserve_cuisines:
            for slug, label in TOAST_RESERVE_CUISINES:
                targets.append(
                    SurfaceTarget(
                        surface_id=f"cuisine:reserve:{slug}",
                        kind="top_bar",
                        label=f"Reserve Cuisine: {label}",
                        url=self._build_search_url(mode="reserve", cuisine_slug=slug),
                        aria_label=label,
                    )
                )

        return targets

    async def open_surface(
        self, page: Any, target: SurfaceTarget, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        await page.goto(target.url, wait_until="domcontentloaded", timeout=60000)
        await engine.pacer.sleep_seconds(max(2.8, engine.pacer.sample_nav_settle()), context="nav_settle")
        await engine.drain_responses()
        return True

    async def return_home(self, page: Any, engine: "MarketplaceBrowseEngine") -> None:
        engine._current_surface_label = "homepage"
        await page.goto(self.home_url, wait_until="domcontentloaded", timeout=60000)
        await engine.pacer.sleep_seconds(max(2.5, engine.pacer.sample_nav_settle()), context="return_home")
        await engine.drain_responses()
