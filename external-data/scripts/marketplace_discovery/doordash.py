"""DoorDash browse-discovery adapter for MarketplaceBrowseEngine.

Extracts structured store cards from Next.js App Router Flight SSR HTML and
FacetV2 JSON / GraphQL responses without relying on DOM card scraping.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from collections.abc import Sequence
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, urljoin, urlparse

from .adapter import MarketplaceAdapter
from .models import DiscoveredStore, PageInterruption, SurfaceTarget, utc_now_iso

if TYPE_CHECKING:
    from .engine import MarketplaceBrowseEngine

DOORDASH_BASE = "https://www.doordash.com"

# Non-restaurant carousel titles to skip on /home (matched case-insensitively by substring).
NON_RESTAURANT_CAROUSEL_KEYWORDS: tuple[str, ...] = (
    "grocery",
    "groceries",
    "convenience",
    "drugstore",
    "home essentials",
    "quick essentials",
    "essentials nearby",
    "daily essentials",
    "retail stores",
    "local liquor",
    "liquor",
    "alcohol",
    "beer, wine",
    "wine & spirits",
    "electronics",
    "beauty",
    "apparel",
    "pets",
    "pet supplies",
    "home goods",
    "flowers",
    "party",
    "pharmacy",
    "health &",
    "health and",
    "dashmart",
    "household",
    "personal care",
    "baby",
    "office",
    "hardware",
    "garden",
    "sporting",
    "toys",
    "gift card",
)

# Description tags that indicate non-restaurant stores when business_vertical_id is absent.
NON_RESTAURANT_DESC_TAGS: frozenset[str] = frozenset(
    {
        "grocery",
        "convenience",
        "alcohol",
        "beer",
        "wine",
        "liquor",
        "spirits",
        "pharmacy",
        "drugstore",
        "pet supplies",
        "pets",
        "retail",
        "electronics",
        "beauty",
        "flowers",
        "floral",
        "gift card",
        "gifts",
        "gift",
        "home goods",
        "hardware",
        "apparel",
        "clothing",
        "shoes",
        "snap / ebt",
        "produce",
    }
)

# Common food/restaurant description cues used to prevent false-positive exclusions.
RESTAURANT_DESC_CUES: frozenset[str] = frozenset(
    {
        "american",
        "mexican",
        "pizza",
        "pizzeria",
        "chinese",
        "chicken",
        "burgers",
        "breakfast",
        "sandwiches",
        "soup",
        "coffee",
        "coffee shop",
        "sushi",
        "healthy",
        "comfort food",
        "middle eastern",
        "steak",
        "salad",
        "seafood",
        "thai",
        "desserts",
        "dessert",
        "asian",
        "ramen",
        "italian",
        "fast food",
        "casual dining",
        "bakery",
        "barbecue",
        "bbq",
        "indian",
        "japanese",
        "korean",
        "mediterranean",
        "greek",
        "vietnamese",
        "wings",
        "tacos",
        "cafe",
        "diner",
        "deli",
        "noodles",
        "fried rice",
        "ice cream",
        "smoothies",
        "juice",
        "bubble tea",
        "boba",
        "halal",
        "soul food",
        "cajun",
        "caribbean",
        "latin",
        "spanish",
        "french",
        "steakhouse",
        "subs",
        "hot dogs",
        "coney",
        "shawarma",
        "falafel",
        "pasta",
        "donuts",
        "bagels",
        "brunch",
        "tapas",
        "gastropub",
        "pub",
        "bar & grill",
        "wings",
        "poke",
        "pho",
        "curry",
        "hibachi",
        "teriyaki",
        "vegan",
        "vegetarian",
        "gluten-free",
    }
)

_FLIGHT_PUSH_RE = re.compile(r'^self\.__next_f\.push\(\[1,(".*")\]\)$', re.S)
_FLIGHT_T_RE = re.compile(rb"^T([0-9a-fA-F]+),")


class _ScriptCollector(HTMLParser):
    """Stdlib HTML script collector so DoorDash parsing needs no third-party HTML parser."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._in_script = False
        self._buf: list[str] = []
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            self._in_script = True
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_script:
            self._in_script = False
            self.scripts.append("".join(self._buf))
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._buf.append(data)


def parse_flight_rows(stream_text: str) -> dict[str, Any]:
    """Decode raw Next.js App Router RSC Flight rows (`id:json` and `id:T<hex>,bytes`)."""
    if not stream_text:
        return {}

    raw = stream_text.encode("utf-8")
    n = len(raw)
    pos = 0
    rows: dict[str, Any] = {}

    while pos < n:
        colon = raw.find(b":", pos)
        if colon == -1:
            break
        row_id = raw[pos:colon].decode("utf-8", errors="replace").strip()
        pos = colon + 1
        if pos >= n:
            break

        # Flight binary/text length-prefixed block: T<hex_byte_len>,<bytes>
        m_t = _FLIGHT_T_RE.match(raw[pos : pos + 24])
        if m_t:
            byte_len = int(m_t.group(1), 16)
            pos += m_t.end()
            chunk = raw[pos : pos + byte_len].decode("utf-8", errors="replace")
            pos += byte_len
            rows[row_id] = chunk
            continue

        nl = raw.find(b"\n", pos)
        if nl == -1:
            val_bytes = raw[pos:]
            pos = n
        else:
            val_bytes = raw[pos:nl]
            pos = nl + 1

        val = val_bytes.decode("utf-8", errors="replace")
        if val and val[0] in "[{":
            try:
                rows[row_id] = json.loads(val)
            except Exception:
                rows[row_id] = val
        else:
            rows[row_id] = val

    return rows


def parse_flight_stream(html_text: str) -> dict[str, Any]:
    """Extract and decode Next.js `self.__next_f.push([1, ...])` rows from SSR HTML."""
    collector = _ScriptCollector()
    collector.feed(html_text)
    parts: list[str] = []
    for raw_script in collector.scripts:
        text = raw_script.strip()
        if not text.startswith("self.__next_f.push("):
            continue
        match = _FLIGHT_PUSH_RE.match(text)
        if not match:
            continue
        try:
            decoded = json.loads(match.group(1))
        except Exception:
            continue
        if isinstance(decoded, str):
            parts.append(decoded)

    if not parts:
        return {}
    return parse_flight_rows("".join(parts))


def _resolve_flight_refs(obj: Any, rows: dict[str, Any], depth: int = 0) -> Any:
    if depth > 7:
        return obj
    if isinstance(obj, str):
        if obj.startswith("$") and 2 <= len(obj) <= 6 and obj[1:] in rows:
            return _resolve_flight_refs(rows[obj[1:]], rows, depth + 1)
        return obj
    if isinstance(obj, dict):
        return {k: _resolve_flight_refs(v, rows, depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_flight_refs(v, rows, depth + 1) for v in obj]
    return obj


def _maybe_parse_json(val: Any) -> Any:
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.startswith(("{", "[")):
            try:
                return json.loads(stripped)
            except Exception:
                return val
    return val


def _parse_text_custom(raw_custom: Any) -> dict[str, str]:
    """Normalize FacetV2 `text.custom` (either dict or list of `{key, value}` tuples)."""
    if isinstance(raw_custom, dict):
        return {str(k): str(v) for k, v in raw_custom.items() if v is not None}
    if isinstance(raw_custom, list):
        out: dict[str, str] = {}
        for item in raw_custom:
            if isinstance(item, dict) and item.get("key") is not None and item.get("value") is not None:
                out[str(item["key"])] = str(item["value"])
        return out
    return {}


def _parse_bool(val: Any) -> bool | None:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return None


def _parse_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if num == num else None  # reject NaN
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


def _parse_cuisines_from_description(description: str | None) -> list[str]:
    """Extract cuisine tags from descriptions like '$ • Mexican, Casual Dining'."""
    if not description:
        return []
    text = description.strip()
    if not text or text == "$undefined":
        return []
    # Carousel descriptions often look like "0.8 mi • 18 min • $0 delivery fee" — skip those.
    if re.search(r"\b\d+(?:\.\d+)?\s*mi\b|\b\d+\s*min\b|delivery fee", text, re.I):
        return []
    parts = [p.strip() for p in text.split("•")]
    tags: list[str] = []
    for part in parts:
        if not part or re.fullmatch(r"\$+", part):
            continue
        for token in part.split(","):
            cleaned = token.strip()
            if cleaned and not re.fullmatch(r"\$+", cleaned):
                tags.append(cleaned)
    return tags


def _decode_uri_vertical_ids(uri: str | None) -> list[str]:
    if not uri or "cursor=" not in uri:
        return []
    try:
        qs = parse_qs(urlparse(uri).query)
        cursor_b64 = (qs.get("cursor") or [None])[0]
        if not cursor_b64:
            return []
        pad = "=" * (-len(cursor_b64) % 4)
        obj = json.loads(base64.b64decode(cursor_b64 + pad).decode("utf-8", errors="replace"))
        vids = obj.get("store_primary_vertical_ids")
        if isinstance(vids, list):
            return [str(v) for v in vids]
    except Exception:
        pass
    return []


def classify_doordash_store(
    *,
    business_vertical_id: str | None,
    is_retail_flag: bool | None,
    uri_prefix: str | None,
    cuisines: list[str],
    description: str | None,
) -> tuple[bool, str]:
    """Classify a DoorDash store card as restaurant vs non-restaurant retail/grocery."""
    bvid = str(business_vertical_id).strip() if business_vertical_id not in (None, "") else None
    if bvid is not None and bvid != "0":
        return False, f"non_restaurant_bvid:{bvid}"
    if is_retail_flag is True:
        return False, "is_retail_true"
    if uri_prefix and uri_prefix != "store":
        return False, f"non_store_uri:{uri_prefix}"

    low_tags = {c.lower().strip() for c in cuisines if c}
    if low_tags:
        has_non_rest = bool(low_tags & NON_RESTAURANT_DESC_TAGS)
        has_rest = bool(low_tags & RESTAURANT_DESC_CUES)
        if has_non_rest and not has_rest:
            matched = sorted(low_tags & NON_RESTAURANT_DESC_TAGS)
            return False, f"non_restaurant_tags:{','.join(matched)}"

    if bvid == "0":
        return True, "business_vertical_id=0"
    if is_retail_flag is False and uri_prefix == "store":
        return True, "is_retail_false_and_store_uri"
    if uri_prefix == "store":
        return True, "store_uri_default"
    return True, "default_restaurant"


def _normalize_store_node(
    node: dict[str, Any], *, surface_label: str, rows: dict[str, Any] | None = None
) -> DiscoveredStore | None:
    if rows is not None:
        node = _resolve_flight_refs(node, rows)

    comp = node.get("component")
    comp_id = comp.get("id") if isinstance(comp, dict) else None
    if comp_id not in ("row.store", "card.store", "card.square"):
        return None

    logging_raw = _maybe_parse_json(node.get("logging"))
    logging = logging_raw if isinstance(logging_raw, dict) else {}

    custom_raw = _maybe_parse_json(node.get("custom"))
    custom = custom_raw if isinstance(custom_raw, dict) else {}

    store_id = custom.get("store_id") or logging.get("store_id")
    if not store_id:
        nid = str(node.get("id") or "")
        m = re.search(r":(\d{3,})(?::|$)", nid)
        if m:
            store_id = m.group(1)
    if not store_id:
        return None
    store_id = str(store_id).strip()

    text = node.get("text") if isinstance(node.get("text"), dict) else {}
    text_custom = _parse_text_custom(text.get("custom"))

    name = str(logging.get("store_name") or text.get("title") or "").strip()
    if not name or name == "$undefined":
        return None

    description = text.get("description")
    if not isinstance(description, str) or description == "$undefined":
        description = None

    # Parse click URI
    events = node.get("events") if isinstance(node.get("events"), dict) else {}
    click = events.get("click") if isinstance(events.get("click"), dict) else {}
    click_data = _maybe_parse_json(click.get("data"))
    click_data = click_data if isinstance(click_data, dict) else {}
    raw_uri = click_data.get("uri") if isinstance(click_data.get("uri"), str) else None
    domain = click_data.get("domain") if isinstance(click_data.get("domain"), str) else DOORDASH_BASE

    uri_prefix: str | None = None
    store_url: str | None = None
    if raw_uri:
        clean_rel = raw_uri.lstrip("/")
        if clean_rel.startswith("convenience/store/"):
            uri_prefix = "convenience/store"
            store_url = f"{DOORDASH_BASE}/convenience/store/{store_id}/"
        elif clean_rel.startswith("store/"):
            uri_prefix = "store"
            store_url = f"{DOORDASH_BASE}/store/{store_id}/"
        else:
            uri_prefix = clean_rel.split("/", 1)[0] or None
            store_url = urljoin(domain, "/" + clean_rel.split("?", 1)[0])
    else:
        store_url = f"{DOORDASH_BASE}/store/{store_id}/"

    # Ratings
    rating_obj = custom.get("rating") if isinstance(custom.get("rating"), dict) else {}
    rating = _parse_float(logging.get("star_rating"))
    if rating is None:
        rating = _parse_float(rating_obj.get("average_rating"))
    if rating is not None:
        rating = round(rating, 2)
    rating_count = _parse_int(logging.get("num_star_rating"))

    # Verticals & classification
    bvid_raw = logging.get("business_vertical_id")
    bvid = str(bvid_raw).strip() if bvid_raw not in (None, "") else None
    spvid_raw = logging.get("store_primary_vertical_id")
    spvid = str(spvid_raw).strip() if spvid_raw not in (None, "") else None

    spvids_raw = logging.get("store_primary_vertical_ids")
    primary_vertical_ids: list[str] = []
    if isinstance(spvids_raw, str) and spvids_raw.strip():
        primary_vertical_ids = [s.strip() for s in spvids_raw.split(",") if s.strip()]
    elif isinstance(spvids_raw, list):
        primary_vertical_ids = [str(s).strip() for s in spvids_raw if str(s).strip()]
    if not primary_vertical_ids:
        primary_vertical_ids = _decode_uri_vertical_ids(raw_uri)

    is_retail_flag = _parse_bool(text_custom.get("is_retail"))
    cuisines = _parse_cuisines_from_description(description)

    is_restaurant, reason = classify_doordash_store(
        business_vertical_id=bvid,
        is_retail_flag=is_retail_flag,
        uri_prefix=uri_prefix,
        cuisines=cuisines,
        description=description,
    )

    # Featured preview items (window shopping)
    featured_items: list[dict[str, Any]] = []
    ws = custom.get("window_shopping") if isinstance(custom.get("window_shopping"), dict) else {}
    for card in (ws.get("cards") or [])[:10]:
        if isinstance(card, dict) and card.get("name"):
            featured_items.append(
                {
                    "card_id": card.get("card_id"),
                    "name": card.get("name"),
                    "price": card.get("price"),
                }
            )

    image_url = logging.get("display_image_url") or logging.get("header_image_url")
    if not image_url and isinstance(ws.get("cover"), dict):
        img = (ws["cover"].get("image") or {}).get("remote") or {}
        if isinstance(img, dict):
            image_url = img.get("uri")

    ts = utc_now_iso()
    return DiscoveredStore(
        platform="doordash",
        store_id=store_id,
        name=name,
        store_url=store_url,
        business_id=str(logging["business_id"]) if logging.get("business_id") not in (None, "") else None,
        place_id=str(logging["place_id"]) if logging.get("place_id") not in (None, "") else None,
        latitude=_parse_float(logging.get("store_latitude")),
        longitude=_parse_float(logging.get("store_longitude")),
        distance_miles=_parse_float(logging.get("store_distance_in_miles")),
        description=description,
        cuisines=cuisines,
        price_range=_parse_int(logging.get("price_range")),
        rating=rating,
        rating_count=rating_count,
        delivery_available=_parse_bool(logging.get("delivery_available")),
        pickup_available=_parse_bool(logging.get("pickup_available")),
        is_currently_available=_parse_bool(custom.get("is_currently_available")),
        next_open_time=logging.get("next_open_time") or None,
        next_close_time=logging.get("next_close_time") or None,
        delivery_fee_amount=_parse_float(logging.get("delivery_fee_amount")),
        delivery_fee_str=(
            logging.get("final_delivery_fee_line_str")
            or logging.get("delivery_fee_str")
            or text_custom.get("delivery_fee_string")
            or None
        ),
        eta_str=text_custom.get("eta_display_string") or logging.get("store_display_asap_time") or None,
        image_url=str(image_url) if image_url else None,
        featured_items=featured_items,
        is_restaurant=is_restaurant,
        classification_reason=reason,
        is_retail_flag=is_retail_flag,
        business_vertical_id=bvid,
        primary_vertical_id=spvid,
        primary_vertical_ids=primary_vertical_ids,
        uri_prefix=uri_prefix,
        discovered_via=[surface_label],
        first_seen_at=ts,
        last_seen_at=ts,
        raw_extra={
            "component_id": comp_id,
            "asap_time": _parse_float(logging.get("asap_time")),
            "is_sponsored": _parse_bool(logging.get("is_sponsored")),
            "shows_dashpass_badging": _parse_bool(logging.get("shows_dashpass_badging")),
            "accessory": text.get("accessory") if isinstance(text.get("accessory"), str) and text.get("accessory") else None,
        },
    )


def extract_facet_stores(
    root: Any, *, surface_label: str, flight_rows: dict[str, Any] | None = None
) -> list[DiscoveredStore]:
    """Walk a FacetV2 JSON tree (or Flight row map) and extract all normalized store cards."""
    stores: list[DiscoveredStore] = []

    def walk(obj: Any, depth: int = 0) -> None:
        if depth > 28:
            return
        if isinstance(obj, dict):
            comp = obj.get("component")
            if isinstance(comp, dict) and comp.get("id") in ("row.store", "card.store", "card.square"):
                st = _normalize_store_node(obj, surface_label=surface_label, rows=flight_rows)
                if st is not None:
                    stores.append(st)
                return
            for val in obj.values():
                walk(val, depth + 1)
        elif isinstance(obj, list):
            for val in obj:
                walk(val, depth + 1)

    walk(root)
    return stores


def is_non_restaurant_carousel_title(title: str) -> bool:
    low = (title or "").strip().lower()
    if low.startswith("see all "):
        low = low[len("see all ") :].strip()
    return any(kw in low for kw in NON_RESTAURANT_CAROUSEL_KEYWORDS)


# Observed DoorDash top-bar cuisine chips ranked from highest to lowest average cards returned
# across 6 completed Downriver anchors (Southgate, Wayne, Flat Rock, Dearborn, Taylor, Garden City).
DOORDASH_CUISINES_BY_COUNT: tuple[str, ...] = (
    "Chicken",
    "Sandwiches",
    "Burgers",
    "Steak",
    "Coffee",
    "Salad",
    "Fast Food",
    "Italian",
    "American",
    "Soup",
    "Comfort Food",
    "Desserts",
    "Middle Eastern",
    "Breakfast",
    "Mexican",
    "Healthy",
    "Seafood",
    "Halal",
    "Greek",
    "Pizza",
    "Smoothie",
    "Pho",
    "Asian",
    "Ramen",
    "Chinese",
    "Bakery",
    "European",
    "Sushi",
    "Drinks",
    "Thai",
    "Spanish",
    "Japanese",
    "Indian",
    "Korean",
    "Snacks",
)


def parse_doordash_cuisine_spec(
    spec: str | Sequence[str] | None,
) -> list[tuple[str, int | str | None]]:
    """Parse one or more `--doordash-cuisines` selectors into an ordered directive list.

    Accepts a single string (optionally comma-separated) or a sequence of strings so callers
    can combine multiple selectors (evaluated in order and deduplicated), e.g.:
      - `"on-page"` (default): visit only the live top-bar chips rendered on `/home`.
      - `"all"` / `"all-chips"`: live `/home` chips plus any missing chips from DOORDASH_CUISINES_BY_COUNT.
      - `"top:N"` / `"top-N"`: visit the top N cuisines by observed DoorDash card count.
      - `"bottom:N"` / `"bottom-N"`: visit the bottom N cuisines by count (rarest/smallest first).
      - explicit cuisine names (e.g. `"Italian"`, `"Middle Eastern"`).
      - combinations like `["on-page", "top:10"]`, `"on-page,top:10"`, or `["top:10", "bottom:5"]`.
    """
    if spec is None:
        return [("on-page", None)]
    raw_items = [spec] if isinstance(spec, str) else list(spec)
    tokens: list[str] = []
    for item in raw_items:
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned:
                tokens.append(cleaned)
    if not tokens:
        return [("on-page", None)]

    directives: list[tuple[str, int | str | None]] = []
    for raw in tokens:
        low = raw.lower()
        if low in ("on-page", "on_page", "onpage", "default"):
            directives.append(("on-page", None))
            continue
        if low in ("all", "all-chips", "all_chips"):
            directives.append(("all", None))
            continue
        m_top = re.match(r"^top[:\-_ ]?(\d+)$", low)
        if m_top:
            n = int(m_top.group(1))
            if n <= 0:
                raise ValueError(f"DoorDash top-N cuisine count must be >= 1, got {raw!r}")
            directives.append(("top", n))
            continue
        m_bot = re.match(r"^bottom[:\-_ ]?(\d+)$", low)
        if m_bot:
            n = int(m_bot.group(1))
            if n <= 0:
                raise ValueError(f"DoorDash bottom-N cuisine count must be >= 1, got {raw!r}")
            directives.append(("bottom", n))
            continue
        if low.startswith(("top:", "top-", "bottom:", "bottom-")) or low in ("top", "bottom"):
            raise ValueError(
                f"Invalid DoorDash cuisine spec {raw!r}; expected 'on-page', 'all', 'top:N', 'bottom:N', or cuisine names"
            )
        directives.append(("custom", raw))
    return directives


class DoorDashBrowseAdapter(MarketplaceAdapter):
    """DoorDash implementation of MarketplaceAdapter."""

    platform_name = "doordash"
    home_url = "https://www.doordash.com/"
    supports_tab_recycle = True

    def __init__(
        self,
        *,
        cuisine_spec: str | Sequence[str] | None = "on-page",
        cuisines_only: bool = False,
    ) -> None:
        self.cuisine_directives = parse_doordash_cuisine_spec(cuisine_spec)
        self.cuisine_spec = cuisine_spec
        self.cuisines_only = bool(cuisines_only)
        self._accept_responses: bool = True

    def should_capture_response(self, url: str, resource_type: str, content_type: str) -> bool:
        if not self._accept_responses:
            return False
        low_url = url.lower()
        if "www.doordash.com" not in low_url:
            return False
        if any(
            skip in low_url
            for skip in (
                "iguazu",
                "cdn-cgi",
                "getconsumerorderswithdetails",
                "getpaymentconfig",
                "campaigndetails",
                "deviceattestation",
                "getplacements",
                "autocompletefacetfeed",
                "externalstores",
                "get_modal",
                "experiments",
            )
        ):
            return False
        ct = (content_type or "").lower()
        path = urlparse(low_url).path
        browse_paths = ("/home", "/search/store", "/categories", "/offers", "/vertical", "/cuisine")
        if resource_type == "document" and "html" in ct:
            return path.startswith(browse_paths)
        if resource_type in ("fetch", "xhr") and "text/x-component" in ct:
            return path.startswith(browse_paths)
        if resource_type in ("fetch", "xhr") and "json" in ct:
            return any(
                hint in low_url
                for hint in (
                    "/unified-gateway/cx/",
                    "/graphql/",
                    "facetfeed",
                    "feed/homepage",
                    "searchwithfilter",
                    "offersverticalpage",
                    "category",
                )
            )
        return False

    def parse_response(
        self,
        url: str,
        content_type: str,
        body_bytes: bytes,
        *,
        surface_label: str,
    ) -> list[DiscoveredStore]:
        if not self._accept_responses:
            return []
        ct = (content_type or "").lower()
        text = body_bytes.decode("utf-8", errors="replace")
        if "text/x-component" in ct:
            rows = parse_flight_rows(text)
            if not rows:
                return []
            return extract_facet_stores(rows, surface_label=surface_label, flight_rows=rows)
        if "json" in ct or text.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(text)
            except Exception:
                return []
            return extract_facet_stores(parsed, surface_label=surface_label)
        if "html" in ct or "self.__next_f.push" in text:
            rows = parse_flight_stream(text)
            if not rows:
                return []
            return extract_facet_stores(rows, surface_label=surface_label, flight_rows=rows)
        return []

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

        if "identity.doordash.com" in low_url:
            return PageInterruption(
                kind="login_required",
                detail="Redirected to DoorDash sign-in page",
                url=url,
                status_code=last_status,
            )

        if last_status == 429:
            return PageInterruption(
                kind="rate_limited",
                detail="Received HTTP 429 from DoorDash",
                url=url,
                status_code=429,
            )

        challenge_markers = (
            "just a moment",
            "attention required",
            "verify you are human",
            "checking your browser",
            "cf-browser-verification",
            "access denied",
            "pardon our interruption",
            "unusual traffic",
            "complete the security check",
        )
        if any(m in low_title or m in low_body for m in challenge_markers):
            return PageInterruption(
                kind="challenge",
                detail=f"Anti-bot/CAPTCHA challenge detected (title={title!r})",
                url=url,
                status_code=last_status,
            )

        if last_status == 403 and "doordash" in low_url:
            return PageInterruption(
                kind="blocked",
                detail=f"HTTP 403 block on {url}",
                url=url,
                status_code=403,
            )

        return None

    async def dismiss_known_blockers(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[str]:
        dismissed: list[str] = []
        # 1. Mobile/narrow app-install sheet ("Keep using web")
        sheet_btn = page.locator('[data-testid="LAYER-MANAGER-SHEET"] button:has-text("Keep using web")').first
        try:
            if await sheet_btn.is_visible():
                await engine.human_click_locator(page, sheet_btn)
                dismissed.append("app_install_sheet")
                await engine.pacer.sleep_seconds(0.8, context="blocker_dismiss")
        except Exception:
            pass

        # 2. Optional sign-in / promo modal overlay (may appear on landing or /home)
        sign_in_modal_selectors = (
            '[data-testid="LAYER-MANAGER-MODAL"] button[aria-label="Close"]',
            'div[role="dialog"] button[aria-label="Close"]',
            'div[role="dialog"] button[aria-label*="close" i]',
            'div[role="dialog"] button:has-text("Continue as guest")',
            'div[role="dialog"] button:has-text("Maybe later")',
            'div[role="dialog"] button:has-text("Not now")',
        )
        for sel in sign_in_modal_selectors:
            btn = page.locator(sel).first
            try:
                if await btn.is_visible():
                    dialog = page.locator('div[role="dialog"], [data-testid="LAYER-MANAGER-MODAL"]').first
                    dialog_txt = (await dialog.inner_text()) if await dialog.is_visible() else ""
                    if any(w in dialog_txt.lower() for w in ("human", "captcha", "verify", "puzzle")):
                        continue
                    await engine.human_click_locator(page, btn)
                    dismissed.append(sel)
                    await engine.pacer.sleep_seconds(0.8, context="blocker_dismiss")
                    break
            except Exception:
                continue

        # 3. Sign-in iframe modal (identity.doordash.com inside an overlay frame)
        try:
            auth_iframe = page.locator('iframe[src*="identity.doordash.com"]').first
            if await auth_iframe.is_visible():
                # Try close button inside the auth iframe or parent overlay, then Escape
                closed = False
                for frame in page.frames:
                    if "identity.doordash.com" in (frame.url or ""):
                        close_btn = frame.locator('button[aria-label*="close" i], button[data-testid*="close" i]').first
                        if await close_btn.is_visible():
                            await close_btn.click()
                            closed = True
                            dismissed.append("identity_iframe_close")
                            break
                if not closed:
                    await page.keyboard.press("Escape")
                    dismissed.append("identity_iframe_escape")
                await engine.pacer.sleep_seconds(0.9, context="blocker_dismiss")
        except Exception:
            pass

        return dismissed

    @staticmethod
    def _extract_state_token(address: str) -> str | None:
        parts = [p.strip() for p in (address or "").split(",") if p.strip()]
        for part in parts[1:]:
            m = re.match(r"^([A-Za-z]{2})\b", part)
            if m and m.group(1).upper() not in ("US", "UK", "CA"):
                return m.group(1).upper()
            if m and m.group(1).upper() == "CA":
                # Keep California if followed by zip or USA, not standalone Canada
                if re.search(r"\b\d{5}\b", part) or any("usa" in p.lower() for p in parts[1:]):
                    return "CA"
        return None

    async def set_location(
        self, page: Any, address: str, engine: "MarketplaceBrowseEngine"
    ) -> dict[str, Any]:
        """Enter the delivery address on DoorDash landing or home page (fail-closed state check)."""
        first_token = address.split(",")[0].strip()
        state_token = self._extract_state_token(address)
        # Do not ingest stale-location homepage cards if reusing a profile saved to another city/state.
        self._accept_responses = False

        await page.goto(self.home_url, wait_until="domcontentloaded", timeout=60000)
        await engine.pacer.sleep_seconds(max(3.5, engine.pacer.sample_nav_settle()), context="nav_settle")
        await engine.check_interruption(page)
        await self.dismiss_known_blockers(page, engine)

        # If redirected straight to /home with an existing address, check BOTH address & state before reusing.
        started_on_home = "/home" in page.url
        if started_on_home:
            addr_btn = page.locator(
                'button[data-testid="addressTextButton"], button[aria-label*="address" i], button[data-testid*="Address"]'
            ).first
            if await addr_btn.is_visible():
                current_txt = (await addr_btn.inner_text()).strip()
                first_ok = bool(first_token) and first_token.lower() in current_txt.lower()
                state_ok = (not state_token) or bool(re.search(rf"\b{re.escape(state_token)}\b", current_txt, re.I))
                prev_verified = str((engine.storage.state.get("location_result") or {}).get("verified_header") or "")
                already_verified = bool(first_token) and first_token.lower() in prev_verified.lower()
                if first_ok and (state_ok or already_verified):
                    self._accept_responses = True
                    await page.goto(page.url, wait_until="domcontentloaded", timeout=60000)
                    await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="home_hydrate")
                    await engine.drain_responses()
                    return {"address": address, "matched_existing": current_txt, "verified_header": current_txt, "url": page.url}
                await engine.human_click_locator(page, addr_btn)
                await engine.pacer.sleep_seconds(1.4, context="address_modal_open")

        # Find the delivery address input
        input_selectors = (
            'input[data-testid="AddressAutocompleteField"]',
            "#HomeAddressAutocomplete",
            'input[placeholder*="delivery address" i]',
            'input[placeholder*="your address" i]',
            'input[aria-label*="delivery address" i]',
            'input[aria-label*="address" i]',
            'input[data-testid*="AddressAutocomplete"]',
            'input[role="combobox"]',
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
            raise RuntimeError(f"Could not find DoorDash address input on {page.url}")

        # Dismiss any late-appearing sign-in overlay right before clicking the address input
        for attempt in range(3):
            await self.dismiss_known_blockers(page, engine)
            await engine.human_type_locator(page, addr_input, address)
            typed_val = (await addr_input.input_value()).strip()
            if first_token.lower() in typed_val.lower():
                break
            await engine.pacer.sleep_seconds(0.8, context="address_retry_focus")

        await engine.pacer.sleep_seconds(2.8, context="autocomplete_wait")

        # Prefer autocomplete suggestions matching BOTH first_token AND state_token (fail-closed against wrong states).
        option_selectors: list[str] = []
        if state_token:
            option_selectors.extend(
                [
                    f'[data-testid^="AddressAutocompleteSuggestion-"]:has-text("{first_token}"):has-text("{state_token}")',
                    f'[data-testid="AddressAutocompleteSuggestion"]:has-text("{first_token}"):has-text("{state_token}")',
                    f'button[type="submit"]:has-text("{first_token}"):has-text("{state_token}")',
                    f'[role="option"]:has-text("{first_token}"):has-text("{state_token}")',
                    f'[role="listbox"] button:has-text("{first_token}"):has-text("{state_token}")',
                    f'[role="listbox"] li:has-text("{first_token}"):has-text("{state_token}")',
                    f'[data-testid^="AddressAutocompleteSuggestion-"]:has-text("{state_token}")',
                    f'[data-testid="AddressAutocompleteSuggestion"]:has-text("{state_token}")',
                    f'[role="option"]:has-text("{state_token}")',
                ]
            )
        option_selectors.extend(
            [
                f'[data-testid^="AddressAutocompleteSuggestion-"]:has-text("{first_token}")',
                f'[data-testid="AddressAutocompleteSuggestion"]:has-text("{first_token}")',
                f'button[type="submit"]:has-text("{first_token}")',
                f'[role="option"]:has-text("{first_token}")',
                f'[role="listbox"] button:has-text("{first_token}")',
                f'[role="listbox"] li:has-text("{first_token}")',
                '[data-testid^="AddressAutocompleteSuggestion-"]',
                '[data-testid="AddressAutocompleteSuggestion"]',
                '[role="option"]',
            ]
        )
        clicked_option = None
        selected_loc = None
        for sel in option_selectors:
            loc = page.locator(sel)
            try:
                cnt = await loc.count()
            except Exception:
                continue
            for idx in range(min(cnt, 8)):
                opt = loc.nth(idx)
                try:
                    if not await opt.is_visible():
                        continue
                    txt = (await opt.inner_text(timeout=1500)).strip().replace("\n", ", ")
                    if not txt:
                        continue
                    if state_token and not re.search(rf"\b{re.escape(state_token)}\b", txt, re.I):
                        continue
                    clicked_option = txt
                    selected_loc = opt
                    break
                except Exception:
                    continue
            if selected_loc is not None:
                break

        if selected_loc is None:
            raise RuntimeError(
                f"DoorDash autocomplete had no suggestion matching {address!r} (state={state_token!r}) on {page.url}"
            )

        # If starting on landing page, clicking the suggestion may navigate directly to /home.
        # If starting inside the /home overlay, keep capture gated until Save commits the new address.
        if not started_on_home:
            self._accept_responses = True
        await engine.human_click_locator(page, selected_loc)
        await engine.pacer.sleep_seconds(1.8, context="address_select_settle")

        # Click Save / Find Restaurants if the /home address overlay or landing submit button is still present.
        clicked_submit = False
        for submit_sel in (
            'button[data-testid="AddressSaveButton"]',
            '[data-testid="overlay-content"] button:has-text("Save")',
            'button[aria-label="Find Restaurants"]',
            'button[data-testid="AddressAutocompleteSubmitButton"]',
            'button[aria-label*="Save" i]',
            'button:has-text("Save")',
            'button:has-text("Find Restaurants")',
        ):
            btn = page.locator(submit_sel).first
            try:
                if await btn.is_visible():
                    self._accept_responses = True
                    await engine.human_click_locator(page, btn)
                    clicked_submit = True
                    await engine.pacer.sleep_seconds(2.5, context="address_save_settle")
                    break
            except Exception:
                continue

        self._accept_responses = True

        # Wait up to 25s for /home to finish loading
        for _ in range(25):
            if "/home" in page.url:
                break
            await asyncio.sleep(1.0)
        await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="home_hydrate")
        await engine.check_interruption(page)
        await self.dismiss_known_blockers(page, engine)

        if "/home" not in page.url:
            raise RuntimeError(f"Failed to reach DoorDash /home after setting address; url={page.url}")

        # Verify the active header address button updated to our target street/city (fail-closed).
        verified_header = None
        addr_btn_after = page.locator('button[data-testid="addressTextButton"]').first
        for _ in range(10):
            try:
                if await addr_btn_after.is_visible():
                    verified_header = (await addr_btn_after.inner_text()).strip()
                    if first_token and first_token.lower() in verified_header.lower():
                        break
            except Exception:
                pass
            await asyncio.sleep(0.8)

        if verified_header and first_token and first_token.lower() not in verified_header.lower():
            raise RuntimeError(
                f"DoorDash /home address header did not update to {first_token!r} "
                f"(got {verified_header!r}, clicked_submit={clicked_submit})"
            )

        # If we updated the address from an already-loaded /home page, reload /home cleanly
        # so the SSR Flight payload and homepage feed reflect the newly saved Michigan address.
        if started_on_home:
            await page.goto(f"{DOORDASH_BASE}/home", wait_until="domcontentloaded", timeout=60000)
            await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="home_reload_hydrate")
            await engine.check_interruption(page)
            await self.dismiss_known_blockers(page, engine)

        await engine.drain_responses()

        return {
            "address": address,
            "selected_suggestion": clicked_option,
            "verified_header": verified_header,
            "url": page.url,
        }

    async def discover_surfaces(
        self, page: Any, engine: "MarketplaceBrowseEngine"
    ) -> list[SurfaceTarget]:
        """Discover homepage, all See All category links, and all top-bar buttons."""
        raw = await page.evaluate(
            """() => {
                // 1. Top-bar cuisine/category links (around Fast Food / Pizza / Deals / Meal Box)
                const anchor = document.querySelector('a[href*="Fast%20Food"], a[href*="/search/store/"]');
                let bar = null;
                if (anchor) {
                    bar = anchor.closest('[data-testid="DynamicHeightContentCarousel"], [role="region"]')
                       || anchor.parentElement?.parentElement?.parentElement;
                }
                const topBar = [];
                if (bar) {
                    for (const el of bar.querySelectorAll('a[href]')) {
                        const text = (el.innerText || '').trim();
                        const href = el.getAttribute('href') || '';
                        if (text && href) topBar.push({text, href});
                    }
                }
                // 2. All "See All" carousel links (English, Spanish, or structural /categories links)
                const seeAll = [];
                for (const a of document.querySelectorAll('a[href]')) {
                    const txt = (a.innerText || '').trim();
                    const aria = a.getAttribute('aria-label') || '';
                    const href = a.getAttribute('href') || '';
                    if (/^(see all|ver todo)$/i.test(txt) || /^(see all|ver todo) /i.test(aria) || href.startsWith('/categories')) {
                        seeAll.push({text: txt, aria, href});
                    }
                }
                return {url: location.href, topBar, seeAll};
            }"""
        )

        targets: list[SurfaceTarget] = []
        seen_ids: set[str] = set()

        if not self.cuisines_only:
            targets.append(
                SurfaceTarget(
                    surface_id="homepage",
                    kind="homepage",
                    label="Homepage feed",
                    url=raw.get("url") or f"{DOORDASH_BASE}/home",
                    href="/home",
                )
            )
            seen_ids.add("homepage")

            # Add "See All" carousel links
            for item in raw.get("seeAll") or []:
                href = (item.get("href") or "").strip()
                aria = (item.get("aria") or "").strip()
                if not href:
                    continue
                label = aria[len("See All ") :].strip() if aria.lower().startswith("see all ") else (aria or href[:40])
                slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or "carousel"
                sid = f"see_all:{slug}"
                if sid in seen_ids:
                    continue
                seen_ids.add(sid)

                full_url = urljoin(DOORDASH_BASE, href)
                skip_reason: str | None = None
                if href.startswith(("/vertical/feed", "/tabs/grocery", "/tabs/retail", "/courier")):
                    skip_reason = "non_restaurant_vertical_link"
                elif is_non_restaurant_carousel_title(label):
                    skip_reason = "non_restaurant_carousel"

                targets.append(
                    SurfaceTarget(
                        surface_id=sid,
                        kind="see_all",
                        label=f"See All: {label}",
                        url=full_url,
                        aria_label=aria or None,
                        href=href,
                        status="skipped" if skip_reason else "pending",
                        skip_reason=skip_reason,
                    )
                )

        # Index live on-page top-bar chips so selected modes reuse native /home hrefs when present.
        live_top_bar: list[tuple[str, str]] = []
        live_by_slug: dict[str, tuple[str, str]] = {}
        for item in raw.get("topBar") or []:
            text = (item.get("text") or "").strip()
            href = (item.get("href") or "").strip()
            if not text or not href:
                continue
            slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "topbar"
            if slug not in live_by_slug:
                live_top_bar.append((text, href))
                live_by_slug[slug] = (text, href)

        def _append_cuisine_target(text: str, href: str | None) -> None:
            slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "topbar"
            sid = f"top_bar:{slug}"
            if sid in seen_ids:
                return
            seen_ids.add(sid)
            if href:
                full_url = urljoin(DOORDASH_BASE, href)
            else:
                full_url = f"{DOORDASH_BASE}/search/store/{quote(text, safe='')}?suggestion_type=cuisine"
            skip_reason = None
            if href and href.startswith(("/courier", "/tabs/grocery", "/tabs/retail", "/vertical/feed")):
                skip_reason = "non_restaurant_top_bar_link"
            elif is_non_restaurant_carousel_title(text):
                skip_reason = "non_restaurant_top_bar_label"
            targets.append(
                SurfaceTarget(
                    surface_id=sid,
                    kind="top_bar",
                    label=f"Top bar: {text}",
                    url=full_url,
                    aria_label=None,
                    href=href,
                    status="skipped" if skip_reason else "pending",
                    skip_reason=skip_reason,
                )
            )

        def _append_named_cuisine(cuisine: str) -> None:
            slug = re.sub(r"[^a-z0-9]+", "_", cuisine.lower()).strip("_")
            if slug in live_by_slug:
                _append_cuisine_target(*live_by_slug[slug])
            else:
                _append_cuisine_target(cuisine, None)

        for mode, arg in self.cuisine_directives:
            if mode == "on-page":
                for text, href in live_top_bar:
                    _append_cuisine_target(text, href)
            elif mode == "all":
                for text, href in live_top_bar:
                    _append_cuisine_target(text, href)
                for cuisine in DOORDASH_CUISINES_BY_COUNT:
                    _append_named_cuisine(cuisine)
            elif mode == "top":
                n = int(arg) if arg is not None else len(DOORDASH_CUISINES_BY_COUNT)
                for cuisine in DOORDASH_CUISINES_BY_COUNT[:n]:
                    _append_named_cuisine(cuisine)
            elif mode == "bottom":
                n = int(arg) if arg is not None else len(DOORDASH_CUISINES_BY_COUNT)
                for cuisine in reversed(DOORDASH_CUISINES_BY_COUNT[-n:]):
                    _append_named_cuisine(cuisine)
            elif mode == "custom" and isinstance(arg, str):
                _append_named_cuisine(arg)

        return targets

    async def _scroll_locator_into_view_human(
        self, page: Any, locator: Any, engine: "MarketplaceBrowseEngine", *, max_wheels: int = 18
    ) -> bool:
        """Scroll /home with native mouse wheel until locator sits inside viewport."""
        for _ in range(max_wheels):
            try:
                box = await locator.bounding_box()
                vp = await page.evaluate("() => ({h: window.innerHeight, w: window.innerWidth})")
            except Exception:
                return False
            if not box:
                return False
            cy = box["y"] + box["height"] / 2.0
            if 80 <= cy <= vp["h"] - 80 and 10 <= box["x"] <= vp["w"] - 10:
                return True
            if cy > vp["h"] - 80:
                dy = min(750, max(220, int(cy - vp["h"] * 0.45)))
                await engine.human_wheel(page, dy)
            elif cy < 80:
                dy = -min(750, max(220, int(vp["h"] * 0.45 - cy)))
                await engine.human_wheel(page, dy)
            else:
                # Off horizontally (e.g. top-bar carousel) — handled by caller
                return False
            await engine.pacer.sleep_seconds(0.45, context="scroll_to_target")
        return False

    async def open_surface(
        self, page: Any, target: SurfaceTarget, engine: "MarketplaceBrowseEngine"
    ) -> bool:
        """Open a surface by clicking its link on /home like a human (with clean URL fallback)."""
        if target.kind == "homepage":
            if "/home" not in page.url:
                await self.return_home(page, engine)
            return True

        # For off-page supplementary cuisines (no live /home chip href), navigate directly cleanly.
        if target.kind == "top_bar" and not target.href:
            engine._current_surface_label = target.surface_id
            await page.goto(target.url, wait_until="domcontentloaded", timeout=60000)
            await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")
            return True

        # Ensure we start on /home so clicking feels like real user browsing
        if "/home" not in page.url:
            await self.return_home(page, engine)
        engine._current_surface_label = target.surface_id

        clicked = False
        try:
            if target.kind == "top_bar" and target.href:
                # Scroll back near top of /home first
                await page.evaluate("() => window.scrollTo(0, 0)")
                await engine.pacer.sleep_seconds(0.6, context="top_reset")
                loc = page.locator(f'a[href="{target.href}"]').first
                if await loc.count() > 0:
                    # If horizontally outside viewport in the top-bar carousel, click the right arrow!
                    for _ in range(8):
                        box = await loc.bounding_box()
                        vp_w = await page.evaluate("() => window.innerWidth")
                        if box and 10 <= box["x"] + box["width"] / 2 <= vp_w - 20 and box["y"] >= 0:
                            await engine.human_click_locator(page, loc)
                            clicked = True
                            break
                        right_btn = page.locator(
                            '[data-testid="DynamicHeightContentCarousel"] button[data-testid*="right-button"], button[aria-label*="Next" i]'
                        ).first
                        if await right_btn.is_visible():
                            await engine.human_click_locator(page, right_btn)
                            await engine.pacer.sleep_seconds(0.6, context="carousel_advance")
                        else:
                            break
            elif target.kind == "see_all":
                loc = None
                if target.aria_label:
                    cand = page.locator(f'a[aria-label="{target.aria_label}"]').first
                    if await cand.count() > 0:
                        loc = cand
                if loc is None and target.href:
                    cand = page.locator(f'a[href="{target.href}"]').first
                    if await cand.count() > 0:
                        loc = cand
                if loc is not None:
                    if await self._scroll_locator_into_view_human(page, loc, engine):
                        await engine.human_click_locator(page, loc)
                        clicked = True
        except Exception:
            clicked = False

        if clicked:
            # Wait briefly for navigation away from /home
            for _ in range(12):
                if "/home" not in page.url:
                    break
                await asyncio.sleep(0.5)
            await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")

        if "/home" in page.url or not clicked:
            # Fallback to direct navigation to the discovered URL (e.g. if carousel order shifted)
            await page.goto(target.url, wait_until="domcontentloaded", timeout=60000)
            await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="nav_settle")

        return True

    async def return_home(self, page: Any, engine: "MarketplaceBrowseEngine") -> None:
        """Click the DoorDash home link/logo like a human, or navigate to /home."""
        prev_label = engine._current_surface_label
        engine._current_surface_label = "homepage"
        try:
            home_link = page.locator('a[href="/home"]').first
            if await home_link.is_visible():
                await engine.human_click_locator(page, home_link)
                for _ in range(12):
                    if "/home" in page.url:
                        break
                    await asyncio.sleep(0.5)
                if "/home" in page.url:
                    await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="return_home")
                    await engine.drain_responses()
                    return
        except Exception:
            pass
        await page.goto(f"{DOORDASH_BASE}/home", wait_until="domcontentloaded", timeout=60000)
        await engine.pacer.sleep_seconds(engine.pacer.sample_nav_settle(), context="return_home")
        await engine.drain_responses()
        _ = prev_label
