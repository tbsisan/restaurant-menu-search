"""ActiveMenus / DeliverLogic (FiveStar Express & TakeoutStar) browse-discovery adapter.

Both `https://www.fivestar.express` and `https://www.takeoutstar.com` are branded fronts
for the same DeliverLogic / ActiveMenus regional food-delivery network (`fvstar`), sharing
identical HTML card templates, `/restaurants` regional market directories, and restaurant IDs
(`/order/restaurant/<slug>/<id>`).

For a given target address (e.g. "Southgate, MI, USA"), the adapter loads `/restaurants`,
discovers regional market pages (e.g. `Down River Food Express (73)` whose slug lists
Allen Park, Brownstown, Grosse Ile, Lincoln Park, Riverview, Rockwood, Romulus, Southgate,
Taylor, Trenton, Woodhaven, and Wyandotte), visits any market page(s) matching the target
city/region (or falls back to the full `/restaurants` directory if no market slug matches),
and extracts every restaurant card cleanly using pure Python stdlib (no BeautifulSoup).
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import html as html_mod
import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from .adapter import MarketplaceAdapter
from .models import DiscoveredStore, PageInterruption, SurfaceTarget, utc_now_iso

if TYPE_CHECKING:
    from .engine import MarketplaceBrowseEngine

FIVESTAR_BASE = "https://www.fivestar.express"
TAKEOUTSTAR_BASE = "https://www.takeoutstar.com"
LIGHTNING_API_PREFIX = "/rest_api/lightning/v1/"
_LIGHTNING_RESTAURANT_RE = re.compile(r"/rest_api/lightning/v1/restaurant/(\d+)/(?!menu(?:/|$))", flags=re.I)

_TAG_RE = re.compile(r"<[^>]+>")
_CARD_RE = re.compile(
    r'<a\b[^>]*class=["\'][^"\']*\brestaurant-card-wrapper\b[^"\']*["\'][^>]*>(.*?)</a>',
    flags=re.I | re.S,
)
_HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', flags=re.I)
_TITLE_ATTR_RE = re.compile(r'title=["\']([^"\']+)["\']', flags=re.I)
_REST_ID_RE = re.compile(r"/order/restaurant/([^/?#]+)/(\d+)", flags=re.I)
_MARKET_LINK_RE = re.compile(
    r'<a\b[^>]*href=["\']((?:https?://[^"\']+)?/restaurants/[^"\'?#]+)["\'][^>]*>(.*?)</a>',
    flags=re.I | re.S,
)
_BG_IMG_RE = re.compile(r"background-image:\s*url\(([^)]+)\)", flags=re.I)
_FEE_NUM_RE = re.compile(r"\$(\d+(?:\.\d{2})?)")


def _strip_tags(raw_html: str) -> str:
    return re.sub(r"\s+", " ", html_mod.unescape(_TAG_RE.sub(" ", raw_html or ""))).strip()


def _extract_p_class(fragment: str, cls_name: str) -> str:
    m = re.search(
        rf'<p\b[^>]*class=["\'][^"\']*\b{re.escape(cls_name)}\b[^"\']*["\'][^>]*>(.*?)</p>',
        fragment,
        flags=re.I | re.S,
    )
    return _strip_tags(m.group(1)) if m else ""


def _extract_address_tokens(address: str) -> tuple[str, str | None]:
    parts = [p.strip() for p in (address or "").split(",") if p.strip()]
    city = parts[0] if parts else (address or "").strip()
    state = None
    if len(parts) >= 2:
        m = re.match(r"^([A-Za-z]{2})\b", parts[1])
        if m and m.group(1).upper() not in ("US",):
            state = m.group(1).upper()
    return city, state


def extract_activemenus_markets(page_html: str, *, base_url: str) -> list[dict[str, str]]:
    """Extract regional market links (`/restaurants/<slug>`) from the `/restaurants` directory."""
    if not page_html:
        return []
    seen: set[str] = set()
    markets: list[dict[str, str]] = []
    origin = base_url.rstrip("/")
    for m in _MARKET_LINK_RE.finditer(page_html):
        href = html_mod.unescape(m.group(1)).strip()
        label = _strip_tags(m.group(2))
        if not href or not label:
            continue
        full_url = href if href.startswith("http") else f"{origin}{href}"
        low = full_url.lower()
        if low in seen:
            continue
        seen.add(low)
        slug = urlparse(full_url).path.rstrip("/").rsplit("/", 1)[-1]
        markets.append({"label": label, "url": full_url, "slug": slug})
    return markets


def extract_activemenus_cards(
    page_html: str,
    *,
    base_url: str,
    platform_name: str = "fivestar",
    surface_label: str = "homepage",
    market_label: str | None = None,
    default_state: str | None = None,
) -> list[DiscoveredStore]:
    """Parse DeliverLogic / ActiveMenus `<a class='restaurant-card-wrapper'>` cards from HTML."""
    if not page_html or "restaurant-card-wrapper" not in page_html.lower():
        return []
    origin = base_url.rstrip("/")
    source_host = urlparse(origin).netloc.lower()
    ts = utc_now_iso()

    stores: list[DiscoveredStore] = []
    seen_ids: set[str] = set()

    for m in _CARD_RE.finditer(page_html):
        full_tag = m.group(0)
        inner = m.group(1)
        # Extract opening <a ...> tag attributes
        open_end = full_tag.find(">")
        open_tag = full_tag[:open_end] if open_end != -1 else full_tag

        href_m = _HREF_RE.search(open_tag)
        if not href_m:
            continue
        href = html_mod.unescape(href_m.group(1)).strip()
        id_m = _REST_ID_RE.search(href)
        if not id_m:
            continue
        rest_slug = id_m.group(1)
        store_id = id_m.group(2)
        if store_id in seen_ids:
            continue
        seen_ids.add(store_id)

        store_url = href if href.startswith("http") else f"{origin}{href}"
        name = _extract_p_class(inner, "restaurant-card-title")
        if not name:
            t_m = _TITLE_ATTR_RE.search(open_tag)
            if t_m:
                name = re.sub(r"^Order food from\s+", "", html_mod.unescape(t_m.group(1)), flags=re.I).strip()
        if not name:
            continue

        cuisine_txt = _extract_p_class(inner, "restaurant-card-cuisine")
        cuisines = [c.strip() for c in re.split(r"[,•|/]+", cuisine_txt) if c.strip()] if cuisine_txt else []

        min_txt = _extract_p_class(inner, "restaurant-card-minimum")
        fee_txt = _extract_p_class(inner, "restaurant-card-fee")
        eta_txt = _extract_p_class(inner, "restaurant-card-time")

        fee_amt = None
        if fee_txt:
            if "free" in fee_txt.lower():
                fee_amt = 0.0
            else:
                fm = _FEE_NUM_RE.search(fee_txt)
                if fm:
                    fee_amt = float(fm.group(1))

        img_m = _BG_IMG_RE.search(inner)
        image_url = img_m.group(1).strip(" '\"") if img_m else None

        # DeliverLogic renders `restaurant-card-closed-info` with `Preorder` when currently closed
        is_closed_card = "closed" in open_tag.lower()
        is_avail = False if is_closed_card else None

        stores.append(
            DiscoveredStore(
                platform=platform_name,
                store_id=store_id,
                name=name,
                store_url=store_url,
                state=default_state,
                cuisines=cuisines,
                delivery_fee_str=fee_txt or None,
                delivery_fee_amount=fee_amt,
                delivery_available=True,
                pickup_available=True,
                is_currently_available=is_avail,
                eta_str=eta_txt or None,
                image_url=image_url,
                is_restaurant=True,
                classification_reason="activemenus_deliverlogic_directory",
                is_retail_flag=False,
                business_vertical_id="RESTAURANT",
                primary_vertical_id="RESTAURANT",
                primary_vertical_ids=["RESTAURANT"],
                uri_prefix="order/restaurant",
                discovered_via=[surface_label],
                first_seen_at=ts,
                last_seen_at=ts,
                raw_extra={
                    "restaurant_slug": rest_slug,
                    "source_host": source_host,
                    "market": market_label,
                    "minimum_order_text": min_txt or None,
                },
            )
        )
    return stores


def _parse_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if num == num else None
    except (TypeError, ValueError):
        return None


def _parse_flag(val: Any) -> bool | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    s = str(val).strip().upper()
    if s in ("Y", "1", "TRUE"):
        return True
    if s in ("N", "0", "FALSE"):
        return False
    return None


def _extract_lightning_cuisines(raw: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    items = raw if isinstance(raw, list) else ([raw] if isinstance(raw, str) else [])
    for entry in items:
        if isinstance(entry, dict):
            txt = str(entry.get("name") or entry.get("cuisineName") or entry.get("label") or "").strip()
        else:
            txt = str(entry or "").strip()
        for part in re.split(r"[,•|/]+", txt):
            p = part.strip()
            if p and p.lower() not in seen:
                seen.add(p.lower())
                out.append(p)
    return out


def extract_activemenus_lightning_restaurant(
    payload: Any,
    *,
    base_url: str,
    platform_name: str = "fivestar",
    surface_label: str = "homepage",
) -> DiscoveredStore | None:
    """Parse `/rest_api/lightning/v1/restaurant/<id>/...` JSON into an enriched DiscoveredStore."""
    if not isinstance(payload, dict):
        return None
    status = payload.get("status")
    if status is not None and status != 200:
        return None

    store_id = str(payload.get("entityId") or payload.get("sourceId") or "").strip()
    name = str(payload.get("entityName") or payload.get("merchantName") or "").strip()
    if not store_id or not name:
        return None

    addr = payload.get("entityAddress") if isinstance(payload.get("entityAddress"), dict) else {}
    geo = addr.get("geolocation") if isinstance(addr.get("geolocation"), dict) else {}

    street = str(addr.get("address") or payload.get("merchantAddress1") or "").strip() or None
    addr2 = str(payload.get("merchantAddress2") or "").strip()
    if street and addr2 and addr2.lower() not in street.lower():
        street = f"{street} {addr2}"
    city = str(addr.get("city") or payload.get("merchantCity") or "").strip() or None
    state = str(addr.get("state") or payload.get("merchantState") or "").strip().upper() or None
    postal = str(addr.get("zip") or payload.get("merchantZip") or "").strip() or None
    lat = _parse_float(geo.get("lat") if geo.get("lat") is not None else geo.get("latitude"))
    lng = _parse_float(geo.get("lng") if geo.get("lng") is not None else geo.get("longitude"))

    phone = str(payload.get("merchantPhone") or payload.get("phoneNumber") or "").strip() or None
    place_id = str(payload.get("googlePlacesID") or "").strip() or None
    cuisines = _extract_lightning_cuisines(payload.get("cuisines"))
    deliv_avail = _parse_flag(payload.get("delivery"))
    pick_avail = _parse_flag(payload.get("takeout"))
    is_open = payload.get("isOpen") if isinstance(payload.get("isOpen"), bool) else _parse_flag(payload.get("isOpen"))
    logo = str(payload.get("logo") or "").strip() or None

    add_info = payload.get("entityAdditionalInfo") if isinstance(payload.get("entityAdditionalInfo"), dict) else {}
    deliv_loc = add_info.get("deliveryLocation") if isinstance(add_info.get("deliveryLocation"), dict) else {}
    menu_obj = payload.get("menu") if isinstance(payload.get("menu"), dict) else {}

    source_host = urlparse(base_url.rstrip("/")).netloc.lower()
    ts = utc_now_iso()
    return DiscoveredStore(
        platform=platform_name,
        store_id=store_id,
        name=name,
        place_id=place_id,
        street_address=street,
        city=city,
        state=state,
        postal_code=postal,
        phone=phone,
        latitude=lat,
        longitude=lng,
        description=str(payload.get("description") or "").strip() or None,
        cuisines=cuisines,
        delivery_available=deliv_avail,
        pickup_available=pick_avail,
        is_currently_available=is_open,
        image_url=logo,
        is_restaurant=True,
        classification_reason="activemenus_lightning_api",
        is_retail_flag=False,
        business_vertical_id="RESTAURANT",
        primary_vertical_id="RESTAURANT",
        primary_vertical_ids=["RESTAURANT"],
        uri_prefix="order/restaurant",
        discovered_via=[surface_label],
        first_seen_at=ts,
        last_seen_at=ts,
        raw_extra={
            "source_host": source_host,
            "google_place_id": place_id,
            "merchant_name": str(payload.get("merchantName") or "").strip() or None,
            "merchant_website": str(payload.get("merchantWebsite") or "").strip() or None,
            "merchant_hours": payload.get("merchantHours"),
            "delivery_location_id": str(deliv_loc.get("deliveryLocationId") or "").strip() or None,
            "menu_id": str(menu_obj.get("menuId") or "").strip() or None,
            "is_partnered": payload.get("isPartnered"),
            "markup_type": payload.get("markupType"),
            "markup_amount": payload.get("markupAmount"),
            "enriched_via_lightning": True,
        },
    )


def match_activemenus_markets(
    markets: list[dict[str, str]],
    *,
    city_token: str,
    state_token: str | None = None,
) -> list[dict[str, str]]:
    """Return regional markets whose label or slug mentions `city_token` (or Downriver aliases)."""
    norm_city = re.sub(r"[^a-z0-9]+", " ", (city_token or "").lower()).strip()
    if not norm_city:
        return []
    matched: list[dict[str, str]] = []
    for mkt in markets:
        hay = re.sub(r"[^a-z0-9]+", " ", f"{mkt.get('label', '')} {mkt.get('slug', '')}".lower())
        if re.search(rf"\b{re.escape(norm_city)}\b", hay):
            matched.append(mkt)
    # Handle Michigan Downriver cities not spelled verbatim in the slug (e.g. Flat Rock / Gibraltar / Dearborn)
    if not matched and state_token == "MI" and norm_city in {
        "flat rock",
        "gibraltar",
        "melvindale",
        "ecorse",
        "river rouge",
        "grosse ile",
        "downriver",
        "southgate",
    }:
        for mkt in markets:
            if "down river" in (mkt.get("label") or "").lower() or "southgate" in (mkt.get("slug") or "").lower():
                matched.append(mkt)
    return matched


class ActiveMenusBrowseAdapter(MarketplaceAdapter):
    """ActiveMenus / DeliverLogic directory adapter (FiveStar Express & TakeoutStar)."""

    platform_name = "fivestar"
    home_url = f"{FIVESTAR_BASE}/restaurants"

    def __init__(
        self,
        *,
        base_url: str = FIVESTAR_BASE,
        platform_name: str = "fivestar",
        include_all_markets: bool = False,
        enrich_addresses: bool = True,
        enrich_delay_seconds: float = 0.35,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.platform_name = platform_name
        self.home_url = f"{self.base_url}/restaurants"
        self.include_all_markets = include_all_markets
        self.enrich_addresses = enrich_addresses
        self.enrich_delay_seconds = max(0.0, float(enrich_delay_seconds))
        self._markets: list[dict[str, str]] = []
        self._matched_markets: list[dict[str, str]] = []
        self._target_state: str | None = None
        self._active_market_label: str | None = None
        self._capture_directory_cards: bool = False
        self._lightning_token: str | None = None

    def should_capture_response(self, url: str, resource_type: str, content_type: str) -> bool:
        low_url = url.lower()
        host = urlparse(self.base_url).netloc.lower()
        if host not in low_url:
            return False
        path = urlparse(low_url).path
        if resource_type == "document" and "/restaurants" in path:
            return True
        if "json" in (content_type or "").lower() and _LIGHTNING_RESTAURANT_RE.search(path):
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
        path = urlparse(url).path.rstrip("/").lower()
        if "json" in (content_type or "").lower() and _LIGHTNING_RESTAURANT_RE.search(path + "/"):
            try:
                payload = json.loads(body_bytes.decode("utf-8", errors="replace"))
            except Exception:
                return []
            rec = extract_activemenus_lightning_restaurant(
                payload,
                base_url=self.base_url,
                platform_name=self.platform_name,
                surface_label=surface_label,
            )
            return [rec] if rec is not None else []

        html_text = body_bytes.decode("utf-8", errors="replace")
        if path == "/restaurants":
            markets = extract_activemenus_markets(html_text, base_url=self.base_url)
            if markets:
                self._markets = markets
            if not self._capture_directory_cards:
                return []
        return extract_activemenus_cards(
            html_text,
            base_url=self.base_url,
            platform_name=self.platform_name,
            surface_label=surface_label,
            market_label=self._active_market_label,
            default_state=None if self.enrich_addresses else self._target_state,
        )

    def should_scroll_surface(self, target: SurfaceTarget) -> bool:
        # DeliverLogic renders all cards for a market in the initial SSR HTML document.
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
            return PageInterruption(kind="rate_limited", detail="HTTP 429 on ActiveMenus", url=url, status_code=429)
        if any(
            m in low_title or m in low_body
            for m in ("just a moment", "attention required", "verify you are human", "access denied", "cloudflare")
        ):
            return PageInterruption(kind="challenge", detail=f"ActiveMenus challenge (title={title!r})", url=url, status_code=last_status)
        if last_status == 403:
            return PageInterruption(kind="blocked", detail="HTTP 403 on ActiveMenus", url=url, status_code=403)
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
        self._markets = []
        self._matched_markets = []
        # First inspect `/restaurants` index without ingesting out-of-state markets (e.g. Dothan, AL)
        self._capture_directory_cards = False

        await page.goto(self.home_url, wait_until="domcontentloaded", timeout=45000)
        await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
        await engine.drain_responses()
        await engine.check_interruption(page)

        if not self._markets:
            # Fallback: extract directly from rendered DOM if cached/304 response bypassed capture
            self._markets = extract_activemenus_markets(await page.content(), base_url=self.base_url)

        self._matched_markets = match_activemenus_markets(
            self._markets,
            city_token=city_token,
            state_token=state_token,
        )
        return {
            "address": address,
            "base_url": self.base_url,
            "total_markets": len(self._markets),
            "matched_markets": [m["label"] for m in self._matched_markets],
        }

    async def discover_surfaces(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[SurfaceTarget]:
        chosen = self._markets if self.include_all_markets else self._matched_markets
        if chosen:
            surfaces: list[SurfaceTarget] = []
            for mkt in chosen:
                slug_id = re.sub(r"[^a-z0-9]+", "_", mkt["label"].lower()).strip("_")[:48]
                surfaces.append(
                    SurfaceTarget(
                        surface_id=f"market:{slug_id}",
                        kind="market",
                        label=f"{self.platform_name.title()} Market: {mkt['label']}",
                        url=mkt["url"],
                    )
                )
            return surfaces
        # Fallback when city does not match a regional market slug: capture full `/restaurants` index
        return [
            SurfaceTarget(
                surface_id="homepage",
                kind="homepage",
                label=f"{self.platform_name.title()} All Restaurants",
                url=self.home_url,
            )
        ]

    async def _acquire_lightning_token(
        self, page: Any, sample_store_id: str, engine: "MarketplaceBrowseEngine"
    ) -> str | None:
        """Load one Glue storefront page once and extract its public anonymous `api_token`."""
        origin = self.base_url.rstrip("/")
        if self._lightning_token and (page.url or "").startswith(f"{origin}/glue/"):
            return self._lightning_token

        glue_url = f"{origin}/glue/express/{sample_store_id}?pickup=true"
        await page.goto(glue_url, wait_until="domcontentloaded", timeout=45000)
        await engine.pacer.sleep_seconds(max(2.5, engine.pacer.sample_nav_settle()), context="nav_settle")
        await engine.drain_responses()
        await engine.check_interruption(page)

        token = await page.evaluate(
            """async (origin) => {
                const scripts = [...document.scripts].map(s => s.src).filter(Boolean);
                const mainSrc = scripts.find(s => s.startsWith(origin + "/glue/main.") && s.endsWith(".js"));
                if (!mainSrc) return null;
                try {
                    const resp = await fetch(mainSrc, {credentials: "same-origin", redirect: "error"});
                    if (!resp.ok) return null;
                    const txt = await resp.text();
                    const m = txt.match(/this\\.api_token="([^"]+)"/);
                    return m ? m[1] : null;
                } catch (_) {
                    return null;
                }
            }""",
            origin,
        )
        if isinstance(token, str) and token.strip():
            self._lightning_token = token.strip()
            return self._lightning_token
        return None

    async def _enrich_missing_stores(
        self,
        page: Any,
        engine: "MarketplaceBrowseEngine",
        surface_id: str,
    ) -> None:
        """Enrich directory cards missing coordinates/address via same-origin Lightning REST fetch."""
        stores_map = engine.storage.state["stores"]
        pending_ids = [
            sid
            for sid, rec in stores_map.items()
            if rec.get("latitude") is None or not rec.get("street_address")
        ]
        if not pending_ids:
            return

        token = await self._acquire_lightning_token(page, pending_ids[0], engine)
        if not token:
            engine._log(
                f"  [{surface_id}] Glue Lightning bundle/token unavailable on {self.base_url}; "
                f"keeping {len(pending_ids)} directory cards without coordinates"
            )
            return

        date_str = datetime.now(ZoneInfo("America/Detroit")).strftime("%m/%d/%Y")
        origin = self.base_url.rstrip("/")
        # Pause gently between same-origin JSON fetches without exceeding normal pacing scale
        delay_s = max(0.15, self.enrich_delay_seconds * max(0.25, engine.pacer.scale))
        fetched = 0
        failures = 0

        for idx, sid in enumerate(pending_ids, 1):
            cur = stores_map.get(sid) or {}
            if cur.get("latitude") is not None and cur.get("street_address"):
                continue

            api_url = (
                f"{origin}{LIGHTNING_API_PREFIX}restaurant/"
                f"{sid}/11/22/ABCD/12345?language=en&date={date_str}&time=ASAP&type=TAKEOUT"
            )
            status = await page.evaluate(
                """async ({url, token}) => {
                    try {
                        const r = await fetch(url, {
                            credentials: "same-origin",
                            redirect: "error",
                            headers: {
                                "Authorization": "Bearer " + token,
                                "api-source": "glue",
                                "Content-Type": "application/json",
                            },
                        });
                        await r.text();
                        return r.status;
                    } catch (_) {
                        return 0;
                    }
                }""",
                {"url": api_url, "token": token},
            )
            if status == 429:
                engine._log(f"  [{surface_id}] Lightning enrichment hit HTTP 429 at {idx}/{len(pending_ids)}; stopping enrichment")
                break
            if status in (401, 403):
                engine._log(f"  [{surface_id}] Lightning enrichment denied (HTTP {status}); stopping enrichment")
                break
            if status == 200:
                fetched += 1
            else:
                failures += 1

            if idx % 20 == 0:
                await engine.drain_responses()
                engine.storage.save_checkpoint(pacing_summary=engine.pacer.summary())
            if delay_s > 0 and idx < len(pending_ids):
                await asyncio.sleep(delay_s)

        await engine.drain_responses()
        with_coords = sum(
            1 for s in stores_map.values() if s.get("latitude") is not None and s.get("longitude") is not None
        )
        engine._log(
            f"  [{surface_id}] Lightning API enrichment done: fetched={fetched} failures={failures} "
            f"coords={with_coords}/{len(stores_map)}"
        )

    async def open_surface(
        self, page: Any, target: SurfaceTarget, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        self._active_market_label = target.label.split(":", 1)[-1].strip() if ":" in target.label else None
        self._capture_directory_cards = True
        if target.url:
            await page.goto(target.url, wait_until="domcontentloaded", timeout=45000)
            await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
            await engine.drain_responses()
            if self.enrich_addresses:
                await self._enrich_missing_stores(page, engine, target.surface_id)
            return True
        return False

    async def return_home(self, page: Any, engine: "MarketplaceBrowseEngine") -> None:
        return None


class TakeoutStarBrowseAdapter(ActiveMenusBrowseAdapter):
    """TakeoutStar skin of the ActiveMenus / DeliverLogic directory."""

    platform_name = "takeoutstar"
    home_url = f"{TAKEOUTSTAR_BASE}/restaurants"

    def __init__(
        self,
        *,
        include_all_markets: bool = False,
        enrich_addresses: bool = True,
        enrich_delay_seconds: float = 0.35,
    ) -> None:
        super().__init__(
            base_url=TAKEOUTSTAR_BASE,
            platform_name="takeoutstar",
            include_all_markets=include_all_markets,
            enrich_addresses=enrich_addresses,
            enrich_delay_seconds=enrich_delay_seconds,
        )
