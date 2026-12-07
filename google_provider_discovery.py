#!/usr/bin/env python3
"""Discover online ordering providers for Downriver restaurants via Google.

For each randomized restaurant from the OSM directory this drives the running
headed official Camoufox browser through Google's restaurant panel or a
uniquely matched Locations card. It reads the dialog or standalone provider
picker; Locations pickers include both exposed pickup and delivery modes.
Restaurants that run both DoorDash and an identifiable POS ordering
system are collected as candidates for the DoorDash-vs-POS price comparison.

State lives in `provider-discovery-state.jsonl`; the markdown log and its
statistics are regenerated from that file on every write, so the run is
resumable and re-running never double-counts a restaurant.

Usage:
    python3 google_provider_discovery.py               # run until 10 candidates
    python3 google_provider_discovery.py --target 15
    python3 google_provider_discovery.py --limit 5     # at most 5 restaurants
    python3 google_provider_discovery.py --restaurant "Pita To Go"
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import unescape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "external-data/scripts"))
from scrape_network_policy import block_unverified_capture
from menu_browser_interactions import poll_until
from menu_capture_storage import atomic_json, atomic_write
from restaurant_discovery_eligibility import canadian_address
from restaurant_address_matching import address_in_text

CAMOFOX = "http://localhost:9377"
USER_ID = os.environ.get("CAMOFOX_USER_ID", "google-order-provider-sample-20260812")
SESSION_KEY = "default"


def proxy_from_environment() -> dict | None:
    """Return Camofox's nested proxy object when this run is configured for one.

    Discovery runs often attach to an already-proxied headed tab.  That tab can
    disappear during a long run, however, and a replacement tab must not
    silently fall back to the machine's direct network connection.  Keeping
    the proxy details in environment variables avoids persisting credentials in
    this repository while allowing every replacement tab to use the same exit.
    """
    values = {
        "host": os.environ.get("CAMOFOX_PROXY_HOST", ""),
        "port": os.environ.get("CAMOFOX_PROXY_PORT", ""),
        "username": os.environ.get("CAMOFOX_PROXY_USERNAME", ""),
        "password": os.environ.get("CAMOFOX_PROXY_PASSWORD", ""),
    }
    supplied = [name for name, value in values.items() if value]
    if not supplied:
        return None
    if len(supplied) != len(values):
        missing = ", ".join(name for name, value in values.items() if not value)
        raise RuntimeError(f"incomplete CAMOFOX proxy configuration; missing {missing}")
    try:
        values["port"] = int(values["port"])
    except ValueError as exc:
        raise RuntimeError("CAMOFOX_PROXY_PORT must be an integer") from exc
    return values

# One geolocation for the whole run: the median of the directory's coordinates,
# i.e. the middle of the Downriver area. Camofox binds geolocation to the
# profile's canonical context, so varying it per restaurant is rejected as a
# context-override conflict. The city in each query does the per-restaurant
# disambiguation anyway.
REGION_LAT, REGION_LON = 42.246184, -83.227255

ROOT = Path(__file__).resolve().parent
DIRECTORY = ROOT / "external-data" / "derived" / "downriver-restaurants.jsonl"
NOTES_DIR = ROOT / "external-data" / "menu-scraping"
STATE_FILE = NOTES_DIR / "provider-discovery-state.jsonl"
# Every page this fetches is saved here. Re-analysis, bug hunts and
# reclassifications then read from disk instead of hitting Google again —
# re-fetching a page the run already has is both wasteful and the surest way to
# earn a bot check.
SNAPSHOT_DIR = NOTES_DIR / "provider-discovery-snapshots"
DISCOVERY_MD = NOTES_DIR / "google-order-provider-discovery-2026-08-12.md"
CANDIDATES_MD = NOTES_DIR / "doordash-pos-comparison-candidates.md"

# Gap between Google searches, as (low, high, mode). Drawn from a triangular
# distribution with the mode near the low end, so most waits are short but the
# occasional long one keeps the cadence from looking metronomic.
SEARCH_PAUSE_RANGE = (10.0, 60.0, 22.0)
# Shorter settle pause between an action and the dependent read after it.
ACTION_PAUSE_RANGE = (1.2, 3.0)
# Match the REST service's paced typing while appending through /press;
# /type always replaces the field, even after positioning its caret.
APPEND_KEY_PAUSE_RANGE = (0.035, 0.11)
# A local panel's name appears before its address and ordering controls on some
# result pages. Give that second stage one human-scale recheck before deciding
# a same-named panel belongs to the wrong city or lacks ordering.
PANEL_HYDRATION_PAUSE_RANGE = (1.5, 4.5, 2.4)
# How long to wait for a human to clear a bot check before giving up.
BOT_CHECK_POLL_SECONDS = 15
BOT_CHECK_MAX_WAIT_SECONDS = 900

# Marketplace/aggregator platforms. Present on Google's chooser but never a POS.
MARKETPLACE_DOMAINS = {
    "doordash.com": "DoorDash",
    "order.online": "DoorDash",
    "trycaviar.com": "Caviar",
    "ubereats.com": "Uber Eats",
    "postmates.com": "Postmates",
    "grubhub.com": "Grubhub",
    "seamless.com": "Seamless",
    "slicelife.com": "Slice",
    "ezordernow.com": "EzOrderNow",
}

# First-party ordering platforms: the restaurant's own storefront, where it sets
# its own prices. Includes commission-free direct-ordering services (ChowNow,
# Menufy, BeyondMenu) alongside true POS vendors, because for a price comparison
# what matters is whose prices are shown, not whether the vendor sells hardware.
POS_DOMAINS = {
    "owner.com": "Owner",
    "chownow.com": "ChowNow",
    "menufy.com": "Menufy",
    "beyondmenu.com": "BeyondMenu",
    "toasttab.com": "Toast",
    "toastweb.com": "Toast",
    "clover.com": "Clover",
    "order.clover.com": "Clover",
    "squareup.com": "Square",
    "square.site": "Square",
    "e-tab.com": "Priority Commerce",
    "prioritycommerce.com": "Priority Commerce",
    "mealkeyway.com": "MealKeyway",
    "rezku.com": "Rezku",
    "spoton.com": "SpotOn",
    "spotonorder.com": "SpotOn",
    "appfront.ai": "Appfront",
    "appfront.app": "Appfront",
    "popmenu.com": "Popmenu",
    "olo.com": "Olo",
    "revelup.com": "Revel",
    "lightspeedapp.com": "Lightspeed",
    "touchbistro.com": "TouchBistro",
    "hungerrush.com": "HungerRush",
    "hrpos.heartland.us": "Heartland Restaurant",
    # Shift4's restaurant POS and direct online-ordering storefront.
    "skytab.com": "SkyTab",
    "ordering.app": "Ordering.app",
    "togoorder.com": "ToGo Order",
}

# Caviar is DoorDash-owned but a separate consumer marketplace with its own
# store pages, so it is counted as its own provider and does not by itself
# satisfy the "has a DoorDash listing" requirement.
DOORDASH_PLATFORM_DOMAINS = {"doordash.com", "order.online"}
CHOOSER_PROVIDER_NAMES = {re.sub(r'[^a-z0-9]', '', p.lower()): p
                          for p in (*POS_DOMAINS.values(), *MARKETPLACE_DOMAINS.values())}
CHOOSER_PROVIDER_NAMES['onlineorderingbydoordash'] = 'DoorDash'

# Query parameters Google and the marketplaces append for attribution. Dropped
# so a stored link is the stable store URL, not one run's tracking token.
TRACKING_PARAMS = ("rwg_token", "srsltid", "utm_", "_branch", "gclid", "fbclid")

# Phrases that only appear on an actual challenge page. A bare "recaptcha" is
# deliberately absent: "This site is protected by reCAPTCHA" is ordinary footer
# boilerplate on many ordering pages and would strand the run waiting 15 minutes
# for a challenge that was never there.
BOT_CHECK_MARKERS = (
    "unusual traffic",
    "not a robot",
    "verify you are human",
    "our systems have detected",
    "solve the captcha",
)

CLOSED_MARKERS = ("permanently closed", "temporarily closed")

# Yelp appends a CLOSED tag to the business name for permanently closed places.
# The separator renders as a hyphen, dash, or middle dot depending on the page,
# so match any of them rather than assuming one.
YELP_CLOSED_RE = re.compile(r"[-–—·•]\s*CLOSED\b")

RESULT_LABELS = {
    "pickup_chooser": "Pickup chooser",
    "order_online_chooser": "Order online chooser",
    "no_ordering_surface": "No ordering surface",
    "no_chooser": "No Google chooser; organic results only",
    "chooser_did_not_open": "Pickup control; chooser did not open",
    "order_link_followed": "Order online link followed",
    "organic_links_only": "Address-matched organic provider listings",
    "delivery_only": "Delivery-only ordering surface",
    "permanently_closed": "Permanently closed",
    "temporarily_closed": "Temporarily closed",
    "resolution_failed": "Could not resolve restaurant",
}


class BotCheckError(RuntimeError):
    """Raised when Google presents a bot check the operator did not clear."""


class SearchSubmissionError(RuntimeError):
    """The submitted query never reached a Google results page."""


class CamofoxDown(RuntimeError):
    """Raised when the Camofox server is not usable."""


class TabOpenError(RuntimeError):
    """Raised when Camofox fails before it returns a usable worker-tab ID.

    Camofox can create a native Firefox tab and then fail during its initial
    ``page.goto``.  That tab is not registered with the REST server, so the
    caller cannot close it or safely retry by opening another worker tab.
    Treat this as a run-level stop rather than a restaurant-level verdict.
    """


# --------------------------------------------------------------------------
# Camofox REST client
# --------------------------------------------------------------------------

def _request(method: str, path: str, payload: dict | None = None, timeout: int = 120) -> dict:
    url = f"{CAMOFOX}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")[:400]
        raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise CamofoxDown(f"{method} {path} unreachable: {exc.reason}") from exc


def health() -> dict:
    return _request("GET", "/health", timeout=15)


def open_tab(url: str) -> str:
    """Open a tab, setting the region geolocation when the profile allows it.

    A profile created by an earlier run already carries its own context
    overrides, and Camofox rejects a differing set with a 409 rather than
    reconfiguring. Falling back to the profile's existing context is correct
    there: it was created for this same region.
    """
    proxy = proxy_from_environment()
    body = {
        "userId": USER_ID,
        "sessionKey": SESSION_KEY,
        "url": url,
        "locale": "en-US",
        "timezoneId": "America/Detroit",
        "geolocation": {"latitude": REGION_LAT, "longitude": REGION_LON},
    }
    if proxy:
        body["proxy"] = proxy
    try:
        try:
            return _request("POST", "/tabs", body)["tabId"]
        except RuntimeError as exc:
            if "409" not in str(exc):
                raise
        # A profile can reject a new explicit geolocation context after it has
        # been created.  Drop only that override on retry; never drop proxy
        # settings, which would otherwise leak the next request direct.
        plain = {"userId": USER_ID, "sessionKey": SESSION_KEY, "url": url}
        if proxy:
            plain["proxy"] = proxy
        return _request("POST", "/tabs", plain)["tabId"]
    except RuntimeError as exc:
        raise TabOpenError(
            "Camofox could not open a registered worker tab; stopping to avoid orphan tabs"
        ) from exc


def list_tabs() -> list[dict]:
    return _request("GET", f"/tabs?userId={urllib.parse.quote(USER_ID)}").get("tabs", [])


def navigate(tab_id: str, url: str) -> str:
    return _request("POST", f"/tabs/{tab_id}/navigate", {"userId": USER_ID, "url": url})["url"]


def click(tab_id: str, ref: str) -> str:
    return _request("POST", f"/tabs/{tab_id}/click", {"userId": USER_ID, "ref": ref})["url"]


def type_text(tab_id: str, ref: str, text: str) -> None:
    """Type into a snapshot element through Camofox's REST interaction API."""
    _request("POST", f"/tabs/{tab_id}/type",
             {"userId": USER_ID, "ref": ref, "text": text})


def press(tab_id: str, key: str) -> None:
    _request("POST", f"/tabs/{tab_id}/press", {"userId": USER_ID, "key": key})


def close_tab(tab_id: str) -> None:
    # The userId must go in the body; as a query parameter it is rejected.
    _request("DELETE", f"/tabs/{tab_id}", {"userId": USER_ID}, timeout=30)


def snapshot(tab_id: str) -> tuple[str, str]:
    """Return (url, accessibility snapshot text), following any pagination.

    Camofox caps a snapshot at 80k characters / 2000 nodes and hands back the
    rest via `nextOffset`. A page truncated mid-way could hide the ordering
    button and be miscounted as having no ordering surface, so every page of
    the snapshot is pulled and concatenated.
    """
    base = f"/tabs/{tab_id}/snapshot?userId={urllib.parse.quote(USER_ID)}"
    data = _request("GET", base)
    url, text = data.get("url", ""), data.get("snapshot", "")
    pages = 1
    while data.get("hasMore") and data.get("nextOffset") is not None and pages < 10:
        data = _request("GET", f"{base}&offset={urllib.parse.quote(str(data['nextOffset']))}")
        text += data.get("snapshot", "")
        pages += 1
    return url, text


class Tab:
    """One reusable Camofox tab, reopened whenever the server drops it.

    Camofox evicts tabs when a context is recycled and the browser itself can
    be closed between runs, so a tabId is never assumed to survive. Opening a
    tab and navigating an existing one are the same operation to callers, which
    also keeps each page load to exactly one request.
    """

    def __init__(self, tab_id: str | None = None) -> None:
        self.tab_id = tab_id

    def alive(self) -> bool:
        return bool(self.tab_id) and any(t.get("tabId") == self.tab_id for t in list_tabs())

    def current_url(self) -> str:
        """Read transport metadata without evaluating a possibly blocked site."""
        return next((t.get('url', '') for t in list_tabs() if t.get('tabId') == self.tab_id), '')

    def load(self, url: str) -> None:
        if self.alive():
            navigate(self.tab_id, url)
        else:
            self.tab_id = open_tab(url)

    def snapshot(self) -> tuple[str, str]:
        if not self.tab_id:
            raise RuntimeError("snapshot before any page was loaded")
        return snapshot(self.tab_id)

    def click(self, ref: str) -> None:
        if not self.tab_id:
            raise RuntimeError("click before any page was loaded")
        click(self.tab_id, ref)

    def type(self, ref: str, text: str) -> None:
        if not self.tab_id:
            raise RuntimeError("type before any page was loaded")
        type_text(self.tab_id, ref, text)

    def press(self, key: str) -> None:
        if not self.tab_id:
            raise RuntimeError("press before any page was loaded")
        press(self.tab_id, key)

    def close(self) -> None:
        """Release the tab so runs do not leave browser windows behind."""
        if not self.tab_id:
            return
        try:
            close_tab(self.tab_id)
        except (RuntimeError, CamofoxDown) as exc:
            print(f"note: could not close tab {self.tab_id}: {exc}")
        self.tab_id = None


# --------------------------------------------------------------------------
# Snapshot parsing
# --------------------------------------------------------------------------

REF_PATTERN = r'(?:f\d+)?e\d+'
NON_REF_ATTRS = rf'(?: \[(?!{REF_PATTERN}\])[^\]]+\])*'
LINK_RE = re.compile(rf'^(\s*)- link "(.*?)"{NON_REF_ATTRS}(?: \[({REF_PATTERN})\])?(?: \[[^\]]+\])*:?\s*$')
LINK_INLINE_RE = re.compile(rf'^(\s*)- link "(.*?)" \[({REF_PATTERN})\]$')
URL_RE = re.compile(r"^\s*- /url: (.+)$")
BUTTON_RE = re.compile(rf'^\s*- button "(.*?)"{NON_REF_ATTRS} \[({REF_PATTERN})\]', re.MULTILINE)
# Google exposes its main search field as a combobox in normal result snapshots.
# Its accessible label is localized, so rely on the field role and capture the
# current ref rather than matching an English label or using a CSS selector.
SEARCH_BOX_RE = re.compile(
    rf'^\s*- (?:combobox|textbox|searchbox) "[^"]+"[^\n]*?\[({REF_PATTERN})\]',
    re.MULTILINE,
)
# Headings are indented when nested under `main:`/`group:`, so leading
# whitespace has to be allowed or the business panel is missed entirely.
HEADING2_RE = re.compile(r'^\s*- heading "(.*?)" \[level=2\]')
MAP_LINK_RE = re.compile(r'- link "Map of (.+?)\.?"')
MAPS_PLACE_RE = re.compile(r"/maps/place/([^/?\"]+)")
DIALOG_RE = re.compile(rf'^(\s*)- dialog(?: ".*?")?{NON_REF_ATTRS} \[({REF_PATTERN})\](?: \[[^\]]+\])*:')


@dataclass
class Link:
    text: str
    ref: str
    url: str = ""
    indent: int = 0


def parse_links(lines: list[str]) -> list[Link]:
    """Collect every link in the snapshot with its /url child when present."""
    links: list[Link] = []
    for i, line in enumerate(lines):
        m = LINK_RE.match(line) or LINK_INLINE_RE.match(line)
        if not m:
            continue
        indent, text, ref = len(m.group(1)), m.group(2), m.group(3) or ""
        url = ""
        for follow in lines[i + 1: i + 3]:
            um = URL_RE.match(follow)
            if um:
                url = um.group(1).strip()
                break
        links.append(Link(text=text, ref=ref, url=url, indent=indent))
    return links


def dialog_links(snapshot_text: str) -> list[Link]:
    """Links inside the ordering dialog, i.e. the provider chooser entries."""
    lines = snapshot_text.splitlines()
    start = None
    base_indent = 0
    for i, line in enumerate(lines):
        m = DIALOG_RE.match(line)
        if m:
            start, base_indent = i, len(m.group(1))
            break
    if start is None:
        return []
    block: list[str] = []
    for line in lines[start + 1:]:
        if line.strip() and (len(line) - len(line.lstrip())) <= base_indent:
            break
        block.append(line)
    return parse_links(block)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _subtree_end(lines: list[str], start: int) -> int:
    depth = _indent(lines[start])
    return next((i for i in range(start + 1, len(lines))
                 if lines[i].strip() and _indent(lines[i]) <= depth), len(lines))


def is_ordering_viewer(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or '').lower()
    return (parts.scheme in {'http', 'https'}
            and (host == 'google.com' or host.endswith('.google.com'))
            and parts.path.startswith('/searchviewer/'))


def is_google_order_redirect(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    if parts.path != '/goto' or (parts.netloc and not is_google_url(url)):
        return False
    return bool(urllib.parse.parse_qs(parts.query).get('url'))


def ordering_provider_links(url: str, snapshot_text: str) -> list[Link]:
    """The existing dialog, or the scoped provider block on Google's viewer.

    A standalone picker has no dialog role. Never treat arbitrary links on a
    search results page (or an unrelated site's similar heading) as providers.
    """
    links = dialog_links(snapshot_text)
    if links:
        return links
    if not is_ordering_viewer(url) or not re.search(r'heading "Order online"', snapshot_text):
        return []
    lines = snapshot_text.splitlines()
    heading = next((i for i, line in enumerate(lines)
                    if re.search(r'heading "Place order with:"', line)), None)
    if heading is None:
        return []
    # The heading and information button share one wrapper; the provider links
    # are its siblings inside the next enclosing container.
    parent = next((i for i in range(heading - 1, -1, -1)
                   if lines[i].strip() and _indent(lines[i]) < _indent(lines[heading])), None)
    if parent is None:
        return []
    container = next((i for i in range(parent - 1, -1, -1)
                      if lines[i].strip() and _indent(lines[i]) < _indent(lines[parent])), None)
    if container is None:
        return []
    end = _subtree_end(lines, container)
    return [link for link in parse_links(lines[heading + 1:end])
            if is_google_order_redirect(link.url)
            or (link.url.startswith(('https://', 'http://')) and not is_google_url(link.url))]


@dataclass
class LocationCard:
    name: str
    address: str
    phone: str
    snapshot: str
    order: Link | None


def location_cards(snapshot_text: str) -> list[LocationCard]:
    """Read each Locations card with its own sibling Order/Directions links."""
    lines = snapshot_text.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if re.search(r'heading "Locations(?::[^"]*)?"', line)), None)
    if start is None:
        return []
    end = next((i for i in range(start + 1, len(lines))
                if re.search(r'heading .*\[level=[12]\]', lines[i])), len(lines))
    cards = []
    parents = set()
    for i in range(start + 1, end):
        button = BUTTON_RE.match(lines[i])
        if not button:
            continue
        button_end = _subtree_end(lines, i)
        title = re.search(r'heading "([^"]+)" \[level=3\]', '\n'.join(lines[i:button_end]))
        if not title:
            continue
        parent = next((j for j in range(i - 1, start, -1)
                       if lines[j].strip() and _indent(lines[j]) < _indent(lines[i])), None)
        if parent is None or parent in parents:
            continue
        block = '\n'.join(lines[parent:min(_subtree_end(lines, parent), end)])
        if len(re.findall(r'heading "[^"]+" \[level=3\]', block)) != 1:
            continue
        links = parse_links(block.splitlines())
        directions = next((link for link in links if link.text.casefold() == 'directions'), None)
        address = ''
        if directions:
            parts = urllib.parse.urlsplit(urllib.parse.urljoin('https://www.google.com', directions.url))
            if parts.hostname in {'google.com', 'www.google.com'} and parts.path.startswith('/maps/dir//'):
                address = urllib.parse.unquote_plus(parts.path[len('/maps/dir//'):].split('/data=')[0])
        orders = [link for link in links if link.text.casefold() == 'order' and is_ordering_viewer(link.url)]
        phone = re.search(r'(?:\+?1[ .-]*)?\(?\d{3}\)?[ .-]*\d{3}[ .-]*\d{4}', button.group(1))
        cards.append(LocationCard(title.group(1), address, phone.group(0) if phone else '', block,
                                  orders[0] if len(orders) == 1 else None))
        parents.add(parent)
    return cards


def _street_tokens(value: str) -> list[str]:
    aliases = {'road': 'rd', 'street': 'st', 'avenue': 'ave', 'drive': 'dr',
               'boulevard': 'blvd', 'highway': 'hwy', 'lane': 'ln', 'court': 'ct',
               'parkway': 'pkwy', 'circle': 'cir', 'place': 'pl', 'terrace': 'ter',
               'trail': 'trl', 'north': 'n', 'south': 's', 'east': 'e', 'west': 'w'}
    return [aliases.get(token, token) for token in re.findall(r'[a-z0-9]+', value.casefold())]


def _phone_digits(value: str) -> str:
    digits = re.sub(r'\D', '', value)
    return digits[1:] if len(digits) == 11 and digits.startswith('1') else digits


def matching_location(entry: dict, snapshot_text: str) -> LocationCard | None:
    """Require a unique name+city+street match, or phone when address is absent.

    Matching only brand/city is unsafe when a Locations section contains more
    than one branch. A phone cannot override a contradictory street address.
    """
    matches = []
    city = entry.get('city', '')
    if not city:
        return None
    city_re = re.compile(rf'\b{re.escape(city)}\s*,\s*[A-Z]{{2}}\b', re.I)
    street = _street_tokens(entry.get('street', ''))
    for card in location_cards(snapshot_text):
        if not name_matches(entry['name'], card.name):
            continue
        if not city_re.search(card.address or card.snapshot):
            continue
        if card.address and street:
            address = _street_tokens(card.address)
            if not street[0][0].isdigit() or not any(address[i:i + len(street)] == street
                                                    for i in range(len(address) - len(street) + 1)):
                continue
        else:
            phone = _phone_digits(entry.get('phone', ''))
            if len(phone) != 10 or phone != _phone_digits(card.phone):
                continue
        matches.append(card)
    return matches[0] if len(matches) == 1 else None


def find_buttons(snapshot_text: str) -> list[tuple[str, str]]:
    return BUTTON_RE.findall(snapshot_text)


def find_search_box(snapshot_text: str) -> str | None:
    match = SEARCH_BOX_RE.search(snapshot_text)
    return match.group(1) if match else None


def find_button(snapshot_text: str, label: str) -> str | None:
    """Return the current snapshot ref for an exactly labelled button."""
    target = label.casefold()
    return next((ref for text, ref in find_buttons(snapshot_text)
                 if text.casefold() == target), None)


def panel_headings(snapshot_text: str) -> list[str]:
    """Every level-2 heading on the result page.

    Google puts a location-context heading ("Dearborn, MI") ahead of the
    business panel on some results, so the business name is not reliably the
    first heading — every heading has to be considered.
    """
    return [m.group(1) for line in snapshot_text.splitlines()
            if (m := HEADING2_RE.match(line))]


def panel_identities(snapshot_text: str) -> list[str]:
    """Every name the result page gives for the business its panel describes.

    Google's markup for the panel is inconsistent — some results carry no
    level-2 heading at all — so the panel's map link and its Maps place URL are
    used alongside the headings. The map link is the most dependable of the
    three because it is generated from the place record itself.
    """
    names = panel_headings(snapshot_text)
    names += MAP_LINK_RE.findall(snapshot_text)
    names += [urllib.parse.unquote_plus(m) for m in MAPS_PLACE_RE.findall(snapshot_text)]
    return names


def resolved_panel_name(name: str, snapshot_text: str) -> str:
    """The name the panel gives for our restaurant, if the page resolved to it."""
    for candidate in panel_identities(snapshot_text):
        if name_matches(name, candidate):
            return candidate
    return ""


def domain_of(url: str) -> str:
    host = urllib.parse.urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def is_google_url(url: str) -> bool:
    """Return whether ``url`` belongs to Google, not merely has a search box."""
    host = domain_of(url)
    return host == "google.com" or host.endswith(".google.com") or host.startswith("google.")


def match_domain(url: str, table: dict[str, str]) -> str | None:
    host = domain_of(url)
    for domain, platform in table.items():
        if host == domain or host.endswith("." + domain):
            return platform
    return None


def is_doordash_platform(url: str) -> bool:
    host = domain_of(url)
    return any(host == d or host.endswith("." + d) for d in DOORDASH_PLATFORM_DOMAINS)


def canonical_url(url: str) -> str:
    """Drop attribution parameters so a stored link stays stable across runs."""
    parts = urllib.parse.urlsplit(url)
    kept = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if not any(k.lower().startswith(p) for p in TRACKING_PARAMS)]
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(kept), "")
    )


def canonical_platform(url: str, text: str) -> str:
    """The platform behind a chooser entry, for counting.

    Google lists one platform under several labels ("DoorDash" and "Online
    Ordering by DoorDash"; "Toast Online Ordering" and "Toast Local"), and the
    same platform can appear on different subdomains. Resolving to the platform
    is what makes the per-provider statistics count each one once.
    """
    if is_google_order_redirect(url):
        label = clean_provider_name(text)
        domain = re.fullmatch(r'([\w.-]+\.[a-z]{2,})(?:\s+business website)?', label, re.I)
        if domain:
            host = domain[1].lower()
            return match_domain('https://'+host, POS_DOMAINS) or match_domain('https://'+host, MARKETPLACE_DOMAINS) or host
        return CHOOSER_PROVIDER_NAMES.get(re.sub(r'[^a-z0-9]', '', label.lower()), label)
    return (match_domain(url, POS_DOMAINS)
            or match_domain(url, MARKETPLACE_DOMAINS)
            or clean_provider_name(text))


PROVIDER_SUFFIX_RE = re.compile(
    r"\s*(No fee|Fees? (?:may )?apply|Service fees?\b|Delivery fees?\b|Ready in .*|"
    r"Preferred by business|Free delivery|Delivers in .*|\$[\d.]+ delivery fee).*$",
    re.IGNORECASE,
)


def clean_provider_name(text: str) -> str:
    name = PROVIDER_SUFFIX_RE.sub("", text).strip(" ·-–—")
    return name or text.strip()


# --------------------------------------------------------------------------
# Page-state detection
# --------------------------------------------------------------------------

def is_bot_check(url: str, snapshot_text: str) -> bool:
    if "/sorry/" in url or "consent.google.com" in url:
        return True
    low = snapshot_text.lower()
    return any(marker in low for marker in BOT_CHECK_MARKERS)


def is_yelp_link(link: Link) -> bool:
    host = domain_of(link.url)
    return host == 'yelp.com' or host.endswith('.yelp.com') or bool(re.search(r'\bYelp\b', link.text))


def yelp_closed_title(snapshot_text: str, name: str) -> str | None:
    """Require a Yelp business-result title, not a generic CLOSED label."""
    for link in parse_links(snapshot_text.splitlines()):
        marker = YELP_CLOSED_RE.search(link.text)
        if is_yelp_link(link) and marker and name_matches(name, link.text[:marker.start()]):
            return link.text
    return None


def organic_snippet(lines: list[str]) -> str:
    nodes = (re.match(r'^\s*- (?:text|emphasis|generic)(?: \[[^\]]+\])?:\s*(.*)$', line)
             for line in lines)
    return ' '.join(node[1].strip('"') for node in nodes if node and node[1])


def organic_result_content(lines: list[str], index: int, link: Link):
    """Read the title and snippet attached to one search result."""
    block = []
    for neighbor in lines[index + 1:index + 30]:
        # A separately wrapped snippet can be one level shallower than its link.
        if neighbor.strip() and (_indent(neighbor) < link.indent - 2
                                 or neighbor.lstrip().startswith('- listitem')
                                 or LINK_RE.match(neighbor) or LINK_INLINE_RE.match(neighbor)):
            break
        block.append(neighbor)
    if not any('button "About this result"' in line for line in block):
        return None
    title = link.text
    for neighbor in block:
        if _indent(neighbor) <= link.indent:
            break
        if heading := re.match(r'^\s*- heading "(.*?)" \[level=3\]', neighbor):
            title = heading[1]
            break
    return title, organic_snippet(block), block


def address_matched_yelp_closure(entry: dict, snapshot_text: str) -> str | None:
    """Find an explicit Yelp closure whose own search result identifies this location."""
    apostrophes = str.maketrans('', '', "'’")
    name = _street_tokens(entry['name'].translate(apostrophes))
    street = _street_tokens(entry.get('street', ''))
    city = _street_tokens(entry.get('city', ''))
    if not name or not street or not street[0].isdigit() or not city:
        return None
    address = ' '.join(street + city)
    lines = snapshot_text.splitlines()
    for index, line in enumerate(lines):
        if not (LINK_RE.match(line) or LINK_INLINE_RE.match(line)):
            continue
        link = parse_links(lines[index:index + 3])[0]
        if _street_tokens(link.text.translate(apostrophes))[:len(name)] != name:
            continue
        result = organic_result_content(lines, index, link)
        if result is None:
            continue
        title, snippet, block = result
        if not is_yelp_link(link) and not any(re.fullmatch(
                r'\s*- generic(?: \[[^\]]+\])?:\s*"?Yelp"?\s*', neighbor, re.I) for neighbor in block):
            continue
        if not any(f' {address} ' in f' {" ".join(_street_tokens(text))} ' for text in (title, snippet)):
            continue
        control = next(i for i, line in enumerate(block) if 'button "About this result"' in line)
        description = organic_snippet(block[control + 1:])
        closed_location = re.match(r'^CLOSED in ([^,]+), Yelpers report this location has closed\b\.?', description)
        if (closed_location and _street_tokens(closed_location[1]) == city
                and _street_tokens(title.translate(apostrophes))[:len(name)] == name):
            return closed_location[0]
        for text in (title, description):
            marker = YELP_CLOSED_RE.search(text)
            if not marker or _street_tokens(text[:marker.start()].translate(apostrophes)) != name:
                continue
            tail = text[marker.end():].lstrip()
            if not tail or tail[0] in '-–—·•,.' or _street_tokens(tail)[:len(street)] == street:
                return title if text == title else text[:marker.end()]
    return None


def record_from_yelp_closure(entry: dict, title: str) -> Record:
    return Record(name=entry['name'], city=entry['city'], result='permanently_closed',
                  osm_id=entry['id'], checked_at=now(), note=f'Address-matched Yelp search result: {title}')


def google_overview_closure(entry: dict, snapshot: str) -> Record | None:
    """Read a direct closure statement for the requested branch in AI Overview."""
    name = ' '.join(_street_tokens(entry['name'].replace("'", '').replace('’', '')))
    city = ' '.join(_street_tokens(entry.get('city', '')))
    street = ' '.join(_street_tokens(entry.get('street', '').replace('#', ' unit ')))
    if not name or not city or not street or not street.split()[0].isdigit():
        return None
    state_zip = r'(?: (?:mi|michigan)(?: \d{5}(?: \d{4})?)?)?'
    # Some directory rows already include the city and state in the street field.
    street = re.sub(rf' {re.escape(city)}{state_zip}(?: us| united states)?$', '', street)
    location = rf'at {re.escape(street)}(?: in)? {re.escape(city)}{state_zip}'
    status = (r'(?:(?:is|has been) (?:now )?(?:(permanently|temporarily) )?closed'
              r'|has closed|is no longer operating)')
    closure = re.compile(
        rf'(?:the )?{re.escape(name)}(?: location)? '
        rf'(?:{location} {status}|is no longer operating {location})'
    )

    lines = snapshot.splitlines()
    for i, line in enumerate(lines):
        heading = re.match(r'^\s*- heading(?: "(AI Overview)")? \[level=2\]', line)
        if not heading:
            continue
        start = _subtree_end(lines, i)
        if not heading[1] and not any(re.match(r'^\s*- strong(?: \[[^\]]+\])?: AI Overview$', child)
                                     for child in lines[i + 1:start]):
            continue
        parent = next((j for j in range(i - 1, -1, -1)
                       if lines[j].strip() and _indent(lines[j]) < _indent(line)), None)
        end = _subtree_end(lines, parent) if parent is not None else len(lines)
        prose = []
        for child in lines[start:end]:
            if re.match(r'^\s*- heading .*\[level=2\]', child):
                break
            if part := re.match(r'^\s*- (?:text|strong|emphasis|generic)(?: \[[^\]]+\])?:\s*(\S.*)$', child):
                value = part[1].strip('"')
                if value not in {'[Highlight start]', '[Highlight end]'}:
                    prose.append(value)
            elif label := re.match(r'^\s*- (?:button|link) "([^"]+)"', child):
                prose.append(label[1])
            elif not re.match(r'^\s*- (?:mark|strong|emphasis)\b', child):
                # Keep neighboring paragraphs, cards, and headings separate.
                prose.append('\n')

        text = re.sub(r' +([.,!?;])', r'\1', ' '.join(prose))
        for statement in re.split(r'(?<=[.!?;])\s+|\n', text):
            statement = statement.strip()
            if not statement.endswith('.'):
                continue
            words = ' '.join(_street_tokens(statement.replace("'", '').replace('’', '')))
            match = closure.fullmatch(words)
            if match and address_in_text(entry['street'], entry['city'], statement):
                result = 'temporarily_closed' if match[1] == 'temporarily' else 'permanently_closed'
                return Record(name=entry['name'], city=entry['city'], result=result, osm_id=entry['id'],
                              checked_at=now(), note=f'Address-matched Google AI Overview: {statement}')
    return None


def panel_closure_with_omitted_direction(entry: dict, snapshot: str) -> tuple[str, str] | None:
    """Match a Google closure panel with a directional omitted from its address."""
    street = _street_tokens(entry.get('street', '').replace('#', ' unit '))
    city = _street_tokens(entry.get('city', ''))
    if len(street) < 3 or not street[0].isdigit() or street[1] not in {'n', 's', 'e', 'w'} or not city:
        return None
    if location_cards(snapshot):
        return None
    lines = snapshot.splitlines()
    headings = [(i, match[1]) for i, line in enumerate(lines) if (match := HEADING2_RE.match(line))]
    apostrophes = str.maketrans('', '', "'’")
    target_name = _street_tokens(entry['name'].translate(apostrophes))
    if len(target_name) < 2:
        return None
    omission = street[:1] + street[2:] + city + ['mi']
    for (start, panel_name), (end, _) in zip(headings, headings[1:] + [(len(lines), '')]):
        panel_words = _street_tokens(panel_name.translate(apostrophes))
        if panel_words[:len(target_name)] != target_name:
            continue
        panel = '\n'.join(lines[start:end])
        statuses = {label.casefold() for label, _ in find_buttons(panel)} & set(CLOSED_MARKERS)
        addresses = panel_street_addresses(panel)
        if len(statuses) != 1 or len(addresses) != 1 or _street_tokens(addresses[0])[:len(omission)] != omission:
            continue
        full_address = ' '.join(street + city)
        for i, line in enumerate(lines):
            if not (LINK_RE.match(line) or LINK_INLINE_RE.match(line)):
                continue
            link = parse_links(lines[i:i + 3])[0]
            if not link.url or link.url.startswith('/search?'):
                continue
            link_words = _street_tokens(link.text.translate(apostrophes))
            if link_words[:len(panel_words)] != panel_words:
                continue
            result = organic_result_content(lines, i, link)
            if result is None:
                continue
            title, snippet, _ = result
            if any(f' {full_address} ' in f' {" ".join(_street_tokens(text))} ' for text in (title, snippet)):
                return statuses.pop().replace(' ', '_'), title
    return None


def record_from_directional_closure(entry: dict, result: str, title: str) -> Record:
    return Record(name=entry['name'], city=entry['city'], result=result,
                  osm_id=entry['id'], checked_at=now(),
                  note=f'Google panel closure; full street address corroborated by: {title}')


def closure_status(snapshot_text: str, name: str) -> str | None:
    """Return Google's explicit closure status, never infer it from a question.

    A closed business cannot supply a useful current ordering-provider result,
    but temporary and permanent closures carry very different meaning in the
    directory.  Keep them distinct in the saved state.
    """
    # Explicit Google status controls take precedence over ordering controls.
    for label, _ in find_buttons(snapshot_text):
        if label.casefold() in CLOSED_MARKERS:
            return label.casefold().replace(' ', '_')
    # Do not let organic/social closure text override an exposed order flow.
    if find_order_button(snapshot_text):
        return None
    # Standalone status text is distinct from prose, questions and reviews.
    for line in snapshot_text.splitlines():
        marker = re.match(r'^\s*- (?:text|generic(?: \[[^\]]+\])?):\s*"?(temporarily|permanently) closed"?\s*$', line, re.I)
        if marker:
            return marker.group(1).lower() + '_closed'
    if yelp_closed_title(snapshot_text, name):
        return 'permanently_closed'
    return None


def autocorrect_link(snapshot_text: str) -> Link | None:
    """Google's "Search instead for <original>" escape hatch, when shown."""
    lines = snapshot_text.splitlines()
    for i, line in enumerate(lines):
        if "Search instead for" in line or "Showing results for" in line:
            for follow in lines[i: i + 8]:
                m = LINK_RE.match(follow) or LINK_INLINE_RE.match(follow)
                if m:
                    ref = m.group(3) or ""
                    url = ""
                    idx = lines.index(follow)
                    for nxt in lines[idx + 1: idx + 3]:
                        um = URL_RE.match(nxt)
                        if um:
                            url = um.group(1).strip()
                            break
                    return Link(text=m.group(2), ref=ref, url=url)
    return None


def normalize(text: str) -> set[str]:
    return {w for w in re.sub(r"[^a-z0-9 ]", " ", text.lower()).split() if len(w) > 2}


def name_matches(expected: str, found: str) -> bool:
    if not found:
        return False
    a, b = normalize(expected), normalize(found)
    if not a or not b:
        return False
    overlap = len(a & b) / min(len(a), len(b))
    return overlap >= 0.5


STREET_SUFFIXES = {
    "rd", "road", "st", "street", "ave", "avenue", "blvd", "boulevard", "dr", "drive", "ln", "lane",
    "hwy", "highway", "pkwy", "parkway", "ct", "court", "cir", "circle", "pl", "place", "way",
    "ter", "terrace", "trl", "trail", "sq", "square", "fwy", "freeway", "mile",
}
UNIT_PREFIXES = {"ste", "suite", "unit", "apt", "#", "bldg"}


# Cities seen in the OSM directory, filled in by load_directory(). Used to
# recognise a city name in an address that has no street-type token to split on.
KNOWN_CITIES: set[str] = set()


def result_city(snapshot_text: str) -> str:
    """Pull the city out of the panel's address line when Google shows one.

    Google renders the address as one run of text ("986 Southfield Rd Lincoln
    Park, MI 48146"), so the city is whatever follows the last street-type
    token, minus any suite designation. Streets without a type token ("900
    Biddle Wyandotte") only resolve against the directory's known cities.

    A Google local panel often omits the ZIP code, so ``City, MI`` is already
    sufficient address evidence. Requiring a ZIP made a correctly resolved
    panel look unresolved merely because it had no ordering controls.
    """
    labelled_addresses = panel_street_addresses(snapshot_text)
    address_text = '\n'.join(labelled_addresses) if labelled_addresses else snapshot_text
    m = re.search(r"([A-Za-z0-9 .'#-]+),?\s*MI(?:\s+\d{5}(?:-\d{4})?)?\b", address_text)
    if not m:
        return ""
    tokens = m.group(1).split()
    last_suffix = max((i for i, t in enumerate(tokens)
                       if t.lower().strip(".") in STREET_SUFFIXES), default=-1)
    tokens = tokens[last_suffix + 1:]
    while tokens and (tokens[0].lower().strip(".#") in UNIT_PREFIXES or tokens[0].lstrip("#").isdigit()):
        tokens.pop(0)

    # Prefer the longest known city this tail ends with, so a street name left
    # in front of the city gets dropped.
    for size in range(min(3, len(tokens)), 0, -1):
        candidate = " ".join(tokens[-size:])
        if candidate.lower() in KNOWN_CITIES:
            return candidate
    return " ".join(tokens).strip()


def panel_address_matches_city(snapshot_text: str, expected_city: str) -> bool:
    """Whether a resolved local panel supplies the expected Michigan city.

    Prefer an explicitly labelled Address/Directions row when it is present.
    Google uses several accessibility layouts, though, including an unlabelled
    one-line address; in that case ``result_city`` is the compatible fallback.
    This check intentionally has nothing to do with an ordering button.
    """
    if not expected_city:
        return False
    # Google and Overture use both forms for this same local municipality.
    # Do not remove Township generically: some Michigan cities and townships
    # are distinct places that happen to share the same base name.
    variants = [expected_city]
    if expected_city.casefold() in {'grosse ile', 'grosse ile township'}:
        variants = ['Grosse Ile', 'Grosse Ile Township']
    city_re = re.compile(
        rf"(?<![A-Za-z])(?:{'|'.join(re.escape(city) for city in variants)})(?![A-Za-z])\s*,?\s*MI\b",
        re.IGNORECASE,
    )
    labelled_addresses = panel_street_addresses(snapshot_text)
    if labelled_addresses:
        return any(city_re.search(address) for address in labelled_addresses)
    address_rows = [line for line in snapshot_text.splitlines()
                    if re.search(r"\b(?:address|directions)\b", line, re.IGNORECASE)]
    if any(city_re.search(line) for line in address_rows):
        return True
    return result_city(snapshot_text).casefold() in {city.casefold() for city in variants}


# --------------------------------------------------------------------------
# State + reporting
# --------------------------------------------------------------------------

@dataclass
class Record:
    name: str
    city: str
    result: str
    # `providers` keeps Google's own labels for the human-readable log;
    # `platforms` is the deduplicated canonical set used for statistics.  Both
    # include every valid link Google exposes in its ordering picker, including
    # a restaurant's own ``Business website`` entry.
    providers: list[str] = field(default_factory=list)
    platforms: list[str] = field(default_factory=list)
    pos: str | None = None
    # True when the POS vendor is recognised by name (Toast, SpotOn, …) rather
    # than only known as the business's preferred ordering domain.
    pos_identified: bool = False
    doordash: bool = False
    note: str = ""
    doordash_url: str = ""
    pos_url: str = ""
    osm_id: str = ""
    checked_at: str = ""
    source: str = ""
    source_id: str = ""
    source_release: str = ""

    def qualifies(self) -> bool:
        """DoorDash plus the restaurant's own ordering page, which is what a
        price comparison needs. Naming the POS vendor is not required."""
        return self.doordash and bool(self.pos)

    def to_json(self) -> dict:
        d = self.__dict__.copy()
        # Keep historical OSM records byte-for-field compatible. External
        # source identifiers must never be stored as invented OSM IDs.
        for key in ('source', 'source_id', 'source_release'):
            if not d[key]:
                d.pop(key)
        return d


def load_state() -> list[Record]:
    if not STATE_FILE.exists():
        return []
    records = []
    for line in STATE_FILE.read_text().splitlines():
        if line.strip():
            records.append(Record(**json.loads(line)))
    return records


def save_state(records: list[Record]) -> None:
    STATE_FILE.write_text("".join(json.dumps(r.to_json()) + "\n" for r in records))


def location_key(name: str, city: str) -> tuple[str, str]:
    """Identity of one restaurant location.

    Keyed on city as well as name because independents run several locations
    (two Wing Fellas, three Toarmina's), and each is a separate business whose
    ordering setup can differ — one can be closed while another is trading.
    """
    return restaurant_name_key(name), city.strip().lower()


def restaurant_name_key(name: str) -> str:
    """Exact-name identity used to avoid repeating an already-checked chain."""
    return name.strip().casefold()


def only_open_tab_id() -> str:
    """Return the sole API-visible tab when an operator asks us to adopt it."""
    tabs = list_tabs()
    tab_ids = [str(tab["tabId"]) for tab in tabs if tab.get("tabId")]
    if len(tab_ids) != 1:
        raise RuntimeError(
            f"--attach-existing-tab requires exactly one API-visible tab for {USER_ID!r}; found {len(tab_ids)}"
        )
    return tab_ids[0]


def record_result(records: list[Record], record: Record) -> list[Record]:
    """Add a finding, replacing any earlier one for the same location.

    Re-investigating a location (via --restaurant, or after fixing a parse
    bug) must correct its row rather than add a second one, or the statistics
    double-count it.
    """
    replaced = False
    key = location_key(record.name, record.city)
    for i, existing in enumerate(records):
        if location_key(existing.name, existing.city) == key:
            records[i] = record
            replaced = True
            break
    if not replaced:
        records.append(record)
    save_state(records)
    return records


def compute_stats(records: list[Record]) -> dict:
    """Provider shares over the restaurants those shares can describe.

    Businesses Google marks closed (temporarily or permanently) cannot supply a
    useful current provider result, and unresolved businesses are unknown rather
    than negative. All three are reported separately rather than diluting every
    percentage.
    """
    permanently_closed = [r for r in records if r.result == "permanently_closed"]
    temporarily_closed = [r for r in records if r.result == "temporarily_closed"]
    unresolved = [r for r in records if r.result == "resolution_failed"]
    surveyed = [r for r in records if r.result not in {
        "permanently_closed", "temporarily_closed", "resolution_failed"
    }]

    # "No Google chooser" is not the same as "no online ordering": several
    # restaurants order through their own site or a marketplace that the chooser
    # never lists. Split on whether any ordering was actually found.
    no_ordering = [r for r in surveyed if not r.platforms and not r.pos]
    off_chooser = [r for r in surveyed
                   if r.result in {"no_ordering_surface", "no_chooser"} and (r.platforms or r.pos)]
    no_surface = no_ordering
    with_surface = [r for r in surveyed if r.platforms or r.pos]
    doordash = [r for r in surveyed if r.doordash]
    with_pos = [r for r in surveyed if r.pos]
    both = [r for r in surveyed if r.qualifies()]
    counts: dict[str, int] = {}
    for r in surveyed:
        for p in set(r.platforms):
            counts[p] = counts.get(p, 0) + 1
    return {
        "total": len(surveyed),
        "checked": len(records),
        "permanently_closed": permanently_closed,
        "temporarily_closed": temporarily_closed,
        "unresolved": unresolved,
        "no_surface": no_surface,
        "with_surface": with_surface,
        "off_chooser": off_chooser,
        "doordash": doordash,
        "with_pos": with_pos,
        "both": both,
        "provider_counts": counts,
    }


def pct(n: int, d: int) -> str:
    return f"{round(100 * n / d)}%" if d else "n/a"


def escape_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def write_discovery_md(records: list[Record]) -> None:
    s = compute_stats(records)
    lines = [
        "# Google ordering-provider discovery — 2026-08-12",
        "",
        ("Scope: historical OSM directory investigations plus separately screened Overture candidates; external source IDs are preserved in state."
         if any(r.source == 'overture' for r in records) else
         "Scope: randomized restaurants from `external-data/derived/downriver-restaurants.jsonl`."),
        "Primary discovery source: Google results and linked Google Maps place pages.",
        "Rows explicitly note first-party/Bing fallback when Google is unavailable; that is not evidence a Google chooser is absent.",
        "This is provider discovery only; no structured menus or price captures are produced.",
        "",
        "Generated by `google_provider_discovery.py` from `provider-discovery-state.jsonl`.",
        "Edit that state file rather than this table; this file is rewritten on every run.",
        "",
        "| Restaurant | City | Google ordering result | Providers observed | Notes |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in records:
        providers = ", ".join(r.providers) if r.providers else "—"
        lines.append(
            f"| {escape_cell(r.name)} | {escape_cell(r.city or '—')} | "
            f"{RESULT_LABELS.get(r.result, r.result)} | {escape_cell(providers)} | {escape_cell(r.note)} |"
        )
    lines += [
        "",
        "## Counting rules",
        "",
        "- The denominator is every resolved directory restaurant investigated, including no-ordering cases.",
        "- Count every provider shown for a restaurant independently. A restaurant can contribute to several "
        "provider totals.",
        "- Keep `no Google ordering surface` as its own category; do not treat it as absence of a specific provider.",
        "- Count a POS only when Google or the restaurant's first-party ordering evidence identifies it. Do not "
        "label a generic direct link as Toast, Clover, Square, etc.",
        "",
        "## Statistics",
        "",
        f"Denominator is the {s['total']} open, resolved restaurants. Of the "
        f"{s['checked']} checked, {len(s['permanently_closed'])} were permanently closed, "
        f"{len(s['temporarily_closed'])} were temporarily closed, and "
        f"{len(s['unresolved'])} could not be resolved; all are excluded from the shares "
        "below rather than counted as restaurants without ordering.",
        "",
        f"- Surveyed (open and resolved): {s['total']}",
        f"- Permanently closed, excluded: {len(s['permanently_closed'])}",
        f"- Temporarily closed, excluded: {len(s['temporarily_closed'])}",
        f"- Unresolved, excluded: {len(s['unresolved'])}",
        f"- No online ordering found anywhere: {len(s['no_surface'])} — "
        f"{pct(len(s['no_surface']), s['total'])}",
        f"- Has online ordering: {len(s['with_surface'])} — {pct(len(s['with_surface']), s['total'])}",
        f"  - of which ordering exists but Google shows no chooser: {len(s['off_chooser'])} "
        f"(found via organic results or the restaurant's own site)",
        f"- DoorDash present (order.online and doordash.com count once): {len(s['doordash'])} — "
        f"{pct(len(s['doordash']), s['total'])} of investigated, "
        f"{pct(len(s['doordash']), len(s['with_surface']))} of those with an ordering surface",
        f"- First-party ordering channel (a named POS when available): {len(s['with_pos'])} — "
        f"{pct(len(s['with_pos']), s['total'])}",
        f"- Both DoorDash + identified POS (comparison candidates): {len(s['both'])}",
        "",
        "### Provider frequency",
        "",
        "| Provider | Restaurants | Share of investigated |",
        "| --- | --- | --- |",
    ]
    for provider, count in sorted(s["provider_counts"].items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"| {escape_cell(provider)} | {count} | {pct(count, s['total'])} |")
    lines.append("")
    DISCOVERY_MD.write_text("\n".join(lines))


def write_candidates_md(records: list[Record], target: int) -> None:
    qualifying = [r for r in records if r.qualifies()]
    lines = [
        "# DoorDash vs. POS price-comparison candidates",
        "",
        "Restaurants confirmed to run both DoorDash and a first-party ordering channel",
        "shown in Google's ordering picker, discovered via `google-order-provider-discovery-2026-08-12.md`.",
        f"Goal: {target} restaurants. This is the input list for the menu/price scrape — DoorDash",
        "listing price vs. the restaurant's own direct-ordering price, for the same items.",
        "",
        "Generated by `google_provider_discovery.py`; do not hand-edit.",
        "",
        "| Restaurant | City | DoorDash link | POS | POS ordering link |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in qualifying:
        dd = r.doordash_url or "(see discovery notes)"
        pos_url = r.pos_url or "(see discovery notes)"
        pos = r.pos or ""
        if r.pos and not r.pos_identified:
            pos += " (vendor unnamed)"
        lines.append(
            f"| {escape_cell(r.name)} | {escape_cell(r.city or '—')} | {dd} | "
            f"{escape_cell(pos)} | {pos_url} |"
        )
    lines += [
        "",
        "## Status",
        "",
        f"{len(qualifying)} of {target} found.",
    ]
    if len(qualifying) < target:
        lines.append("Run `python3 google_provider_discovery.py` to continue randomized discovery.")
    lines.append("")
    CANDIDATES_MD.write_text("\n".join(lines))


# --------------------------------------------------------------------------
# Directory
# --------------------------------------------------------------------------

def load_directory() -> list[dict]:
    entries = []
    for line in DIRECTORY.read_text().splitlines():
        if not line.strip():
            continue
        d = json.loads(line)
        tags = d.get("tags", {})
        if canadian_address(country=tags.get('addr:country'), region=tags.get('addr:state'),
                            province=tags.get('addr:province'), city=tags.get('addr:city'),
                            postcode=tags.get('addr:postcode')):
            continue
        name = tags.get("name")
        if not name:
            continue
        centroid = d.get("centroid") or {}
        lat = d.get("lat") or centroid.get("lat")
        lon = d.get("lon") or centroid.get("lon")
        if lat is None or lon is None:
            continue
        city = tags.get("addr:city", "")
        if city:
            KNOWN_CITIES.add(city.lower())
        street = " ".join(p for p in (tags.get("addr:housenumber"), tags.get("addr:street")) if p)
        entries.append({
            "id": str(d.get("id", "")),
            "name": name,
            "city": city,
            "street": street,
            "phone": tags.get("phone") or tags.get("contact:phone") or "",
            # OSM tags national/regional chains with a brand, which is a far more
            # reliable marker than counting repeated names.
            "brand": tags.get("brand") or tags.get("brand:wikidata") or "",
            "lat": float(lat),
            "lon": float(lon),
        })
    mark_chains(entries)
    return entries


def mark_chains(entries: list[dict]) -> None:
    """Flag names that occur at more than one address in the directory.

    A chain name plus a city can still match several locations, so those
    searches need the street address to land on the right business panel.
    """
    counts: dict[str, int] = {}
    for e in entries:
        counts[e["name"].lower()] = counts.get(e["name"].lower(), 0) + 1
    for e in entries:
        e["chain"] = counts[e["name"].lower()] > 1


# --------------------------------------------------------------------------
# Pacing
# --------------------------------------------------------------------------

def pause(range_: tuple[float, ...], why: str) -> None:
    """Sleep a randomized interval; a 3-tuple skews toward its mode."""
    seconds = random.triangular(*range_) if len(range_) == 3 else random.uniform(*range_)
    print(f"  … pausing {seconds:.0f}s ({why})")
    time.sleep(seconds)


def wait_out_bot_check(tab: "Tab") -> None:
    """Hand a headed challenge page to the operator without touching it."""
    print("\n" + "!" * 70)
    print("BOT CHECK detected. Automation is stopped; solve it in the headed Camofox window.")
    print("Rerun only after the operator explicitly confirms it is cleared.")
    print("!" * 70 + "\n")
    raise BotCheckError("Google bot check requires manual resolution")


# --------------------------------------------------------------------------
# Per-restaurant flow
# --------------------------------------------------------------------------

def google_query(entry: dict, quoted: bool = False, with_street: bool = False,
                 with_city: bool = False) -> str:
    """Build a name-first query, adding location only to disambiguate a mismatch."""
    name = f'"{entry["name"]}"' if quoted else entry["name"]
    street = entry.get("street", "") if with_street else ""
    location = (entry.get("city", ""), "MI") if with_city else ()
    return " ".join(p for p in (name, street, *location) if p)


def snapshot_path(name: str, city: str, kind: str) -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", f"{name} {city}".lower()).strip("-")
    return SNAPSHOT_DIR / f"{slug}.{kind}.txt"


def save_snapshot(name: str, city: str, kind: str, url: str, snap: str) -> None:
    """Keep the page so it can be re-read without fetching it again."""
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    path = snapshot_path(name, city, kind)
    atomic_write(path, f"# url: {url}\n# saved: {now()}\n{snap}".encode())


def read_snapshot(name: str, city: str, kind: str) -> tuple[str, str] | None:
    """(url, snapshot) from disk, or None when this page was never saved."""
    path = snapshot_path(name, city, kind)
    if not path.exists():
        return None
    text = path.read_text()
    lines = text.split("\n", 2)
    url = lines[0][7:].strip() if lines[0].startswith("# url:") else ""
    return url, lines[2] if len(lines) > 2 else ""


def load_result(tab: Tab, url: str) -> tuple[str, str]:
    try:
        tab.load(url)
    except TabOpenError:
        # No tab ID was returned, so Camofox may have leaked an inaccessible
        # native tab.  Never respond by opening another one.
        raise
    except RuntimeError as exc:
        # A navigation abort from an already registered tab can be transient.
        # Do not treat HTTP 500 as equivalent: it may be a failed tab creation,
        # and opening another tab then leaks blank browser tabs.
        if "NS_ERROR_ABORT" not in str(exc):
            raise
        print("  navigation aborted — retrying on a fresh tab")
        tab.close()
        pause(ACTION_PAUSE_RANGE, "before retry")
        tab.load(url)
    pause(ACTION_PAUSE_RANGE, "page settle")
    resolved, snap = tab.snapshot()
    if is_bot_check(resolved, snap):
        wait_out_bot_check(tab)
        resolved, snap = tab.snapshot()
    return resolved, snap


def search_google(tab: Tab, query: str, *, append_to: str | None = None) -> tuple[str, str]:
    """Submit a Google query through the visible search field.

    Reuse Google results when the current tab still has its search box: click
    the field, clear the prior query through Google's visible X control, type,
    and press Enter. That follows ordinary browsing behavior and avoids a
    needless return to the homepage between restaurants. Fall back to the
    homepage only after the tab has moved to a first-party site or another page
    that does not provide Google's search field. For a city retry, append only
    the suffix when the current Google query is still the expected bare name.
    """
    if tab.alive():
        current_url = tab.current_url() if hasattr(tab, 'current_url') else ''
        if current_url and not is_google_url(current_url):
            resolved, snap = load_result(tab, 'https://www.google.com/')
        else:
            resolved, snap = tab.snapshot()
        # Restaurant ordering pages frequently expose their own search field.
        # Never treat that field as Google's: verify the current origin before
        # attempting to clear or type a query.
        if not is_google_url(resolved):
            resolved, snap = load_result(tab, "https://www.google.com/")
        elif is_bot_check(resolved, snap):
            wait_out_bot_check(tab)
            resolved, snap = tab.snapshot()
    else:
        resolved, snap = load_result(tab, "https://www.google.com/")

    ref = find_search_box(snap)
    if not ref:
        resolved, snap = load_result(tab, "https://www.google.com/")
        ref = find_search_box(snap)
    if not ref:
        raise RuntimeError("Google search box was not present after opening the Google homepage")

    tab.click(ref)
    pause(ACTION_PAUSE_RANGE, "search-box focus")
    _, focused_snap = tab.snapshot()
    focused_ref = find_search_box(focused_snap)
    if not focused_ref:
        raise RuntimeError("Google search box disappeared after focus")

    current_query = urllib.parse.parse_qs(urllib.parse.urlsplit(resolved).query).get("q", [""])[0]
    if append_to and current_query == append_to and query.startswith(append_to + " "):
        # Clicking can select the query or place the caret in its middle.
        # Collapse any selection at the end and type just the space/location.
        # Do not use tab.type: the REST /type endpoint selects all and clears.
        tab.press("Control+End")
        for char in query[len(append_to):]:
            tab.press(char)
            time.sleep(random.uniform(*APPEND_KEY_PAUSE_RANGE))
    else:
        # New restaurants and the quoted/street fallback replace the query.
        # Also replace if a city retry had to reopen Google or its query changed.
        clear_ref = find_button(focused_snap, "Clear")
        if clear_ref:
            tab.click(clear_ref)
        else:
            tab.press("Control+A")
            tab.press("Backspace")
        pause(ACTION_PAUSE_RANGE, "clearing previous Google query")
        _, cleared_snap = tab.snapshot()
        cleared_ref = find_search_box(cleared_snap)
        if not cleared_ref:
            raise RuntimeError("Google search box disappeared after clearing its query")

        tab.type(cleared_ref, query)
    pause(ACTION_PAUSE_RANGE, "before submitting Google search")
    tab.press("Enter")
    pause(ACTION_PAUSE_RANGE, "Google results settle")

    def submitted(value: tuple[str, str]) -> bool:
        url, text = value
        if not is_google_url(url):
            return False
        if is_bot_check(url, text):
            return True  # Hand genuine challenges to the existing manual gate.
        parsed = urllib.parse.urlsplit(url)
        actual = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
        normalize = lambda text: " ".join(text.split()).casefold()
        return parsed.path == "/search" and normalize(actual) == normalize(query)

    result = poll_until(tab.snapshot, ready=submitted)
    resolved, results_snap = result.value
    if is_bot_check(resolved, results_snap):
        wait_out_bot_check(tab)
        resolved, results_snap = tab.snapshot()
    elif not result.ready:
        raise SearchSubmissionError(
            "Google query did not reach its results page; stop before classifying the restaurant")
    return resolved, results_snap


def panel_matches_target(name: str, city: str, snap: str) -> bool:
    """Accept a local panel when its business name and address city agree.

    Ordering controls classify providers only after identity is established;
    their absence is normal for restaurants that do not offer online ordering.
    """
    return bool(resolved_panel_name(name, snap)) and panel_address_matches_city(snap, city)


def panel_street_addresses(snapshot_text: str) -> list[str]:
    """Read labelled address rows, excluding unrelated organic/AI addresses."""
    lines = snapshot_text.splitlines()
    addresses = []
    for i, line in enumerate(lines):
        if not re.search(r'(?:link|button) "Address\b', line):
            continue
        inline = re.search(r'Address:\s*(\d[^"\n]+)', line)
        if inline:
            addresses.append(inline.group(1))
        parent = i
        # Some layouts put the label in an extra wrapper beside the address.
        for _ in range(2):
            parent = next((j for j in range(parent - 1, -1, -1)
                           if lines[j].strip() and _indent(lines[j]) < _indent(lines[parent])), None)
            if parent is None:
                break
            for text in lines[parent:_subtree_end(lines, parent)]:
                match = re.search(r'^\s*- (?:text|generic(?: \[[^\]]+\])?):\s*"?(\d[^"\n]+)', text)
                if match:
                    addresses.append(match.group(1))
    return list(dict.fromkeys(addresses))


def panel_street_matches(entry: dict, snapshot_text: str) -> bool:
    def parts(value):
        tokens = _street_tokens(value.replace('#', ' unit '))
        index = next((i for i, token in enumerate(tokens)
                      if token in {'ste', 'suite', 'unit', 'apt'}), len(tokens))
        unit = tokens[index + 1] if index + 1 < len(tokens) else ''
        return tokens[:index], unit

    expected, expected_unit = parts(entry.get('street', ''))
    if not expected or not expected[0][0].isdigit():
        return False
    phone = _phone_digits(entry.get('phone', ''))
    matching_panel_phone = len(phone) == 10 and any(
        _phone_digits(link.text) == phone
        for link in parse_links(snapshot_text.splitlines())
        if link.text.casefold().startswith(('call phone number', 'phone:')))
    city = _street_tokens(entry.get('city', ''))
    street_types = {'rd', 'st', 'ave', 'dr', 'blvd', 'hwy', 'ln', 'ct', 'pkwy'}
    for address in panel_street_addresses(snapshot_text):
        actual, actual_unit = parts(address)
        if expected_unit and actual_unit and expected_unit != actual_unit:
            continue
        if actual[:len(expected)] == expected:
            return True
        # Google can omit the street type while retaining the same house,
        # street and city (e.g. "3822 Oakwood, Melvindale"). Require the
        # labelled Google phone to corroborate this exact display omission.
        if matching_panel_phone and city and expected[-1] in street_types:
            core = expected[:-1]
            if actual[:len(core)] == core and actual[len(core):len(core)+len(city)] == city:
                return True
    return False


def restaurant_matches_target(entry: dict, snap: str) -> bool:
    if location_cards(snap):
        return matching_location(entry, snap) is not None
    if not panel_matches_target(entry['name'], entry['city'], snap):
        return False
    if entry.get('source') == 'google_maps' and not panel_street_matches(entry, snap):
        if entry.get('street'):
            return False
        phone = _phone_digits(entry.get('phone') or entry.get('tel') or '')
        panel_phones = {_phone_digits(link.text) for link in parse_links(snap.splitlines())
                        if link.text.casefold().startswith(('call phone number', 'phone:'))}
        if len(phone) != 10 or panel_phones != {phone}:
            return False
    return entry.get('source') != 'overture' or panel_street_matches(entry, snap)


def settle_local_panel(tab: Tab, name: str, city: str,
                       resolved: str, snap: str) -> tuple[str, str]:
    """Re-read a same-named panel once when its address has not rendered yet."""
    if resolved_panel_name(name, snap) and not result_city(snap):
        print("  local panel name loaded before its address — waiting for panel details")
        pause(PANEL_HYDRATION_PAUSE_RANGE, "local-panel details")
        resolved, snap = tab.snapshot()
        if is_bot_check(resolved, snap):
            wait_out_bot_check(tab)
    return resolved, snap


def resolve_restaurant(tab: Tab, entry: dict, unresolved_searches: list[tuple[str, str]] | None = None) -> tuple[str, str] | None:
    """Load the restaurant's Google result, correcting autocorrected searches.

    Returns (url, snapshot) once a panel or uniquely address/phone-matched
    Locations card identifies the requested restaurant; otherwise None.
    Optionally retain unmatched search results for independent evidence.
    """
    name = entry["name"]

    def panel_matches(url: str, snapshot_text: str) -> bool:
        if restaurant_matches_target(entry, snapshot_text):
            return True
        if unresolved_searches is not None and is_google_url(url):
            unresolved_searches.append((url, snapshot_text))
        return False

    resolved, snap = search_google(tab, google_query(entry))
    resolved, snap = settle_local_panel(tab, name, entry["city"], resolved, snap)
    if panel_matches(resolved, snap):
        return resolved, snap

    if resolved_panel_name(name, snap):
        panel_city = result_city(snap) or "an unreadable city"
        print(f"  Google panel identity not verified ({panel_city}; expected {entry['city']}) — adding city to retry")

    # Google autocorrected a similar spelling. Take its "Search instead for" link.
    link = autocorrect_link(snap)
    if link and (link.ref or link.url):
        print("  autocorrect detected — following 'Search instead for'")
        if link.ref:
            try:
                tab.click(link.ref)
            except RuntimeError as error:
                message = str(error)
                if ('/click -> HTTP 409' not in message or
                        not any(reason in message for reason in (
                            'Click target became obscured', 'Click target moved or became disabled'))):
                    raise
                print("  autocorrect link obscured — continuing with the city search")
            else:
                pause(ACTION_PAUSE_RANGE, "page settle")
                resolved, snap = tab.snapshot()
        else:
            target = link.url if link.url.startswith("http") else "https://www.google.com" + link.url
            resolved, snap = load_result(tab, target)
        resolved, snap = settle_local_panel(tab, name, entry["city"], resolved, snap)
        if panel_matches(resolved, snap):
            return resolved, snap

    # A city-qualified retry is reserved for a panel-name/city mismatch or an
    # unresolved bare-name search. Local browser geolocation should normally do
    # the disambiguation, so keeping it out of the first query is more natural.
    print("  retrying search with city")
    pause(SEARCH_PAUSE_RANGE, "between Google searches")
    resolved, snap = search_google(tab, google_query(entry, with_city=True),
                                 append_to=google_query(entry))
    resolved, snap = settle_local_panel(tab, name, entry["city"], resolved, snap)
    if panel_matches(resolved, snap):
        return resolved, snap

    # Final fallback: exact name plus street for duplicated or poorly indexed
    # businesses. The city remains present because the prior retry was not a
    # verified match.
    print("  retrying with quoted name" + (" and street address" if entry.get("street") else ""))
    pause(SEARCH_PAUSE_RANGE, "between Google searches")
    resolved, snap = search_google(
        tab, google_query(entry, quoted=True, with_street=True, with_city=True))
    resolved, snap = settle_local_panel(tab, name, entry["city"], resolved, snap)
    if panel_matches(resolved, snap):
        return resolved, snap

    return None


def organic_provider_observations(snap: str, name: str = '', *, city: str = '', street: str = '',
                                  require_opaque_location: bool = True) -> list[dict]:
    """Read provider domains, retaining opaque Google URLs as evidence only.

    A visible provider breadcrumb can establish presence when Google hides the
    destination in /goto. It cannot establish a full provider-store URL.
    """
    observations = []
    def includes(tokens, expected):
        return bool(expected) and any(tokens[i:i+len(expected)] == expected
                                      for i in range(len(tokens)-len(expected)+1))
    city_tokens = _street_tokens(city)
    address_tokens = _street_tokens(re.split(r'\b(?:ste|suite|unit|apt)\b', street, flags=re.I)[0])
    if not address_tokens or not address_tokens[0][0].isdigit():
        address_tokens = []
    for link in parse_links(snap.splitlines()):
        if ('grubhub.com' in (link.url+' '+link.text).casefold()
                and re.search(r'(?:/|›\s*)chains(?:/|\b)', link.url+' '+link.text, re.I)):
            continue
        if ('doordash.com' in (link.url+' '+link.text).casefold()
                and re.search(r'(?:/|›\s*)products(?:/|\b)', link.url+' '+link.text, re.I)):
            continue
        target = link.url
        parts = urllib.parse.urlsplit(target)
        google_wrapper = (parts.path in {'/url', '/goto'} and
                          (not parts.netloc or domain_of(target) == 'google.com'
                           or domain_of(target).endswith('.google.com')))
        if google_wrapper:
            params = urllib.parse.parse_qs(parts.query)
            target = next((v for key in ('url', 'q') for v in params.get(key, [])
                           if v.startswith(('https://', 'http://'))), '')
        target_parts = urllib.parse.urlsplit(target)
        if ((domain_of(target).endswith('doordash.com') and target_parts.path.startswith('/products/'))
                or (domain_of(target).endswith('grubhub.com') and target_parts.path.lower().startswith('/chains/'))):
            continue
        platform = (match_domain(target, POS_DOMAINS) or match_domain(target, MARKETPLACE_DOMAINS)) if target.startswith(('https://', 'http://')) else None
        kind = 'decoded_google_result_url' if google_wrapper and target else 'direct_provider_url'
        visible_domain = ''
        if not platform and google_wrapper and name and name_matches(name, link.text):
            # The final displayed URL is Google's source breadcrumb. Merely
            # mentioning a provider/review without that URL is insufficient.
            visible = re.findall(r'https?://[^\s"<>›]+', link.text)
            shown = visible[-1].rstrip('.,;') if visible else ''
            platform = match_domain(shown, POS_DOMAINS) or match_domain(shown, MARKETPLACE_DOMAINS)
            location_tokens = _street_tokens(link.text)
            location_matches = includes(location_tokens, city_tokens) or includes(location_tokens, address_tokens)
            if platform and (location_matches or not require_opaque_location):
                visible_domain = domain_of(shown)
                target = ''
                kind = 'visible_provider_domain_opaque_google_redirect'
            else:
                platform = None
        if platform:
            observations.append({'platform':platform, 'target_url':target,
                                 'result_url':link.url, 'title':link.text,
                                 'visible_domain':visible_domain, 'evidence_kind':kind})
    return observations


def organic_ordering_links(snap: str, name: str = '', *, city: str = '', street: str = '') -> tuple[str, str, str]:
    """(doordash_url, pos_url, pos_platform) from the organic search results."""
    dd_url = pos_url = pos_platform = ""
    for observed in organic_provider_observations(snap, name, city=city, street=street):
        target = observed['target_url']
        if not dd_url and target and is_doordash_platform(target):
            dd_url = target
        platform = observed['platform'] if observed['platform'] in set(POS_DOMAINS.values()) else ''
        if platform and (not pos_platform or (not pos_url and target)):
            pos_url, pos_platform = target, platform
    return dd_url, pos_url, pos_platform


def organic_platforms(snap: str, name: str = '', *, city: str = '', street: str = '') -> list[str]:
    """Ordering platforms named anywhere in the organic results.

    Restaurants without a Google ordering chooser can still be on marketplaces
    or a POS — La-Shish has no chooser but a Grubhub listing and its own
    ordering site. Recording an empty provider list for them would undercount
    every platform's share, so the organic results are harvested instead.
    """
    return list(dict.fromkeys(row['platform'] for row in organic_provider_observations(snap, name, city=city, street=street)))


def address_matched_organic_listings(entry: dict, snapshot: str, page_html: str = '') -> list[dict]:
    """Verify listing identity independently of a Google business panel."""
    name = _street_tokens(entry['name'])
    street = _street_tokens(entry.get('street', '').replace('#', ' unit '))
    city = _street_tokens(entry.get('city', ''))
    if not name or not street or not street[0].isdigit() or not city:
        return []

    def contains(tokens, phrase):
        return any(tokens[i:i + len(phrase)] == phrase for i in range(len(tokens)))

    observations = organic_provider_observations(
        snapshot, entry['name'], city=entry['city'], street=entry['street'], require_opaque_location=False)
    by_url = {row['result_url']: row for row in observations if contains(_street_tokens(row['title']), name)}
    qualified = []
    lines = snapshot.splitlines()
    for index, line in enumerate(lines):
        if not line.lstrip().startswith('- /url: '):
            continue
        observation = by_url.get(line.split('- /url: ', 1)[1].strip())
        if not observation:
            continue
        # Stop at the next link so evidence from another search result cannot
        # supply the address. The Google control distinguishes organic results.
        block = []
        for neighbor in lines[index + 1:index + 30]:
            if neighbor.lstrip().startswith('- link '):
                break
            block.append(neighbor)
        if not any('button "About this result"' in line for line in block):
            continue
        snippets = (re.match(r'^\s*- (?:text|emphasis(?: \[[^\]]+\])?):\s*(.*)$', line) for line in block)
        snippet = _street_tokens(' '.join(match[1] for match in snippets if match))
        title = _street_tokens(observation['title'])
        qualified.append((observation,
                          (contains(title, street) or contains(snippet, street))
                          and (contains(title, city) or contains(snippet, city))))

    embedded = {}
    if qualified:
        for url in set(re.findall(r'https?://[^\s<>"\x27\\]+', unescape(page_html))):
            try:
                parsed = urllib.parse.urlsplit(url)
            except ValueError:
                continue
            tokens = _street_tokens(urllib.parse.unquote(parsed.path))
            if tokens[:1] in (['products'], ['chains']):
                continue
            if all(contains(tokens, part) for part in (name, street, city)):
                platform = match_domain(url, POS_DOMAINS) or match_domain(url, MARKETPLACE_DOMAINS)
                if platform:
                    embedded.setdefault(platform, set()).add(canonical_url(url))

    listings = {}
    for observation, snippet_matches in qualified:
        platform = observation['platform']
        direct = embedded.get(platform, set())
        if len(direct) == 1:
            evidence = {**observation, 'target_url': next(iter(direct)), 'identity': 'provider_url_address'}
        elif snippet_matches:
            evidence = {**observation, 'identity': 'organic_result_address'}
        else:
            continue
        listings.setdefault(platform, evidence)
    return [listings[key] for key in sorted(listings)]


def record_from_address_matched_listings(entry: dict, listings: list[dict], *, checked_at=None) -> Record:
    platforms = sorted({row['platform'] for row in listings})
    dd = next((row for row in listings if row['platform'] == 'DoorDash'), {})
    pos = next((row for row in listings if row['platform'] in set(POS_DOMAINS.values())), {})
    return Record(name=entry['name'], city=entry['city'], result='organic_links_only',
                  providers=platforms, platforms=platforms, doordash=bool(dd),
                  doordash_url=dd.get('target_url', ''), pos=pos.get('platform'),
                  pos_url=pos.get('target_url', ''), pos_identified=bool(pos),
                  osm_id=entry['id'], checked_at=checked_at or now(),
                  note='Name and street address matched in organic provider listings. '
                       'Google panel and current orderability unverified.')


# Domains that are never the restaurant's own site, used when the panel has no
# explicit Website link and the site has to be inferred from the results.
NOT_OWN_SITE = {
    "yelp.com", "facebook.com", "instagram.com", "tripadvisor.com", "mapquest.com", "waze.com",
    "opentable.com", "zomato.com", "allmenus.com", "menupix.com", "restaurantji.com", "eater.com",
    "yellowpages.com", "foursquare.com", "nextdoor.com", "linkedin.com", "x.com", "twitter.com",
    "wikipedia.org", "youtube.com", "tiktok.com", "grubhub.com", "doordash.com", "ubereats.com",
    # Menu/listing aggregators that rank above a restaurant's own site and were
    # being mistaken for it.
    "singleplatform.com", "ezcater.com", "restaurantmenu.us.com", "atly.com", "menuism.com",
    "seamless.com", "postmates.com", "trycaviar.com", "slicelife.com", "beyondmenu.com",
    "menupages.com", "restaurantguru.com", "usarestaurants.info", "chamberofcommerce.com",
}


def business_website(snap: str, name: str = "") -> str:
    """The restaurant's own site: the panel's Website link, else inferred.

    Some panel layouts have no link labelled "Website". Falling back to the
    first organic domain that is not on a blocklist proved useless — it picked
    aggregators, and once a commercial-property listing — so the fallback
    instead requires the domain to contain a distinctive word from the
    restaurant's name, which its own domain almost always does.
    """
    for link in parse_links(snap.splitlines()):
        if link.text == "Website" and link.url.startswith("http"):
            return link.url
    if not name:
        return ""
    tokens = {t for t in normalize(name) if len(t) >= 4}
    if not tokens:
        return ""
    for link in parse_links(snap.splitlines()):
        if not link.url.startswith("http"):
            continue
        host = domain_of(link.url)
        if not host or "google" in host or "gstatic" in host:
            continue
        if any(host == d or host.endswith("." + d) for d in NOT_OWN_SITE):
            continue
        if match_domain(link.url, MARKETPLACE_DOMAINS):
            continue
        flat = re.sub(r"[^a-z0-9]", "", host.rsplit(".", 1)[0])
        if any(t in flat for t in tokens):
            return link.url
    return ""


POWERED_BY_RE = re.compile(r'- link "Powered by ([A-Za-z0-9 .&\'-]+)"')
ORDER_LINK_RE = re.compile(r'- link "(Order online|Order Now|Order Here|Start Order|Order)"', re.I)


def inspect_first_party_site(tab: "Tab", url: str) -> tuple[bool, str, str]:
    """Visit the restaurant's own site to see whether it takes orders.

    Google's chooser does not list ordering that lives only on the restaurant's
    own domain — an Owner-powered site is invisible to the search page — so the
    site itself is the only place that evidence exists. Returns
    (takes_orders, platform, ordering_url).
    """
    try:
        tab.load(url)
    except RuntimeError:
        return False, "", ""
    pause(ACTION_PAUSE_RANGE, "site load")
    try:
        _, snap = tab.snapshot()
    except RuntimeError:
        return False, "", ""

    links = parse_links(snap.splitlines())
    platform = ""
    for link in links:
        named = match_domain(link.url, POS_DOMAINS) if link.url.startswith("http") else None
        if named:
            platform = named
            break
    if not platform:
        m = POWERED_BY_RE.search(snap)
        if m:
            platform = m.group(1).strip()

    ordering_url = ""
    for link in links:
        if ORDER_LINK_RE.match(f'- link "{link.text}"') and link.url:
            ordering_url = link.url if link.url.startswith("http") else url.rstrip("/") + link.url
            break
    return bool(ordering_url), platform, ordering_url


def find_order_button(snap: str) -> tuple[str, str] | None:
    """Prefer pickup, then a generic online chooser. Delivery-only is skipped."""
    buttons = find_buttons(snap)
    for wanted in ("Order pickup", "Order online", "Order"):
        for text, ref in buttons:
            if text.strip() == wanted:
                return text.strip(), ref
    return None


def selected_order_mode(snapshot_text: str) -> str:
    return next((mode for mode in ('Pickup', 'Delivery')
                 if re.search(rf'^\s*- button "{mode}"[^\n]*\[pressed\]', snapshot_text, re.M)), '')


def _links_match_mode(links: list[Link], mode: str) -> bool:
    for link in links:
        query = {key.casefold(): [v.casefold() for v in values]
                 for key, values in urllib.parse.parse_qs(urllib.parse.urlsplit(link.url).query).items()}
        if mode == 'Delivery' and (query.get('pickup') == ['true'] or query.get('diningmode') == ['pickup']):
            return False
        if mode == 'Pickup' and (query.get('delivery') == ['true'] or query.get('diningmode') == ['delivery']):
            return False
    return True


def wait_for_ordering_providers(tab: Tab, *, expected_viewer: str = '', mode: str = '',
                                entry: dict | None = None) -> tuple[str, str, list[Link]]:
    """Shared bounded read polling; input is never retried here."""
    expected_id = urllib.parse.parse_qs(urllib.parse.urlsplit(expected_viewer).query).get('cvd')

    def read():
        url, snap = tab.snapshot()
        if is_bot_check(url, snap):
            if entry:
                save_snapshot(entry['name'], entry['city'], 'google-challenge', url, snap)
            wait_out_bot_check(tab)
            url, snap = tab.snapshot()
        return url, snap

    def ready(value):
        url, snap = value
        if expected_viewer:
            observed_id = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get('cvd')
            if not is_ordering_viewer(url) or not expected_id or observed_id != expected_id:
                return False
        links = ordering_provider_links(url, snap)
        return bool(links) and (not mode or (selected_order_mode(snap) == mode and _links_match_mode(links, mode)))

    result = poll_until(read, ready=ready)
    url, snap = result.value
    return url, snap, ordering_provider_links(url, snap) if result.ready else []


def read_chooser(tab: Tab, ref: str) -> tuple[list[Link], str]:
    tab.click(ref)
    pause(ACTION_PAUSE_RANGE, "chooser render")
    _, snap, links = wait_for_ordering_providers(tab)
    return links, snap


def investigate_location_ordering(tab: Tab, entry: dict) -> Record:
    """Open only the uniquely matched card and retain both exposed modes."""
    url, snap = tab.snapshot()  # Refresh native refs after earlier evidence reads.
    save_snapshot(entry['name'], entry['city'], 'locations', url, snap)
    card = matching_location(entry, snap)
    if card is None:
        return Record(name=entry['name'], city=entry['city'], result='resolution_failed',
                      osm_id=entry['id'], checked_at=now(),
                      note='Locations card no longer uniquely matches the directory address/phone; providers unknown.')
    closure = closure_status(card.snapshot, entry['name'])
    if closure:
        return Record(name=entry['name'], city=entry['city'], result=closure,
                      osm_id=entry['id'], checked_at=now(), note='Matched Locations card marks this business ' + closure.replace('_', ' ') + '.')
    source = {'entrypoint': 'locations_order_link', 'directory_id': entry['id'],
              'name': card.name, 'address': card.address, 'phone': card.phone,
              'search_url': url, 'order_url': card.order.url if card.order else '',
              'modes': [], 'incomplete': [], 'checked_at': now()}
    links = []
    receipt = snapshot_path(entry['name'], entry['city'], 'locations-providers').with_suffix('.json')

    def retain(mode, page_url, page_snap, observed):
        save_snapshot(entry['name'], entry['city'], 'locations-' + mode.casefold(), page_url, page_snap)
        source['modes'].append({'mode': mode, 'url': page_url, 'providers': [
            {'label': link.text, 'url': canonical_url(link.url),
             'platform': domain_of(link.url) if 'business website' in link.text.casefold() and not is_google_order_redirect(link.url)
             else canonical_platform(link.url, link.text)} for link in observed]})
        links.extend(observed)
        if not observed:
            source['incomplete'].append(mode + ': provider list did not become ready')
        atomic_json(receipt, source)

    if card.order is None or not card.order.ref:
        source['incomplete'].append('No unambiguous native Order link on the matched card')
        atomic_json(receipt, source)
        return Record(name=entry['name'], city=entry['city'], result='no_chooser',
                      osm_id=entry['id'], checked_at=now(),
                      note='Matched Locations card has no usable Order link; other provider coverage remains unknown.')
    # Store identity before navigating. A challenge or transport failure cannot
    # make the evidence point at a different branch or trigger another click.
    atomic_json(receipt, source)
    tab.click(card.order.ref)
    pause(ACTION_PAUSE_RANGE, 'Locations provider picker')
    page_url, page_snap, observed = wait_for_ordering_providers(
        tab, expected_viewer=card.order.url, entry=entry)
    first_mode = selected_order_mode(page_snap) or 'Unknown'
    retain(first_mode, page_url, page_snap, observed)
    if observed:
        for mode in ('Pickup', 'Delivery'):
            if mode == first_mode:
                continue
            # Each dependent action uses a fresh snapshot/ref and checks the
            # same opaque Google place identifier before touching the page.
            page_url, page_snap = tab.snapshot()
            if is_bot_check(page_url, page_snap):
                save_snapshot(entry['name'], entry['city'], 'google-challenge', page_url, page_snap)
                wait_out_bot_check(tab)
                page_url, page_snap = tab.snapshot()
            expected_id = urllib.parse.parse_qs(urllib.parse.urlsplit(card.order.url).query).get('cvd')
            observed_id = urllib.parse.parse_qs(urllib.parse.urlsplit(page_url).query).get('cvd')
            if not is_ordering_viewer(page_url) or observed_id != expected_id:
                source['incomplete'].append(mode + ': picker identity changed')
                break
            ref = find_button(page_snap, mode)
            if not ref:
                source['incomplete'].append(mode + ': mode not exposed')
                continue
            try:
                tab.click(ref)
            except RuntimeError as exc:
                if '/click' not in str(exc) or not any(code in str(exc) for code in ('HTTP 409', 'HTTP 504')):
                    raise
                source['incomplete'].append(mode + ': native action failed; not retried')
                break
            pause(ACTION_PAUSE_RANGE, 'provider mode change')
            page_url, page_snap, observed = wait_for_ordering_providers(
                tab, expected_viewer=card.order.url, mode=mode, entry=entry)
            retain(mode, page_url, page_snap, observed)
            if not observed:
                break
    atomic_json(receipt, source)
    if not links:
        return Record(name=entry['name'], city=entry['city'], result='chooser_did_not_open',
                      osm_id=entry['id'], checked_at=now(),
                      note='Matched Locations Order link opened no verified provider list; coverage unknown.')
    # Provider labels can differ by mode; platforms and first-party detection
    # use the existing parser and are deduplicated per restaurant.
    unique = list({(link.text, canonical_url(link.url)): link for link in links}.values())
    modes = [row['mode'] for row in source['modes'] if row['providers']]
    note = 'Providers from the matched Locations Order link; observed modes: ' + ', '.join(modes) + '.'
    if source['incomplete']:
        note += ' Incomplete: ' + '; '.join(source['incomplete']) + '.'
    note += ' Unobserved providers remain unknown.'
    return record_from_provider_links(entry, unique, 'Locations Order', note=note,
                                      result='pickup_chooser' if 'Pickup' in modes else 'order_online_chooser')


def investigate(tab: Tab, entry: dict, cached: tuple[str, str] | None = None) -> Record:
    """Classify one restaurant, from a saved snapshot when one is supplied."""
    name = entry["name"]
    print(f"\n=== {name} ({entry['city'] or 'city unknown'}){' [cached]' if cached else ''} ===")

    unresolved_searches = []
    resolved = cached if cached else resolve_restaurant(tab, entry, unresolved_searches)
    if resolved is None:
        if tab.tab_id:
            url, snapshot_text = tab.snapshot()
            if is_google_url(url):
                unresolved_searches.append((url, snapshot_text))
            for search_url, search_snapshot in unresolved_searches:
                if closure := panel_closure_with_omitted_direction(entry, search_snapshot):
                    save_snapshot(name, entry['city'], 'google-closure', search_url, search_snapshot)
                    return record_from_directional_closure(entry, *closure)
                if title := address_matched_yelp_closure(entry, search_snapshot):
                    save_snapshot(name, entry['city'], 'yelp-closure', search_url, search_snapshot)
                    return record_from_yelp_closure(entry, title)
            if is_google_url(url):
                listings = address_matched_organic_listings(entry, snapshot_text)
                if listings:
                    return record_from_address_matched_listings(entry, listings)
        print("  could not resolve to this restaurant — skipping")
        return Record(name=name, city=entry["city"], result="resolution_failed", osm_id=entry["id"],
                      note="Google did not resolve to this business even with a quoted search.",
                      checked_at=now())
    _, snap = resolved

    if location_cards(snap):
        if matching_location(entry, snap):
            return investigate_location_ordering(tab, entry)
        return Record(name=name, city=entry['city'], result='resolution_failed',
                      osm_id=entry['id'], checked_at=now(),
                      note='Locations results do not uniquely match the directory address/phone; providers unknown.')

    city = entry["city"] or result_city(snap)

    closure = closure_status(snap, name)
    if closure:
        label = closure.replace("_", " ")
        print(f"  {label} — skipping")
        google_status = any(label.casefold() in CLOSED_MARKERS for label, _ in find_buttons(snap))
        source = "Yelp" if not google_status and closure == "permanently_closed" and yelp_closed_title(snap, name) else "Google"
        return Record(name=name, city=city, result=closure, osm_id=entry["id"],
                      note=f"{source} marks this business {label}.", checked_at=now())

    button = find_order_button(snap)
    if button is None:
        # The address can arrive before the ordering row. This is a second
        # bounded read of the already-correct panel, not a new Google query.
        pause(PANEL_HYDRATION_PAUSE_RANGE, "ordering controls")
        _, snap = tab.snapshot()
        button = find_order_button(snap)
    if button is None:
        dd_url, organic_pos_url, organic_pos = organic_ordering_links(snap, name, city=entry.get('city',''), street=entry.get('street',''))
        if dd_url and organic_pos_url:
            pos_platform, pos_url = organic_pos, organic_pos_url
            print(f"  no chooser, but organic results carry DoorDash + {pos_platform}")
            return Record(name=name, city=city, result="organic_links_only",
                          providers=["DoorDash", pos_platform], platforms=["DoorDash", pos_platform],
                          pos=pos_platform, doordash=True,
                          doordash_url=canonical_url(dd_url), pos_url=canonical_url(pos_url),
                          osm_id=entry["id"],
                          note="No Google ordering chooser; DoorDash and a POS ordering page were both "
                               "present in the organic results.", checked_at=now())
        organic = organic_platforms(snap, name, city=entry.get('city',''), street=entry.get('street',''))
        website = business_website(snap, name)
        print(f"  no Google ordering chooser; organic platforms: {', '.join(organic) or 'none'}")

        # A POS link in the organic results is already first-party evidence —
        # the Auburn Taverna's Toast page is only ever visible there — so it
        # stands unless the restaurant's own site names a vendor too.
        pos_platform, pos_url = organic_pos, canonical_url(organic_pos_url) if organic_pos_url else ""
        pos_identified = bool(organic_pos)
        if website:
            print(f"  checking own site {domain_of(website)} for direct ordering")
            takes_orders, platform, order_url = inspect_first_party_site(tab, website)
            if takes_orders and (not pos_identified or platform):
                pos_platform = platform or pos_platform or domain_of(website)
                pos_identified = platform in set(POS_DOMAINS.values())
                pos_url = canonical_url(order_url)
                if pos_platform not in organic:
                    organic.append(pos_platform)
                print(f"  own site takes orders via {pos_platform}")

        note = ("Google's panel showed no pickup/delivery chooser. Platforms were read from the organic "
                "results, so the list may be incomplete.")
        if pos_platform:
            note += (f" The restaurant's own site takes orders directly via {pos_platform}"
                     f"{'' if pos_identified else ' (vendor inferred from the site)'}.")
        elif website:
            note += f" Its own site ({domain_of(website)}) showed no ordering link."
        return Record(name=name, city=city, result="no_chooser", providers=list(organic),
                      platforms=list(organic), pos=pos_platform or None, pos_identified=pos_identified,
                      doordash=any(p == "DoorDash" for p in organic),
                      doordash_url=canonical_url(dd_url), pos_url=pos_url, osm_id=entry["id"],
                      note=note, checked_at=now())

    label, ref = button
    print(f"  clicking \"{label}\"")
    links, _ = read_chooser(tab, ref)
    if not links:
        print("  chooser did not open")
        return Record(name=name, city=city, result="chooser_did_not_open", osm_id=entry["id"],
                      note=f"The \"{label}\" control was present but its provider chooser did not render.",
                      checked_at=now())

    return record_from_provider_links({**entry, 'city': city}, links, label)


def record_from_provider_links(entry: dict, links: list[Link], label: str, *,
                               note: str = '', result: str = '') -> Record:
    """Classify provider links identically for dialog and Locations pickers."""
    name, city = entry['name'], entry['city']
    providers: list[str] = []
    platforms: list[str] = []
    pos_platform = pos_url = dd_url = ""
    pos_identified = False
    for link in links:
        # New Google pickers can expose only a signed relative redirect. The
        # visible provider name is evidence; the destination URL is unknown.
        if is_google_order_redirect(link.url):
            provider = clean_provider_name(link.text)
            if not provider:
                continue
            providers.append(provider)
            canonical = canonical_platform(link.url, link.text)
            if not pos_platform and provider.lower().endswith(' business website'):
                pos_platform = canonical
            if canonical.casefold() != 'business website' and canonical not in platforms:
                platforms.append(canonical)
            if not pos_identified and canonical in POS_DOMAINS.values():
                if pos_platform != canonical:
                    pos_url = ''
                pos_platform, pos_identified = canonical, True
            continue
        if not link.url.startswith("http"):
            continue
        provider = clean_provider_name(link.text)
        marketplace = match_domain(link.url, MARKETPLACE_DOMAINS)
        platform = match_domain(link.url, POS_DOMAINS)
        preferred = "preferred by business" in link.text.lower()
        website = "business website" in link.text.lower()

        # Every valid chooser link is a provider.  A Business website entry is
        # explicitly Google's link to the restaurant's own ordering channel, so
        # it is first-party evidence even when its underlying POS is unknown.
        # The same is true for a recognised POS domain or a link Google marks
        # preferred by the business.  Naming the vendor remains a separate,
        # stricter fact tracked by pos_identified.
        # A recognised vendor wins over a bare domain even if it appears later,
        # since a restaurant's custom ordering domain is usually that vendor's
        # white label and naming it is the more useful answer.
        if website or platform or (preferred and not marketplace):
            if not pos_url or (platform and not pos_identified):
                pos_url = canonical_url(link.url)
                pos_platform = platform or domain_of(link.url)
                pos_identified = bool(platform)
        # Prefer the canonical doordash.com store URL over an order.online mirror.
        if is_doordash_platform(link.url) and (not dd_url or not domain_of(dd_url).endswith("doordash.com")):
            dd_url = canonical_url(link.url)
        if platform and preferred:
            providers.append(f"{platform} (preferred by business)")
        else:
            providers.append(provider)

        # The picker itself is the provider-discovery source.  Include every
        # valid link in its canonical provider set; retain an own-site link as
        # its domain rather than Google's generic "Business website" label.
        canonical = domain_of(link.url) if website else canonical_platform(link.url, link.text)
        if canonical not in platforms:
            platforms.append(canonical)

    doordash = 'DoorDash' in platforms or any(is_doordash_platform(l.url) for l in links if l.url.startswith("http"))
    providers = list(dict.fromkeys(providers))

    result = result or ("pickup_chooser" if "pickup" in label.lower() else "order_online_chooser")
    note_bits = [note or f"Providers from Google's chooser via the \"{label}\" control."]
    if pos_platform and pos_identified:
        note_bits.append(f"First-party ordering identified as {pos_platform}.")
    elif pos_platform:
        note_bits.append(
            f"First-party ordering is linked on {pos_platform}; "
            "the underlying POS vendor is not named."
        )
    if doordash:
        note_bits.append("order.online and doordash.com count once for the DoorDash platform percentage.")

    record = Record(name=name, city=city, result=result, providers=providers, platforms=platforms,
                    pos=pos_platform or None, pos_identified=pos_identified, doordash=doordash,
                    doordash_url=dd_url, pos_url=pos_url, osm_id=entry["id"],
                    note=" ".join(note_bits), checked_at=now())
    flag = "QUALIFIES" if record.qualifies() else ("DoorDash only" if doordash else "no DoorDash")
    print(f"  providers: {', '.join(providers) or 'none'}")
    print(f"  -> {flag}")
    return record


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", type=int, default=10,
                    help="stop once this many DoorDash+POS candidates exist (default 10)")
    ap.add_argument("--limit", type=int, default=0,
                    help="stop after investigating this many restaurants (0 = no limit)")
    ap.add_argument("--new-candidates", type=int, default=0,
                    help="stop as soon as this many NEW candidates are found this run (0 = no limit)")
    ap.add_argument("--restaurant", help="investigate one named restaurant and exit")
    ap.add_argument("--seed", type=int, help="random seed, for a reproducible restaurant order")
    ap.add_argument("--attach-existing-tab", action="store_true",
                    help="reuse the one API-visible tab already open for this profile")
    args = ap.parse_args()

    if args.restaurant:
        args.limit = 1  # This documented mode investigates one restaurant only.
    if args.limit != 1:
        block_unverified_capture("Bulk Google provider discovery")

    if args.seed is not None:
        random.seed(args.seed)

    # A plain SIGTERM would skip the cleanup below and strand an open tab, which
    # accumulates orphaned browser processes across runs. Raising here routes a
    # kill through the same cleanup path as an operator's Ctrl-C.
    def on_sigterm(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, on_sigterm)

    try:
        h = health()
    except CamofoxDown as exc:
        print(f"Camofox is not reachable at {CAMOFOX}: {exc}", file=sys.stderr)
        print("Start the official service with: camoufox-rest --headful",
              file=sys.stderr)
        return 1
    if not h.get("browserConnected"):
        # Camofox launches the browser lazily on the first tab, so this is only
        # worth noting — the first open will surface a real failure.
        print("note: no browser connected yet; it will launch on the first tab")

    records = load_state()
    seen = {location_key(r.name, r.city) for r in records}
    seen_names = {restaurant_name_key(r.name) for r in records}
    directory = load_directory()

    if args.restaurant:
        pool = [e for e in directory if e["name"].lower() == args.restaurant.lower()]
        if not pool:
            print(f"No directory entry named {args.restaurant!r}", file=sys.stderr)
            return 1
    else:
        # A bare "NAME MI" search is too vague for Google to resolve to a single
        # business, so restaurants with no city in OSM are set aside rather than
        # burned as failed lookups. Revisit them once they have addresses.
        unaddressed = [e for e in directory if not e["city"]]
        # National fast-food chains order through their own apps rather than a
        # published POS, so they cannot produce a DoorDash-vs-POS comparison.
        chains = [e for e in directory if e["city"] and e["brand"]]
        same_name_checked = [
            e for e in directory
            if e["city"] and not e["brand"]
            and location_key(e["name"], e["city"]) not in seen
            and restaurant_name_key(e["name"]) in seen_names
        ]
        pool = [e for e in directory
                if e["city"] and not e["brand"]
                and location_key(e["name"], e["city"]) not in seen
                and restaurant_name_key(e["name"]) not in seen_names]
        random.shuffle(pool)
        if unaddressed:
            print(f"note: skipping {len(unaddressed)} directory entries with no address")
        if chains:
            print(f"note: skipping {len(chains)} branded chain locations")
        if same_name_checked:
            print(f"note: skipping {len(same_name_checked)} location(s) whose exact restaurant name was already checked")

    qualifying = sum(1 for r in records if r.qualifies())
    print(f"state: {len(records)} investigated, {qualifying}/{args.target} candidates, "
          f"{len(pool)} restaurants left to try")

    if args.attach_existing_tab:
        try:
            tab = Tab(only_open_tab_id())
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"attaching to existing tab {tab.tab_id}")
    else:
        tab = Tab()
    investigated = 0
    found_this_run = 0
    first = True
    bot_check_handoff = False

    try:
        for entry in pool:
            if qualifying >= args.target and not args.restaurant:
                print(f"\nreached {args.target} candidates — stopping")
                break
            if args.limit and investigated >= args.limit:
                print(f"\nreached --limit {args.limit} — stopping")
                break

            if not first:
                pause(SEARCH_PAUSE_RANGE, "between Google searches")
            first = False

            try:
                record = investigate(tab, entry)
            except BotCheckError as exc:
                print(f"\nstopping: {exc}", file=sys.stderr)
                bot_check_handoff = True
                break
            except TabOpenError as exc:
                print(f"\nstopping without recording {entry['name']}: {exc}", file=sys.stderr)
                break
            except CamofoxDown as exc:
                print(f"\nCamofox went away: {exc}", file=sys.stderr)
                break
            except RuntimeError as exc:
                print(f"  error on {entry['name']}: {exc} — recording and moving on")
                record = Record(name=entry["name"], city=entry["city"], result="resolution_failed",
                                osm_id=entry["id"], note=f"Automation error: {exc}", checked_at=now())

            records = record_result(records, record)
            investigated += 1
            if record.qualifies():
                found_this_run += 1
            qualifying = sum(1 for r in records if r.qualifies())

            write_discovery_md(records)
            write_candidates_md(records, args.target)

            if args.new_candidates and found_this_run >= args.new_candidates:
                print(f"\nfound {found_this_run} new candidate(s) — stopping for review")
                break
    except KeyboardInterrupt:
        print("\ninterrupted — saving progress and closing the tab")
    finally:
        if bot_check_handoff:
            print("leaving the headed tab open for manual bot-check resolution")
        else:
            tab.close()
        write_discovery_md(records)
        write_candidates_md(records, args.target)
        print(f"\ninvestigated {investigated} this run; {qualifying}/{args.target} candidates total")
        print(f"  {DISCOVERY_MD.relative_to(ROOT)}")
        print(f"  {CANDIDATES_MD.relative_to(ROOT)}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
