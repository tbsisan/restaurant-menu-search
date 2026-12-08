"""BeyondMenu (beyondmenu.com) browse-discovery adapter for MarketplaceBrowseEngine.

BeyondMenu renders its nearby restaurant search at `https://www.beyondmenu.com/address/search.aspx`
via ASP.NET WebForms + UpdatePanel pagination (20 restaurants per page, open + closed by default):
  - **Pickup mode (default):** returns ALL nearby restaurants (~25-30 mi radius, e.g. 135 around
    Southgate across 7 pages) AND embeds `cph_searchMapCtrl_MapAPI.LoadMap(lat, lng, [...])` in BOTH
    Page 1 (`GET /address/search.aspx`, HTML) and Pages 2..N (`POST /address/search.aspx`, ASP.NET
    UpdatePanel XHR). Every marker includes exact `position: { lat, lng }` plus base64-encoded
    `infoWindowData.contentBase64` HTML with canonical restaurant URL, name, rating, cuisines,
    and delivery/pickup pricing.
  - **Delivery mode (surface 2):** switches `#masterHeaderCtrl_searchCtrl_hlDeliveryLink` to capture
    restaurants delivering directly to the anchor (no map markers, HTML cards only) and merges
    `delivery_available=True` alongside the Pickup coordinates.
"""
from __future__ import annotations

import asyncio
import base64
import html as html_mod
import re
from typing import TYPE_CHECKING, Any

from .adapter import MarketplaceAdapter
from .models import DiscoveredStore, PageInterruption, SurfaceTarget, utc_now_iso

if TYPE_CHECKING:
    from .engine import MarketplaceBrowseEngine

BEYONDMENU_BASE = "https://www.beyondmenu.com"

_BM_URL_RE = re.compile(
    r"beyondmenu\.com/(\d+)/([^/]+)/([^/?#]+?)(?:-(\d{5}))?\.aspx",
    flags=re.I,
)
_LOADMAP_MARKER_RE = re.compile(
    r"position:\s*\{\s*lat:\s*([-+]?\d+(?:\.\d+)?)\s*,\s*lng:\s*([-+]?\d+(?:\.\d+)?)\s*\}"
    r".*?contentBase64:\s*'([A-Za-z0-9+/=]+)'",
    flags=re.S,
)
_PAGER_RANGE_RE = re.compile(
    r"\b(\d+)\s*-\s*(\d+)\s+of\s+(\d+)\s+restaurants?\s+near\s+([^<\n|]+)",
    flags=re.I,
)
_SINGLE_COUNT_RE = re.compile(
    r"\b(\d+)\s+restaurants?\s+near\s+([^<\n|]+)",
    flags=re.I,
)
_RATING_COUNT_RE = re.compile(r"\((\d[\d,]*)\s+rating", flags=re.I)
_FEE_RE = re.compile(r"Delivery\s+(Free|\$\d+(?:\.\d{2})?)", flags=re.I)
_DIST_RE = re.compile(r"(\d+(?:\.\d+)?)\s*mi\b", flags=re.I)


def _parse_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if num == num else None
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


def _parse_url_identity(href: str) -> tuple[str | None, str | None, str | None, str]:
    """Extract (store_id, city_from_slug, postal_code, canonical_url) from a BeyondMenu link."""
    clean = (href or "").strip()
    if clean.startswith("/"):
        clean = f"{BEYONDMENU_BASE}{clean}"
    m = _BM_URL_RE.search(clean)
    if not m:
        return None, None, None, clean
    store_id = m.group(1)
    city_slug = m.group(2).replace("-", " ").title()
    postal = m.group(4)
    return store_id, city_slug, postal, clean.split("?", 1)[0]


def parse_beyondmenu_pager(text: str) -> dict[str, Any]:
    """Parse BeyondMenu result range header like '1 - 20 of 135 restaurants near , Southgate, MI'."""
    m = _PAGER_RANGE_RE.search(text or "")
    if m:
        start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
        near = m.group(4).strip(" ,\r\n\t")
        state_m = re.search(r"\b([A-Z]{2})\b", near)
        return {
            "start": start,
            "end": end,
            "total": total,
            "near": near,
            "state": state_m.group(1) if state_m else None,
            "has_more": end < total,
        }
    m2 = _SINGLE_COUNT_RE.search(text or "")
    if m2:
        total = int(m2.group(1))
        near = m2.group(2).strip(" ,\r\n\t")
        state_m = re.search(r"\b([A-Z]{2})\b", near)
        return {
            "start": 1 if total > 0 else 0,
            "end": total,
            "total": total,
            "near": near,
            "state": state_m.group(1) if state_m else None,
            "has_more": False,
        }
    return {}


def _parse_fee_str(text: str) -> tuple[str | None, float | None]:
    m = _FEE_RE.search(text or "")
    if not m:
        return None, None
    tok = m.group(1).strip()
    if tok.lower() == "free":
        return "Free", 0.0
    amt = _parse_float(tok.lstrip("$"))
    return tok, amt


_TAG_RE = re.compile(r"<[^>]+>")


def _strip_tags(raw_html: str) -> str:
    return re.sub(r"\s+", " ", html_mod.unescape(_TAG_RE.sub(" ", raw_html or ""))).strip()


def _extract_class_text(fragment: str, cls_name: str) -> str:
    m = re.search(
        rf"<(?P<tag>div|span|a)\b[^>]*class=[\"'][^\"']*\b{re.escape(cls_name)}\b[^\"']*[\"'][^>]*>(?P<inner>.*?)</(?P=tag)>",
        fragment,
        flags=re.I | re.S,
    )
    return _strip_tags(m.group("inner")) if m else ""


def extract_beyondmenu_stores(
    body_text: str,
    *,
    surface_label: str = "homepage",
    default_state: str | None = None,
) -> tuple[list[DiscoveredStore], dict[str, Any]]:
    """Extract normalized stores + pager metadata from BeyondMenu HTML or UpdatePanel XHR text."""
    if not body_text or "beyondmenu.com/" not in body_text.lower():
        return [], parse_beyondmenu_pager(body_text)

    pager = parse_beyondmenu_pager(body_text)
    inferred_state = pager.get("state") or default_state
    is_delivery_surface = "delivery" in (surface_label or "").lower()
    ts = utc_now_iso()

    # 1. Extract map markers (exact lat/lng + base64 infoWindow HTML) from LoadMap(...)
    by_id: dict[str, DiscoveredStore] = {}
    for m in _LOADMAP_MARKER_RE.finditer(body_text):
        lat = _parse_float(m.group(1))
        lng = _parse_float(m.group(2))
        b64 = m.group(3)
        try:
            frag_html = base64.b64decode(b64).decode("utf-8", errors="replace")
        except Exception:
            continue
        href_m = re.search(r"href=[\"']([^\"']+beyondmenu\.com/[^\"']+)[\"']", frag_html, flags=re.I)
        if not href_m:
            continue
        store_id, city_slug, postal, canonical_url = _parse_url_identity(html_mod.unescape(href_m.group(1)))
        if not store_id:
            continue

        name = _extract_class_text(frag_html, "sm-infowindow-restaurantname") or _strip_tags(frag_html)
        if not name:
            continue

        rating = _parse_float(_extract_class_text(frag_html, "rating-value"))
        rcnt_txt = _extract_class_text(frag_html, "rating-count")
        rcount = None
        if rcnt_txt:
            rm = _RATING_COUNT_RE.search(rcnt_txt)
            if rm:
                rcount = int(rm.group(1).replace(",", ""))

        cuis_txt = _extract_class_text(frag_html, "sm-infowindow-cuisines")
        cuisines = [c.strip() for c in cuis_txt.split(",") if c.strip()] if cuis_txt else []

        otype_txt = _extract_class_text(frag_html, "sm-infowindow-ordertypedescription")
        fee_str, fee_amt = _parse_fee_str(otype_txt)
        offers_delivery = bool(fee_str or "delivery" in otype_txt.lower() or is_delivery_surface)
        offers_pickup = (not is_delivery_surface) or ("pickup" in otype_txt.lower() or "takeout" in otype_txt.lower())

        by_id[store_id] = DiscoveredStore(
            platform="beyondmenu",
            store_id=store_id,
            name=name,
            store_url=canonical_url,
            city=city_slug,
            state=inferred_state,
            postal_code=postal,
            latitude=lat,
            longitude=lng,
            cuisines=cuisines,
            rating=round(rating, 2) if rating is not None else None,
            rating_count=rcount,
            delivery_fee_str=fee_str,
            delivery_fee_amount=fee_amt,
            delivery_available=True if offers_delivery else None,
            pickup_available=True if offers_pickup else None,
            is_restaurant=True,
            classification_reason="beyondmenu_restaurant_marketplace",
            is_retail_flag=False,
            business_vertical_id="RESTAURANT",
            primary_vertical_id="RESTAURANT",
            primary_vertical_ids=["RESTAURANT"],
            uri_prefix="",
            discovered_via=[surface_label],
            first_seen_at=ts,
            last_seen_at=ts,
            raw_extra={
                "order_type_description": otype_txt or None,
                "has_coupons": "sm-infowindow-label-coupons" in frag_html,
            },
        )

    # 2. Parse HTML restaurant cards (.sr-restaurant-link-wrapper2) using pure stdlib splitting
    #    to enrich distance/coupons and cover Delivery mode (which renders cards without LoadMap).
    card_chunks = re.split(r"<div\b[^>]*class=[\"'][^\"']*\bsr-restaurant-link-wrapper2\b[^\"']*[\"'][^>]*>", body_text, flags=re.I)
    for chunk in card_chunks[1:]:
        # Bound chunk before footer/script blocks if it's the last card on the page
        end_cut = chunk.find("<div class=\"sr-pager")
        if end_cut != -1:
            chunk = chunk[:end_cut]
        script_cut = chunk.find("<script")
        if script_cut != -1:
            chunk = chunk[:script_cut]

        href_m = re.search(r"href=[\"']([^\"']*beyondmenu\.com/\d+/[^\"']+\.aspx[^\"']*)[\"']", chunk, flags=re.I)
        if not href_m:
            continue
        store_id, city_slug, postal, canonical_url = _parse_url_identity(html_mod.unescape(href_m.group(1)))
        if not store_id:
            continue

        card_txt = _strip_tags(chunk)
        dist_m = _DIST_RE.search(card_txt)
        dist_mi = _parse_float(dist_m.group(1)) if dist_m else None

        raw_name = _extract_class_text(chunk, "sr-restaurant-link-businessname")
        name = re.sub(r"^\d+\.\s*", "", raw_name).strip()

        rating = _parse_float(_extract_class_text(chunk, "rating-value"))
        rcnt_txt = _extract_class_text(chunk, "rating-count")
        rcount = None
        if rcnt_txt:
            rm = _RATING_COUNT_RE.search(rcnt_txt)
            if rm:
                rcount = int(rm.group(1).replace(",", ""))

        cuis_txt = _extract_class_text(chunk, "sr-restaurant-link-cuisines")
        cuisines = [c.strip() for c in cuis_txt.split(",") if c.strip()] if cuis_txt else []

        fee_txt = _extract_class_text(chunk, "sr-restaurant-link-deliveryfee-value")
        fee_str: str | None = None
        fee_amt: float | None = None
        if fee_txt:
            if fee_txt.lower() == "free":
                fee_str, fee_amt = "Free", 0.0
            elif fee_txt.startswith("$"):
                fee_str, fee_amt = fee_txt, _parse_float(fee_txt.lstrip("$"))
        if fee_str is None:
            fee_str, fee_amt = _parse_fee_str(card_txt)

        if store_id in by_id:
            existing = by_id[store_id]
            if dist_mi is not None and existing.distance_miles is None:
                existing.distance_miles = dist_mi
            if is_delivery_surface:
                existing.delivery_available = True
            if fee_str and not existing.delivery_fee_str:
                existing.delivery_fee_str = fee_str
                existing.delivery_fee_amount = fee_amt
            continue

        if not name:
            continue
        offers_delivery = bool(fee_str or "delivery" in card_txt.lower() or is_delivery_surface)
        by_id[store_id] = DiscoveredStore(
            platform="beyondmenu",
            store_id=store_id,
            name=name,
            store_url=canonical_url,
            city=city_slug,
            state=inferred_state,
            postal_code=postal,
            distance_miles=dist_mi,
            cuisines=cuisines,
            rating=round(rating, 2) if rating is not None else None,
            rating_count=rcount,
            delivery_fee_str=fee_str,
            delivery_fee_amount=fee_amt,
            delivery_available=True if offers_delivery else None,
            pickup_available=True if not is_delivery_surface else None,
            is_restaurant=True,
            classification_reason="beyondmenu_restaurant_marketplace",
            is_retail_flag=False,
            business_vertical_id="RESTAURANT",
            primary_vertical_id="RESTAURANT",
            primary_vertical_ids=["RESTAURANT"],
            uri_prefix="",
            discovered_via=[surface_label],
            first_seen_at=ts,
            last_seen_at=ts,
            raw_extra={},
        )

    return list(by_id.values()), pager


class BeyondMenuBrowseAdapter(MarketplaceAdapter):
    """BeyondMenu (beyondmenu.com) implementation of MarketplaceAdapter."""

    platform_name = "beyondmenu"
    home_url = f"{BEYONDMENU_BASE}/"

    def __init__(self, *, include_delivery_mode: bool = True) -> None:
        self.include_delivery_mode = include_delivery_mode
        self._target_state: str | None = None
        self._last_pager: dict[str, Any] = {}
        self._saw_search_results: bool = False

    def should_capture_response(self, url: str, resource_type: str, content_type: str) -> bool:
        low_url = url.lower()
        if "beyondmenu.com/address/search.aspx" not in low_url:
            return False
        if resource_type in ("document", "xhr", "fetch"):
            return True
        ct = (content_type or "").lower()
        return "html" in ct or "text/plain" in ct

    def parse_response(
        self,
        url: str,
        content_type: str,
        body_bytes: bytes,
        *,
        surface_label: str,
    ) -> list[DiscoveredStore]:
        if "beyondmenu.com/address/search.aspx" not in url.lower():
            return []
        text = body_bytes.decode("utf-8", errors="replace")
        # Skip tiny 81-byte ASP.NET redirect packets before the real search HTML loads
        if len(text) < 500:
            return []
        stores, pager = extract_beyondmenu_stores(
            text,
            surface_label=surface_label,
            default_state=self._target_state,
        )
        if pager:
            self._last_pager = pager
        if stores:
            self._saw_search_results = True
        return stores

    def should_scroll_surface(self, target: SurfaceTarget) -> bool:
        if not self._last_pager:
            return True
        return bool(self._last_pager.get("has_more", False))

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
                detail="HTTP 429 rate limited on BeyondMenu",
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
                "enable javascript and cookies to continue",
                "cloudflare",
            )
        ) and "beyond menu" not in low_title:
            return PageInterruption(
                kind="challenge",
                detail=f"BeyondMenu anti-bot challenge (title={title!r})",
                url=url,
                status_code=last_status,
            )
        if last_status == 403:
            return PageInterruption(
                kind="blocked",
                detail="HTTP 403 blocked on BeyondMenu",
                url=url,
                status_code=403,
            )
        if "/login" in low_url or "signin.aspx" in low_url:
            return PageInterruption(
                kind="login_required",
                detail=f"Redirected to BeyondMenu login: {url}",
                url=url,
                status_code=last_status,
            )
        return None

    async def dismiss_known_blockers(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[str]:
        dismissed: list[str] = []
        for label, sel in (
            ("app_banner_close", ".app-banner-close, #masterHeaderCtrl_getAppPopupCtrl_btnCancel"),
            ("cookie_accept", "button#onetrust-accept-btn-handler"),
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
        self._target_state = state_token
        self._last_pager = {}
        self._saw_search_results = False

        await page.goto(self.home_url, wait_until="domcontentloaded", timeout=45000)
        await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
        await engine.check_interruption(page)
        await self.dismiss_known_blockers(page, engine)

        inp = page.locator("#cph_searchCtrl_tbAddress, input[placeholder*='Enter Address']").first
        await inp.wait_for(state="visible", timeout=20000)
        await engine.human_type_locator(page, inp, address)
        await asyncio.sleep(2.2)

        # Pick the autocomplete suggestion matching target city + state (avoiding e.g. Ontario matches)
        clicked_label: str | None = None
        pattern = re.compile(
            rf"{re.escape(city_token)}.*\b{re.escape(state_token)}\b" if state_token else re.escape(city_token),
            flags=re.I,
        )
        # BeyondMenu renders suggestions as clickable rows containing "search<City>, <State>, USA"
        candidates = page.locator(
            "#cph_searchCtrl_divSuggest a, #cph_searchCtrl_divSuggest li, "
            "#cph_searchCtrl_divSuggest div, .pac-item, [class*='suggest'] *"
        )
        cnt = await candidates.count()
        for idx in range(min(cnt, 25)):
            el = candidates.nth(idx)
            try:
                if not await el.is_visible():
                    continue
                txt = re.sub(r"\s+", " ", (await el.inner_text() or "").strip())
                if not txt or len(txt) > 100 or not pattern.search(txt):
                    continue
                # Skip Canadian matches if searching a US state
                if state_token and "canada" in txt.lower():
                    continue
                await engine.human_click_locator(page, el)
                clicked_label = txt
                break
            except Exception:
                continue

        if clicked_label is None:
            # Exact text match fallback (worked reliably in live probe: "Southgate, MI, USA")
            exact_query = f"{city_token}, {state_token}" if state_token else city_token
            exact_loc = page.locator(f"text={exact_query}").first
            if await exact_loc.count() > 0 and await exact_loc.is_visible():
                clicked_label = re.sub(r"\s+", " ", (await exact_loc.inner_text() or "").strip())
                await engine.human_click_locator(page, exact_loc)
            else:
                btn = page.locator("#cph_searchCtrl_btnSearch, button:has-text('Search')").first
                await engine.human_click_locator(page, btn)
                clicked_label = f"search_button:{address}"

        # Wait up to 15s for /address/search.aspx to load
        for _ in range(30):
            await engine.drain_responses()
            if "/address/search.aspx" in (page.url or "").lower() and self._saw_search_results:
                break
            await asyncio.sleep(0.5)

        await engine.check_interruption(page)
        if not self._saw_search_results:
            raise RuntimeError(
                f"BeyondMenu search results did not load for {address!r} (url={page.url!r})"
            )

        got_state = str(self._last_pager.get("state") or "").upper()
        if state_token and got_state and got_state != state_token:
            raise RuntimeError(
                f"BeyondMenu state mismatch: requested {state_token!r} for {address!r}, got {self._last_pager!r}"
            )

        return {
            "address": address,
            "picked_suggestion": clicked_label,
            "url": page.url,
            "pager": dict(self._last_pager),
        }

    async def discover_surfaces(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[SurfaceTarget]:
        near = self._last_pager.get("near") or "Nearby"
        surfaces = [
            SurfaceTarget(
                surface_id="homepage",
                kind="homepage",
                label=f"BeyondMenu Pickup: {near}",
                url=page.url,
            )
        ]
        if self.include_delivery_mode:
            surfaces.append(
                SurfaceTarget(
                    surface_id="mode:delivery",
                    kind="mode",
                    label=f"BeyondMenu Delivery: {near}",
                    url=page.url,
                )
            )
        return surfaces

    async def open_surface(
        self, page: Any, target: SurfaceTarget, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        if target.surface_id == "homepage":
            return True
        if target.surface_id == "mode:delivery":
            # Scroll to top so header Pickup/Delivery toggle is inside the viewport
            await page.evaluate("() => window.scrollTo(0, 0)")
            await asyncio.sleep(0.5)
            self._last_pager = {}
            self._saw_search_results = False
            loc = page.locator("#masterHeaderCtrl_searchCtrl_hlDeliveryLink").first
            await loc.wait_for(state="visible", timeout=15000)
            await engine.human_click_locator(page, loc)
            for _ in range(20):
                await engine.drain_responses()
                if self._saw_search_results or self._last_pager:
                    break
                await asyncio.sleep(0.5)
            return True
        return False

    async def advance_pagination(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        if self._last_pager and not self._last_pager.get("has_more", False):
            return False

        btn = page.locator("a.sr-pager-button-next[href]").first
        try:
            if await btn.count() == 0:
                return False
            # Ensure Next button is scrolled cleanly into the viewport before humanized click
            await btn.scroll_into_view_if_needed(timeout=5000)
            await asyncio.sleep(0.35)
            if not await btn.is_visible():
                return False
            prev_end = self._last_pager.get("end")
            prev_hits = engine._surface_api_hits
            await engine.human_click_locator(page, btn)
            # Wait up to 10s for ASP.NET UpdatePanel POST /address/search.aspx response
            for _ in range(20):
                await engine.drain_responses()
                if engine._surface_api_hits > prev_hits or self._last_pager.get("end") != prev_end:
                    break
                await asyncio.sleep(0.5)
            await engine.pacer.sleep_seconds(2.0, context="bm_page_settle")
            return engine._surface_api_hits > prev_hits or self._last_pager.get("end") != prev_end
        except Exception:
            return False

    async def return_home(self, page: Any, engine: "MarketplaceBrowseEngine") -> None:
        return None
