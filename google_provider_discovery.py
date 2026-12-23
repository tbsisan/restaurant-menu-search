#!/usr/bin/env python3
"""Discover online ordering providers for Downriver restaurants via Google.

For each randomized restaurant from the OSM directory this drives the running
headed official Camoufox browser through Google's restaurant panel or a
uniquely matched Locations card. It reads the dialog or standalone provider
picker for pickup or generic ordering and records the source of each provider.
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
import csv
from http.client import IncompleteRead
import json
import math
import os
import random
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import InitVar, dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent / "external-data/scripts"))
from discovery_storefronts import CHOOSER_HOSTS, CUSTOM_PROVIDERS, MARKETPLACES, PROVIDER_FAMILIES, ROUTE_PROVIDERS, provider_key, storefront
from scrape_network_policy import block_unverified_capture
from menu_browser_interactions import poll_until
from menu_capture_storage import atomic_json, atomic_write
from restaurant_discovery_eligibility import canadian_address
from restaurant_ordering_availability import hours_observation, listed_hours_status
from restaurant_name_matching import compare_names, name_words
from restaurant_address_matching import address_in_text, compare_streets, locality_pattern, parse_street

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
FOURSQUARE_EXPORTS = ROOT.parent / "land-ownership-viewer/external-data/raw-untracked/foursquare-os-places"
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


@dataclass(frozen=True)
class LognormalPause:
    minimum: float
    mode: float
    maximum: float
    sigma: float

    def sample(self) -> float:
        # A lognormal peaks at exp(mu - sigma²) before adding the minimum.
        mu = math.log(self.mode - self.minimum) + self.sigma**2
        while True:
            seconds = self.minimum + random.lognormvariate(mu, self.sigma)
            if seconds <= self.maximum:
                return seconds


# Used between restaurants and before city/address follow-ups. With this
# spread and upper cutoff, 10% of waits fall between 30 and 60 seconds.
SEARCH_PAUSE_RANGE = LognormalPause(minimum=3.3, mode=7.0, maximum=150.0, sigma=0.945)
# Shorter settle pause between an action and the dependent read after it.
ACTION_PAUSE_RANGE = (1.2, 3.0)
EXTERNAL_SITE_PAUSE_RANGE = (2.7, 4.5)
CLOUDFLARE_WAIT_SECONDS = 15.0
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
    "bringmethat.com": "BringMeThat",
    "slicelife.com": "Slice",
    "ezordernow.com": "EzOrderNow",
    # Five Star Food Express hosts the storefront Google labels ActiveMenus.
    "fivestar.express": "ActiveMenus",
    # A separately branded DeliverLogic storefront, with its own canonical URLs.
    "takeoutstar.com": "TakeoutStar",
}
DELIVERLOGIC_STOREFRONTS = {"ActiveMenus", "TakeoutStar"}

# First-party ordering platforms: the restaurant's own storefront, where it sets
# its own prices. Includes commission-free direct-ordering services (ChowNow,
# Menufy, BeyondMenu) alongside true POS vendors, because for a price comparison
# what matters is whose prices are shown, not whether the vendor sells hardware.
POS_DOMAINS = {
    "owner.com": "Owner",
    "disoo.com": "Disoo",
    "chownow.com": "ChowNow",
    "menufy.com": "Menufy",
    "beyondmenu.com": "BeyondMenu",
    "toasttab.com": "Toast",
    "toastweb.com": "Toast",
    "toast.app": "Toast",
    "toast.site": "Toast",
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
    "app.upserve.com": "Upserve",
    "touchbistro.com": "TouchBistro",
    "hungerrush.com": "HungerRush",
    "hrpos.heartland.us": "Heartland Restaurant",
    # Shift4's restaurant POS and direct online-ordering storefront.
    "skytab.com": "SkyTab",
    "ordering.app": "Ordering.app",
    "togoorder.com": "ToGo Order",
}

# These ordering sites can list several restaurants with the same name in one city.
STOREFRONT_PATHS = {"Upserve": ("/s/",), "BringMeThat": ("/t/", "/restaurant/")}
# The address is the result heading on these first-party branch pages. Their
# root domains are the ordering channels, not names of POS vendors.
BRANCH_ORDERING_HOSTS = {
    "restaurants.subway.com": "subway.com",
    "locations.timhortons.com": "timhortons.com",
}

# Caviar is DoorDash-owned but a separate consumer marketplace with its own
# store pages, so it is counted as its own provider and does not by itself
# satisfy the "has a DoorDash listing" requirement.
DOORDASH_PLATFORM_DOMAINS = {"doordash.com", "order.online"}
DIRECT_PROVIDERS = frozenset(POS_DOMAINS.values()) | (ROUTE_PROVIDERS - MARKETPLACES) | CUSTOM_PROVIDERS
KNOWN_PROVIDERS = DIRECT_PROVIDERS | MARKETPLACES | set(MARKETPLACE_DOMAINS.values())
CHOOSER_PROVIDER_NAMES = {re.sub(r'[^a-z0-9]', '', p.lower()): p
                          for p in KNOWN_PROVIDERS}
CHOOSER_PROVIDER_NAMES['onlineorderingbydoordash'] = 'DoorDash'
CHOOSER_PROVIDER_NAMES.update({'fivestarfoodexpress': 'ActiveMenus', 'fivestarexpress': 'ActiveMenus'})
CHOOSER_PROVIDER_NAMES.update({'toastonlineordering': 'Toast', 'toastlocal': 'Toast', 'orderclover': 'Clover'})

# Query parameters Google and the marketplaces append for attribution. Dropped
# so a stored link is the stable store URL, not one run's tracking token.
TRACKING_PARAMS = ("rwg_token", "srsltid", "utm_", "_branch", "gclid", "fbclid")

# Verification prompts can also be quoted in search results. A bare "recaptcha" is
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
    "merchant_website_only": "Branch verified through the restaurant website",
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


class SnapshotTimeout(RuntimeError):
    """The browser service answered, but the page snapshot exceeded its deadline."""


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
        if exc.code == 504 and method == "GET" and re.fullmatch(r"/tabs/[^/]+/snapshot", urllib.parse.urlsplit(path).path):
            raise SnapshotTimeout(f"{method} {path} -> HTTP 504: {body}") from exc
        raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {body}") from exc
    except (OSError, IncompleteRead) as exc:
        # urllib can also raise socket timeouts or a dropped response during read().
        raise CamofoxDown(f"{method} {path} unreachable: {exc}") from exc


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

    def ordering_surfaces(self, page_url):
        expression = f'({ordering_surface_script()})({json.dumps(page_url)})'
        try:
            data = _request('POST', f'/tabs/{self.tab_id}/evaluate', {'userId': USER_ID, 'expression': expression})
        except CamofoxDown:
            raise
        except RuntimeError:
            return []
        return data['result'] if isinstance(data.get('result'), list) else []

    def restaurant_hours(self):
        expression = """() => [...document.querySelectorAll('script[type="application/ld+json"]')]
          .flatMap(s => { try { const v = JSON.parse(s.textContent); return Array.isArray(v) ? v : [v]; }
                            catch { return []; } })
          .flatMap(v => v && Array.isArray(v['@graph']) ? v['@graph'] : [v])
          .filter(v => v && (v['@type'] === 'Restaurant' ||
                             Array.isArray(v['@type']) && v['@type'].includes('Restaurant')))
          .flatMap(v => v.openingHoursSpecification || [])"""
        try:
            data = _request('POST', f'/tabs/{self.tab_id}/evaluate', {'userId': USER_ID, 'expression': expression})
        except CamofoxDown:
            raise
        except RuntimeError:
            return []
        return data.get('result') if isinstance(data.get('result'), list) else []

    def checkout_asset_hosts(self, page_url):
        """Read loaded resource hosts only while still on the inspected merchant page."""
        expression = """() => location.href !== %s ? [] : [...new Set(
            Array.from(document.querySelectorAll('script[src], link[href]'), el => el.src || el.href)
                .filter(url => URL.canParse(url)).map(url => new URL(url).hostname))]""" % json.dumps(page_url)
        try:
            data = _request('POST', f'/tabs/{self.tab_id}/evaluate', {'userId': USER_ID, 'expression': expression})
        except CamofoxDown:
            raise
        except RuntimeError:
            return set()  # Keep the observed checkout URL if this optional attribution read fails.
        return set(data['result']) if isinstance(data.get('result'), list) else set()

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
BUTTON_RE = re.compile(
    rf"""^\s*- (?P<quoted>')?button "(?P<label>.*?)"{NON_REF_ATTRS} \[(?P<ref>{REF_PATTERN})\]""",
    re.MULTILINE,
)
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
    line_index: int = field(default=-1, compare=False, repr=False)


def parse_links(lines: list[str]) -> list[Link]:
    """Collect every link in the snapshot with its /url child when present."""
    links: list[Link] = []
    for i, line in enumerate(lines):
        # Playwright YAML-quotes an accessibility entry containing e.g. ": ".
        if line.lstrip().startswith("- 'link ") and line.endswith("':"):
            line = line.replace("- 'link ", "- link ", 1)[:-2].replace("''", "'") + ":"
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
        links.append(Link(text=text, ref=ref, url=url, indent=indent, line_index=i))
    return links


def dialog_snapshot(snapshot_text: str) -> str:
    lines = snapshot_text.splitlines()
    for i, line in enumerate(lines):
        if DIALOG_RE.match(line):
            return '\n'.join(lines[i:_subtree_end(lines, i)])
    return ''


def dialog_links(snapshot_text: str) -> list[Link]:
    """Links inside the ordering dialog, i.e. the provider chooser entries."""
    return parse_links(dialog_snapshot(snapshot_text).splitlines())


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
    """Google Search uses both readable destinations and opaque signed redirects."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    if parts.path not in {'/goto', '/url'} or parts.scheme not in {'', 'https', 'http'}:
        return False
    if parts.username or (parts.netloc and not (host == 'google.com' or (host or '').endswith('.google.com'))):
        return False
    params = urllib.parse.parse_qs(parts.query)
    return bool(params.get('url') or params.get('q'))


def external_url(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme in {'http', 'https'} and parts.hostname and not parts.username and not is_google_url(url):
            return url
    except ValueError:
        pass
    return ''


def google_link_destination(href: str) -> str:
    """Return only an explicit external URL. A signed token is never a store URL."""
    if not is_google_order_redirect(href):
        return external_url(href)
    params = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query)
    return next((url for key in ('url', 'q') for url in params.get(key, []) if external_url(url)), '')


def google_navigation_url(href: str, page_url: str) -> str:
    direct = google_link_destination(href)
    if direct:
        return direct
    if is_google_order_redirect(href):
        joined = urllib.parse.urljoin(page_url, href)
        if is_google_order_redirect(joined) and urllib.parse.urlsplit(joined).scheme in {'http', 'https'}:
            return joined
    return ''


def ordering_provider_links(url: str, snapshot_text: str) -> list[Link]:
    """The existing dialog, or the scoped provider block on Google's viewer.

    A standalone picker has no dialog role. Never treat arbitrary links on a
    search results page (or an unrelated site's similar heading) as providers.
    """
    links = [link for link in dialog_links(snapshot_text) if google_navigation_url(link.url, url)]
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


BRANCH_PHONE_RE = re.compile(r'(?<!\d)(?:\+?1[ .-]*)?\(?\d{3}\)?[ .-]*\d{3}[ .-]*\d{4}(?!\d)')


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
        phone = BRANCH_PHONE_RE.search(button['label'])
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


@lru_cache(maxsize=1)
def _foursquare_branch_phones(directory: Path) -> dict:
    """Optional local export for discovery queues that preserved only a Foursquare ID."""
    latest = max(directory.glob('????-??-??/downriver-food-places.csv'), default=None)
    if latest is None:
        return {}
    rows, used, shared = {}, set(), set()
    with latest.open(newline='', encoding='utf-8-sig') as stream:
        for row in csv.DictReader(stream):
            phone = _phone_digits(row['tel'] or '')
            if len(phone) != 10:
                continue
            if phone in used:
                shared.add(phone)
            used.add(phone)
            rows[row['fsq_place_id']] = (row['address'], row['locality'], phone)
    return {key: row for key, row in rows.items() if row[2] not in shared}


def branch_phone(entry: dict) -> str:
    phone = _phone_digits(entry.get('phone') or entry.get('tel') or '')
    if phone or entry.get('source') != 'foursquare':
        return phone
    source_id = entry.get('fsq_place_id') or entry.get('source_id') or entry.get('id')
    row = _foursquare_branch_phones(FOURSQUARE_EXPORTS).get(source_id)
    if row:
        street, city, number = row
        address = parse_street(street, city)
        if (city and re.fullmatch(locality_pattern(city), entry.get('city', ''), re.I)
                and address.number and address.name and address == parse_street(entry.get('street', ''), city)):
            return number
    return ''


def branch_zip(entry: dict) -> str:
    match = re.search(r'\b(\d{5})(?:-\d{4})?\s*$', entry.get('address', '') or '')
    return match[1] if match else ''


def matching_location(entry: dict, snapshot_text: str) -> LocationCard | None:
    """Require a unique name+city+street match, or phone when address is absent.

    Matching only brand/city is unsafe when a Locations section contains more
    than one branch. A phone cannot override a contradictory street address.
    """
    matches = []
    city = entry.get('city', '')
    if not city:
        return None
    city_re = re.compile(rf'\b(?:{locality_pattern(city)})\s*,\s*(?:MI|Michigan)\b', re.I)
    street = entry.get('street', '')
    phone = branch_phone(entry)
    for card in location_cards(snapshot_text):
        if not name_matches(entry['name'], card.name, city):
            continue
        if not city_re.search(card.address or card.snapshot):
            continue
        same_phone = len(phone) == 10 and phone == _phone_digits(card.phone)
        if card.address and street:
            if not address_in_text(street, city, card.address, same_phone=same_phone,
                                   allow_street_type_conflict=True, expected_zip=branch_zip(entry)):
                continue
        elif not same_phone:
            continue
        matches.append(card)
    return matches[0] if len(matches) == 1 else None


def find_buttons(snapshot_text: str) -> list[tuple[str, str]]:
    # The accessibility snapshot doubles apostrophes inside single-quoted YAML keys.
    return [(m['label'].replace("''", "'") if m['quoted'] else m['label'], m['ref'])
            for m in BUTTON_RE.finditer(snapshot_text)]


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


def resolved_panel_name(name: str, snapshot_text: str, city: str = '', *, exact_only=False) -> str:
    """The name the panel gives for our restaurant, if the page resolved to it."""
    best, best_rank = "", (False, -1)
    for candidate in panel_identities(snapshot_text):
        match = compare_names(name, candidate, city)
        rank = (match.exact, match.score)
        if match.matches and (match.exact or not exact_only) and rank > best_rank:
            best, best_rank = candidate, rank
    return best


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


def ordering_platform(url, *, host_hint=False):
    if vendor := storefront(url, host_hint=host_hint):
        return vendor
    pos = match_domain(url, POS_DOMAINS)
    if pos == 'Disoo' or domain_of(url) in {'owner.com', 'prioritycommerce.com'}:
        return None  # Marketing pages alone do not establish a customer checkout.
    return pos or match_domain(url, MARKETPLACE_DOMAINS)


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
    url = google_link_destination(url) or url
    if is_google_order_redirect(url):
        label = re.sub(r'\s+(?:No|May offer (?:pickup|delivery)(?: Business website)?|Business website)$',
                       '', clean_provider_name(text), flags=re.I)
        domain = re.fullmatch(r'([\w.-]+\.[a-z]{2,})(?:\s+business website)?', label, re.I)
        if domain:
            host = domain[1].lower()
            return (ordering_platform('https://'+host, host_hint=True)
                    or BRANCH_ORDERING_HOSTS.get(host) or provider_key(host))
        return CHOOSER_PROVIDER_NAMES.get(re.sub(r'[^a-z0-9]', '', label.lower()), label)
    label = clean_provider_name(text)
    return (ordering_platform(url)
            or CHOOSER_HOSTS.get(label.lower())
            or BRANCH_ORDERING_HOSTS.get(domain_of(url))
            or (provider_key(domain_of(url)) if 'business website' in text.casefold() else '')
            or provider_key(label))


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
    parts = urllib.parse.urlsplit(url)
    if "/sorry/" in parts.path or parts.hostname == "consent.google.com":
        return True
    low = snapshot_text.lower()
    if not is_google_url(url) and 'performing security verification' in low and 'cloudflare' in low:
        return True
    if not any(marker in low for marker in BOT_CHECK_MARKERS):
        return False
    if not is_google_url(url) or parts.path != "/search":
        return True

    # A merchant's indexed title or snippet can quote its own verification page.
    # Keep any challenge evidence elsewhere, including a dialog over the results.
    lines = snapshot_text.splitlines()
    flagged = {i for i, line in enumerate(lines) if any(m in line.lower() for m in BOT_CHECK_MARKERS)}
    for link in parse_links(lines):
        card = organic_result_content(lines, link.line_index, link)
        if card is None:
            continue
        flagged.discard(link.line_index)
        for i, line in enumerate(card[2], link.line_index + 1):
            if re.match(r'^\s*- (?:dialog|alert|iframe|form|checkbox)\b', line):
                break
            if re.match(r'^\s*- (?:text:|generic\b|emphasis\b|heading .*?\[level=3\])', line):
                flagged.discard(i)
        if not flagged:
            return False
    return bool(flagged)


def is_yelp_link(link: Link) -> bool:
    host = domain_of(link.url)
    return host == 'yelp.com' or host.endswith('.yelp.com') or bool(re.search(r'\bYelp\b', link.text))


def yelp_closed_title(snapshot_text: str, name: str) -> str | None:
    """Require a Yelp business-result title, not a generic CLOSED label."""
    for link in parse_links(snapshot_text.splitlines()):
        marker = YELP_CLOSED_RE.search(link.text)
        if is_yelp_link(link) and marker:
            candidate = link.text[:marker.start()]
            # No branch address attached to this evidence. Only accept a
            # spelling equivalent or an explicitly recognized generic suffix.
            if closure_name_matches(name, candidate):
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
                                 or LINK_RE.match(neighbor) or LINK_INLINE_RE.match(neighbor)
                                 or neighbor.lstrip().startswith("- 'link ")):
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


def closure_name_matches(name: str, candidate: str, *, verified_city: str = '') -> bool:
    match = compare_names(name, candidate, verified_city)
    if match.exact:
        return True
    words = name_words(candidate)
    if words and words[-1] in {'restaurant', 'restaurants', 'bbq'}:
        if compare_names(name, ' '.join(words[:-1])).exact:
            return True
    # A closed venue and its successor can share a street address. Permit
    # Hall / Club with a local qualifier only around the same distinctive name.
    if not (verified_city and match.matches and match.anchor):
        return False
    qualifiers = {'hall', 'club', 'downriver', *name_words(verified_city)}

    def venue_core(value):
        parts = list(name_words(value))
        while parts and parts[-1] in qualifiers:
            parts.pop()
        return parts
    return venue_core(name) == venue_core(candidate)


def address_matched_yelp_closure(entry: dict, snapshot_text: str) -> str | None:
    """Find an explicit Yelp closure whose own search result identifies this location."""
    def address_words(text):
        return ['township' if word == 'twp' else word for word in _street_tokens(text)]

    name = entry['name']
    street = address_words(entry.get('street', ''))
    city = address_words(entry.get('city', ''))
    if not name or not street or not street[0].isdigit() or not city:
        return None
    lines = snapshot_text.splitlines()
    for index, line in enumerate(lines):
        if not (LINK_RE.match(line) or LINK_INLINE_RE.match(line)):
            continue
        link = parse_links(lines[index:index + 3])[0]
        result = organic_result_content(lines, index, link)
        if result is None:
            continue
        title, snippet, block = result
        if not is_yelp_link(link) and not any(re.fullmatch(
                r'\s*- generic(?: \[[^\]]+\])?:\s*"?Yelp"?\s*', neighbor, re.I) for neighbor in block):
            continue
        if not address_in_text(entry['street'], entry['city'], title + " " + snippet):
            continue
        marker = YELP_CLOSED_RE.search(title)
        business = title[:marker.start()] if marker else re.split(
            r'\s+[-–—·•|]\s+|\s+Yelp\b', title, maxsplit=1, flags=re.I)[0]
        if not closure_name_matches(name, business, verified_city=entry['city']):
            continue
        control = next(i for i, line in enumerate(block) if 'button "About this result"' in line)
        description = organic_snippet(block[control + 1:])
        closed_location = re.match(r'^CLOSED in ([^,]+), Yelpers report this location has closed\b\.?', description)
        if closed_location and address_words(closed_location[1]) == city:
            return closed_location[0]
        for text in (title, description):
            marker = YELP_CLOSED_RE.search(text)
            if not marker or not closure_name_matches(name, text[:marker.start()], verified_city=entry['city']):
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
    street, city = entry.get('street', ''), entry.get('city', '')
    target = parse_street(street, city)
    if not (target.number and target.direction and city):
        return None
    if location_cards(snapshot):
        return None
    lines = snapshot.splitlines()
    headings = [(i, match[1]) for i, line in enumerate(lines) if (match := HEADING2_RE.match(line))]
    apostrophes = str.maketrans('', '', "'’")
    target_name = _street_tokens(entry['name'].translate(apostrophes))
    if len(target_name) < 2:
        return None
    for (start, panel_name), (end, _) in zip(headings, headings[1:] + [(len(lines), '')]):
        panel_words = _street_tokens(panel_name.translate(apostrophes))
        if panel_words[:len(target_name)] != target_name:
            continue
        panel = '\n'.join(lines[start:end])
        statuses = {label.casefold() for label, _ in find_buttons(panel)} & set(CLOSED_MARKERS)
        addresses = panel_street_addresses(panel)
        if len(statuses) != 1 or len(addresses) != 1 or not panel_address_matches_city(panel, city):
            continue
        comparison = compare_streets(street, addresses[0], city=city)
        if (comparison.missing != ('direction',) or comparison.conflicting
                or not {'number', 'name'}.issubset(comparison.agreed)):
            continue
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
            if any(address_in_text(street, city, text) for text in (title, snippet)):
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


def name_matches(expected: str, found: str, city: str = '') -> bool:
    return compare_names(expected, found, city).matches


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
    pattern = locality_pattern(expected_city)
    city_re = re.compile(rf"(?<![A-Za-z])(?:{pattern})(?![A-Za-z])\s*,?\s*(?:MI|Michigan)\b", re.I)
    labelled_addresses = panel_street_addresses(snapshot_text)
    if labelled_addresses:
        return any(city_re.search(address) for address in labelled_addresses)
    address_rows = [line for line in snapshot_text.splitlines()
                    if re.search(r"\b(?:address|directions)\b", line, re.IGNORECASE)]
    if any(city_re.search(line) for line in address_rows):
        return True
    return bool(re.fullmatch(pattern, result_city(snapshot_text), re.I))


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
    provider_observations: InitVar[list[dict] | None] = None  # Read previous flat receipts.
    provider_sources: dict[str, list[dict]] = field(default_factory=dict)

    def __post_init__(self, provider_observations):
        self.platforms = list(dict.fromkeys(provider_key(label) for label in self.platforms))
        if self.pos:
            self.pos = provider_key(self.pos)
        if any(provider_key(key) != key for key in self.provider_sources):
            previous = self.provider_sources
            self.provider_sources = {}
            self.add_provider_sources(dict(source, platform=key) for key, sources in previous.items()
                                      for source in sources)
        if provider_observations:
            self.add_provider_sources(provider_observations)

    def add_provider_sources(self, observations):
        """Group by provider. Only store a separate search or destination URL when it differs."""
        for row in observations:
            source = row.copy()
            sources = self.provider_sources.setdefault(provider_key(source.pop('platform')), [])
            if source.get('search_url') == source.get('source_url'):
                source.pop('search_url', None)
            target = source.pop('target_url', '')
            # A confirmed redirect enriches the original observation even if the
            # opaque link was seen repeatedly before its destination was known.
            previous = next((s for s in sources if {k: v for k, v in s.items() if k != 'target_url'} == source), None)
            if previous is None:
                previous = source
                sources.append(previous)
            if target and target != source.get('link_url'):
                previous['target_url'] = target

    def qualifies(self) -> bool:
        """DoorDash plus the restaurant's own ordering page, which is what a
        price comparison needs. Naming the POS vendor is not required."""
        return self.doordash and bool(self.pos)

    def to_json(self) -> dict:
        d = self.__dict__.copy()
        # Keep historical OSM records byte-for-field compatible. External
        # source identifiers must never be stored as invented OSM IDs.
        for key in ('source', 'source_id', 'source_release', 'provider_sources'):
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

def pause(range_: tuple[float, ...] | LognormalPause, why: str) -> None:
    """Sample the configured wait and log it before sleeping."""
    if isinstance(range_, LognormalPause):
        seconds = range_.sample()
    elif len(range_) == 3:
        seconds = random.triangular(*range_)
    else:
        seconds = random.uniform(*range_)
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

def google_query(entry: dict, *, with_street: bool = False,
                 with_city: bool = False) -> str:
    """Build a standalone identity-resolver query. The Maps fleet uses DiscoverySession.search_pages."""
    street = entry.get("street", "") if with_street else ""
    location = (entry.get("city", ""), "MI") if with_city else ()
    intent = "order" if entry.get("source") == "google_maps" else ""
    return " ".join(p for p in (entry["name"], street, *location, intent) if p)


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


def panel_matches_target(name: str, city: str, snap: str, verified_street: bool = False) -> bool:
    """A fuzzy panel name needs branch evidence beyond a matching city."""
    return (panel_address_matches_city(snap, city)
            and bool(resolved_panel_name(name, snap, city, exact_only=not verified_street)))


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
            continue
        parent = i
        # Some layouts put the label in an extra wrapper beside the address.
        for _ in range(2):
            parent = next((j for j in range(parent - 1, -1, -1)
                           if lines[j].strip() and _indent(lines[j]) < _indent(lines[parent])), None)
            if parent is None:
                break
            block = lines[parent:_subtree_end(lines, parent)]
            if sum(bool(re.search(r'(?:link|button) "Address\b', row)) for row in block) != 1:
                break
            rows = []
            for text in block:
                match = re.search(r'^\s*- (?:text|generic(?: \[[^\]]+\])?):\s*"?(\d[^"\n]+)', text)
                if match:
                    rows.append(match.group(1))
            if rows:
                if len(set(rows)) == 1:
                    addresses.append(rows[0])
                break
    return list(dict.fromkeys(addresses))


def panel_street_matches(entry: dict, snapshot_text: str) -> bool:
    street, city = entry.get('street', ''), entry.get('city', '')
    addresses = panel_street_addresses(snapshot_text)
    if len(addresses) != 1:
        return False
    address = addresses[0]
    if city and re.search(r'\b(?:MI|Michigan)\b', address, re.I):
        if not re.search(rf'\b(?:{locality_pattern(city)})\s*,?\s+(?:MI|Michigan)\b', address, re.I):
            return False
    evidence = compare_streets(street, address, city=city)
    if evidence.supports_branch():
        return True
    if entry.get('name') and resolved_panel_name(entry['name'], snapshot_text, city) and address_in_text(
            street, city, address, allow_street_type_conflict=True, expected_zip=branch_zip(entry)):
        return True
    phone = branch_phone(entry)
    if len(phone) != 10 or not evidence.supports_branch(same_phone=True):
        return False
    # A labelled phone from another Maps card or organic result belongs to
    # that section. Only corroborate omissions inside the address's section.
    for section in re.split(r'(?m)^[ \t]*- heading\b[^\n]*\[level=[123]\][^\n]*$', snapshot_text):
        if address not in panel_street_addresses(section):
            continue
        phones = {_phone_digits(link.text) for link in parse_links(section.splitlines())
                  if link.text.casefold().startswith(('call phone number', 'phone:'))}
        if phones == {phone}:
            return True
    return False


def restaurant_matches_target(entry: dict, snap: str) -> bool:
    if location_cards(snap):
        return matching_location(entry, snap) is not None
    verified_street = panel_street_matches(entry, snap)
    if entry.get('source') == 'google_maps' and not verified_street:
        if entry.get('street'):
            return False
        phone = branch_phone(entry)
        panel_phones = {_phone_digits(link.text) for link in parse_links(snap.splitlines())
                        if link.text.casefold().startswith(('call phone number', 'phone:'))}
        if len(phone) != 10 or panel_phones != {phone}:
            return False
    street_required = (entry.get('source') in {'overture', 'foursquare'}
                       or (entry.get('street') and panel_street_addresses(snap)))
    if street_required and not verified_street:
        return False
    return panel_matches_target(entry['name'], entry['city'], snap, verified_street)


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

    # Final fallback: name plus street for duplicated or poorly indexed
    # businesses. The city remains present because the prior retry was not a
    # verified match.
    print("  retrying the search" + (" with the street address" if entry.get("street") else ""))
    pause(SEARCH_PAUSE_RANGE, "between Google searches")
    resolved, snap = search_google(
        tab, google_query(entry, with_street=True, with_city=True))
    resolved, snap = settle_local_panel(tab, name, entry["city"], resolved, snap)
    if panel_matches(resolved, snap):
        return resolved, snap

    return None


def organic_result_name_matches(name, title, city):
    # Breadcrumbs and slugs can mention the target even when the visible
    # business is different. Score the listing label before the metadata.
    title = re.sub(r'^Order Online\s*[|–—-]\s*', '', title, flags=re.I)
    label = re.split(r'https?://|›', title, maxsplit=1, flags=re.I)[0]
    label = re.split(r'\s+[-–—|]\s+|\s+(?:Delivery Menu|Menu Delivery)\b', label,
                     maxsplit=1, flags=re.I)[0]
    label = re.sub(r'^Order\s+', '', label, flags=re.I)
    words, expected = name_words(label), name_words(name)
    if expected and any(words[i:i+len(expected)] == expected for i in range(len(words)-len(expected)+1)):
        return True
    return name_matches(name, label, city)


def panel_field_links(lines, fields):
    """Links within one labelled panel field, including a nested list of links."""
    for i, line in enumerate(lines):
        label = re.fullmatch(r'\s*- text: "([^"]+):"', line)
        if not label or label[1].casefold() not in fields:
            continue
        depth = _indent(line)
        end = i + 1
        while end < len(lines):
            sibling = lines[end]
            if sibling.strip() and (_indent(sibling) < depth or re.fullmatch(r'\s*- text: "[^"]+:"', sibling)):
                break
            end += 1
        yield from parse_links(lines[i + 1:end])


def storefront_path_matches(platform, url):
    path = urllib.parse.urlsplit(url).path.rstrip('/')
    return any(path.startswith(prefix) for prefix in STOREFRONT_PATHS[platform])


def storefront_address_matches(entry, url, snap):
    header = re.split(r'\b(?:nearby restaurants|other locations|you may also like)\b', snap,
                      maxsplit=1, flags=re.I)[0]
    slug = urllib.parse.unquote(urllib.parse.urlsplit(url).path.rstrip('/').rsplit('/', 1)[-1]).replace('-', ' ')
    names = [slug, *re.findall(r'^\s*- heading "([^"]+)"', header, re.M)]
    street, city = entry.get('street', ''), entry.get('city', '')
    return (any(organic_result_name_matches(entry['name'], label, city) for label in names)
            and any(address_in_text(street, city, text, allow_street_type_conflict=True,
                                    expected_zip=branch_zip(entry))
                    for text in (header, organic_snippet(header.splitlines()))))


def address_with_zip_matches(entry, snap):
    """Corroborate a street with the catalog ZIP when a store page omits its city."""
    postcode = branch_zip(entry)
    city, street = entry.get('city', ''), entry.get('street', '')
    if not postcode or not city or not street:
        return False
    text = organic_snippet(snap.splitlines())
    text = re.sub(r'(?:,\s*)?(?:MI\s+)?\b' + re.escape(postcode) + r'(?:-\d{4})?\b',
                  lambda _: ', ' + city + ', MI ' + postcode, text, flags=re.I)
    return address_in_text(street, city, text)


def branch_ordering_result(channel, title, snippet, name, street, city):
    """Require the branch's own heading; snippets can advertise nearby branches."""
    if not street or not city or ''.join(name_words(name)) != channel.split('.')[0]:
        return False
    fields = re.split(r'\s+[/|–—-]\s+', title)
    snippet = re.split(r'\b(?:Missing:|Must include:|Show results with:)', snippet, maxsplit=1, flags=re.I)[0]
    return (city.casefold() in {field.casefold() for field in fields}
            and any(compare_streets(street, field, city=city).supports_branch() for field in fields)
            and bool(re.search(r'\b(?:order (?:pickup|pick up|delivery|ahead|now)|online ordering|'
                               r'order(?:ing|ed)?\b[^.!?…]*?\bonline)\b', snippet, re.I)))


def unavailable_marketplace_listing(text, platform):
    """Recognize a listing explicitly removed from this marketplace."""
    if platform not in {'Grubhub', 'Seamless'}:
        return False
    return bool(re.search(r'\bnot\s+available\s+on\s+' + re.escape(platform) + r'\s+anymore\b',
                          text, re.I))


def organic_provider_observations(snap: str, name: str = '', *, city: str = '', street: str = '', expected_zip: str = '',
                                  require_opaque_location: bool = True, ordering_leads=False, merchant_page=False) -> list[dict]:
    """Read provider domains, retaining opaque Google URLs as evidence only.

    A visible provider breadcrumb can establish presence when Google hides the
    destination in /goto. It cannot establish a full provider-store URL.
    """
    observations = []
    def includes(tokens, expected):
        return bool(expected) and any(tokens[i:i+len(expected)] == expected
                                      for i in range(len(tokens)-len(expected)+1))
    city_tokens = _street_tokens(city)
    expected_words = name_words(name) if ordering_leads else ()
    address_tokens = _street_tokens(re.split(r'\b(?:ste|suite|unit|apt)\b', street, flags=re.I)[0])
    if not address_tokens or not address_tokens[0][0].isdigit():
        address_tokens = []
    lines = snap.splitlines()
    reservation_links = {(link.ref, link.url) for link in panel_field_links(lines, {'reservations'})}
    panel_links = {(link.ref, link.url) for link in panel_field_links(lines, {'menu', 'order'})}
    for link in parse_links(lines):
        if (link.ref, link.url) in reservation_links:
            continue
        if (not ordering_leads and 'grubhub.com' in (link.url+' '+link.text).casefold()
                and re.search(r'(?:/|›\s*)chains(?:/|\b)', link.url+' '+link.text, re.I)):
            continue
        if ('doordash.com' in (link.url+' '+link.text).casefold()
                and re.search(r'(?:/|›\s*)products(?:/|\b)', link.url+' '+link.text, re.I)):
            continue
        if ('grubhub.com' in (link.url+' '+link.text).casefold()
                and (re.search(r'(?:/|›\s*)reviews(?:/|\b)', link.url+' '+link.text, re.I)
                     or re.search(r'\breviews\s*[-–—|]', link.text, re.I))):
            continue
        google_wrapper = is_google_order_redirect(link.url)
        target = google_link_destination(link.url)
        target_parts = urllib.parse.urlsplit(target)
        if merchant_page and re.search(r'(?:^|/)catering(?:/|$)', target_parts.path, re.I):
            continue
        if (domain_of(target) == 'tables.toasttab.com'
                or (domain_of(target).endswith('doordash.com') and target_parts.path.startswith('/products/'))
                or (domain_of(target).endswith('grubhub.com') and '/reviews' in target_parts.path.lower())
                or (not ordering_leads and domain_of(target).endswith('grubhub.com')
                    and target_parts.path.lower().startswith('/chains/'))):
            continue
        platform = ordering_platform(target) if target.startswith(('https://', 'http://')) else None
        if platform in DELIVERLOGIC_STOREFRONTS and (
                not target_parts.path.startswith(('/order/restaurant/', '/glue/express/'))
                or (name and not organic_result_name_matches(name, link.text, city))):
            continue
        kind = 'decoded_google_result_url' if google_wrapper and target else 'direct_provider_url'
        visible_domain = ''
        shown = ''
        if google_wrapper and not target:
            visible = re.findall(r'https?://[^\s"<>›]+', link.text)
            shown = visible[-1].rstrip('.,;') if visible else ''
        source = target or shown
        host = domain_of(source)
        channel = BRANCH_ORDERING_HOSTS.get(host)
        vendor = platform
        if shown:
            vendor = ordering_platform(shown, host_hint=True)
        route_vendor = storefront(source, host_hint=True)
        if route_vendor and not vendor:
            if not ordering_leads:
                continue
            vendor = route_vendor
        if channel or vendor in STOREFRONT_PATHS or route_vendor:
            card = organic_result_content(lines, link.line_index, link)
            if not card:
                continue
            title, snippet, _ = card
            if unavailable_marketplace_listing(title + ' ' + snippet, vendor):
                continue
            if channel:
                if not branch_ordering_result(channel, title, snippet, name, street, city):
                    continue
                if target:
                    slug = urllib.parse.unquote(target_parts.path.rstrip('/').rsplit('/', 1)[-1])
                    if not compare_streets(street, slug.replace('-', ' '), city=city).supports_branch():
                        continue
                platform, identity = channel, 'organic_branch_location'
            else:
                if (not name or not organic_result_name_matches(name, title, city)
                        or vendor in STOREFRONT_PATHS and target and not storefront_path_matches(vendor, target)):
                    continue
                matched = address_in_text(street, city, title + ' ' + snippet,
                                          allow_street_type_conflict=True, expected_zip=expected_zip)
                # A signed Cash App (or similar) card may only expose the host.
                # Verify the actual checkout path before counting that result.
                if route_vendor and storefront(source) != vendor:
                    matched = False
                if not matched and not ordering_leads:
                    continue
                platform, identity = vendor, 'organic_result_address' if matched else ''
            observations.append(dict(platform=platform, target_url=target, method='google_organic_result',
                                     result_url=link.url, title=link.text, visible_domain=host if shown else '',
                                     evidence_kind=kind if target else 'visible_provider_domain_opaque_google_redirect',
                                     identity=identity))
            continue
        if not platform and google_wrapper and name:
            if not organic_result_name_matches(name, link.text, city):
                # A provider's explicit order result may use the venue's other name.
                # This is only a navigation lead. The landing page must identify the branch.
                if not ordering_leads or not re.search(r'›\s*order\b|\border online\b', link.text, re.I):
                    continue
                label_words = name_words(link.text.split('https://', 1)[0])
                if not any(includes(label_words, pair) for pair in zip(expected_words, expected_words[1:])):
                    continue
            # The final displayed URL is Google's source breadcrumb. Merely
            # mentioning a provider/review without that URL is insufficient.
            if domain_of(shown) == 'tables.toasttab.com':
                continue
            platform = vendor
            if platform in DELIVERLOGIC_STOREFRONTS and not re.search(
                    r'›\s*(?:order|glue)\b|\border online\b|\bdelivery menu\b', link.text, re.I):
                continue
            location_tokens = _street_tokens(link.text)
            location_matches = includes(location_tokens, city_tokens) or includes(location_tokens, address_tokens)
            if platform and (location_matches or not require_opaque_location):
                visible_domain = domain_of(shown)
                target = ''
                kind = 'visible_provider_domain_opaque_google_redirect'
            else:
                platform = None
        if platform:
            if merchant_page:
                method = 'merchant_website'
            elif (link.ref, link.url) in panel_links:
                method = 'google_sidebar'
            else:
                # A link elsewhere on Google (images, carousels, etc.) is not an
                # ordering result. The chooser is handled separately by chooser().
                card = organic_result_content(lines, link.line_index, link)
                if not card or unavailable_marketplace_listing(card[0] + ' ' + card[1], platform):
                    continue
                method = 'google_organic_result'
            observations.append({'platform':platform, 'target_url':target, 'method':method,
                                 'result_url':link.url, 'title':link.text,
                                 'visible_domain':visible_domain, 'evidence_kind':kind})
    return observations


def is_storefront_observation(row):
    url = row.get('target_url') or 'https://' + (row.get('visible_domain') or '')
    return bool(row['platform'] and storefront(url, host_hint=True) == row['platform'])


def organic_ordering_links(snap: str, name: str = '', *, city: str = '', street: str = '') -> tuple[str, str, str]:
    """(doordash_url, pos_url, pos_platform) from the organic search results."""
    dd_url = pos_url = pos_platform = ""
    for observed in organic_provider_observations(snap, name, city=city, street=street):
        target = observed['target_url']
        if not dd_url and target and is_doordash_platform(target):
            dd_url = target
        platform = observed['platform'] if observed['platform'] in DIRECT_PROVIDERS else ''
        if platform and (not pos_platform or (not pos_url and target)):
            pos_url, pos_platform = target, platform
    return dd_url, pos_url, pos_platform


def organic_platforms(snap: str, name: str = '', *, city: str = '', street: str = '', merchant_page=False) -> list[str]:
    """Ordering platforms named anywhere in the organic results.

    Restaurants without a Google ordering chooser can still be on marketplaces
    or a POS — La-Shish has no chooser but a Grubhub listing and its own
    ordering site. Recording an empty provider list for them would undercount
    every platform's share, so the organic results are harvested instead.
    """
    return list(dict.fromkeys(row['platform'] for row in organic_provider_observations(
        snap, name, city=city, street=street, merchant_page=merchant_page)))


def address_matched_organic_listings(entry: dict, snapshot: str) -> list[dict]:
    """Verify listing identity independently of a Google business panel."""
    name = _street_tokens(entry['name'])
    street, city = entry.get('street', ''), entry.get('city', '')
    if not name or not parse_street(street, city).number or not city:
        return []

    def contains(tokens, phrase):
        return any(tokens[i:i + len(phrase)] == phrase for i in range(len(tokens)))

    observations = [row for row in organic_provider_observations(
        snapshot, entry['name'], city=city, street=street, expected_zip=branch_zip(entry),
        require_opaque_location=False) if row['method'] == 'google_organic_result']
    listings = {(row['platform'], row['result_url']): row for row in observations if row.get('identity')}
    by_url = {row['result_url']: row for row in observations
              if not row.get('identity') and organic_result_name_matches(entry['name'], row['title'], entry['city'])}
    lines = snapshot.splitlines()
    for link in parse_links(lines):
        observation = by_url.get(link.url)
        if not observation:
            continue
        card = organic_result_content(lines, link.line_index, link)
        if card is None:
            continue
        _, snippet, block = card
        title = observation['title'].split('https://', 1)[0]
        identity = ''
        if any(address_in_text(street, city, text, allow_street_type_conflict=True,
                               expected_zip=branch_zip(entry)) for text in (title, snippet)):
            identity = 'organic_result_address'
        elif (phone := branch_phone(entry)) and any(_phone_digits(p) == phone for p in BRANCH_PHONE_RE.findall(snippet)):
            # Some results put only the street address in the heading and the branch phone in the snippet.
            heading = next((m[1] for line in block if (m := re.match(r'^\s*- heading "([^"]+)" \[level=3\]', line))), '')
            if any(compare_streets(street, part, city=city).supports_branch()
                   for part in re.split(r'\s+[-–—|]\s+', heading)):
                identity = 'organic_result_street_phone'
        # Only the card's own destination may supply an address. A bare
        # Google redirect cannot borrow a URL from another part of the page.
        if not identity and observation.get('target_url'):
            path = urllib.parse.unquote(urllib.parse.urlsplit(observation['target_url']).path)
            slug = re.sub(r'(?<!\d)-|-(?!\d)', ' ', path)
            if contains(_street_tokens(path), name) and address_in_text(street, city, slug):
                identity = 'organic_result_url_address'
        if identity:
            listings.setdefault((observation['platform'], observation['result_url']),
                                {**observation, 'identity': identity})
    return [listings[key] for key in sorted(listings)]


def provider_observation(platform, method, search_url, source_url, label, link_url, **details):
    search = urllib.parse.urlsplit(search_url)
    params = urllib.parse.parse_qs(search.query)
    offset = params.get('start', ['0'])[0]
    if search.path == '/search' and params.get('q') and offset.isascii() and offset.isdigit():
        details['search_page'] = int(offset) // 10 + 1
    return dict(platform=provider_key(platform), method=method, query=params.get('q', [''])[0],
                search_url=search_url, source_url=source_url, label=label, link_url=link_url,
                **{key: value for key, value in details.items() if value})


def record_from_address_matched_listings(entry: dict, listings: list[dict], *, checked_at=None, search_url='') -> Record:
    platforms = sorted({row['platform'] for row in listings})
    dd = next((row for row in listings if row['platform'] == 'DoorDash'), {})
    pos = next((row for row in listings if row['platform'] in DIRECT_PROVIDERS), {})
    return Record(name=entry['name'], city=entry['city'], result='organic_links_only',
                  providers=platforms, platforms=platforms, doordash=bool(dd),
                  doordash_url=dd.get('target_url', ''), pos=pos.get('platform'),
                  pos_url=pos.get('target_url', ''), pos_identified=bool(pos),
                  osm_id=entry['id'], checked_at=checked_at or now(),
                  provider_observations=[provider_observation(
                      row['platform'], 'google_organic_result', search_url, search_url,
                      row['title'], row['result_url'], target_url=row['target_url'], identity=row['identity'])
                      for row in listings],
                  note='Name and street address matched in organic provider listings. '
                       'Google panel and current orderability unverified.')


def merge_locations_organic(record, entry, snapshot, search_url):
    if record.result in {'permanently_closed', 'temporarily_closed', 'resolution_failed'}:
        return []
    listings = address_matched_organic_listings(entry, snapshot)
    if listings:
        organic = record_from_address_matched_listings(entry, listings, search_url=search_url)
        record.platforms = sorted(set(record.platforms) | set(organic.platforms))
        record.providers = sorted(set(record.providers) | set(organic.providers))
        record.doordash |= organic.doordash
        record.doordash_url = record.doordash_url or organic.doordash_url
        if organic.pos and not record.pos:
            record.pos, record.pos_url, record.pos_identified = organic.pos, organic.pos_url, True
        record.add_provider_sources(dict(row, platform=name) for name, sources in organic.provider_sources.items()
                                    for row in sources)
    return listings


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


def business_website(snap: str, name: str = "", *, page_url: str = "https://www.google.com/",
                     catalog_website: str = "") -> str:
    return business_website_candidate(snap, name, page_url=page_url, catalog_website=catalog_website)[0]


def business_website_candidate(snap, name, *, page_url, catalog_website):
    """Prefer the Website control, then the catalog, then a name token in a result hostname."""
    links = parse_links(snap.splitlines())
    for link in links:
        if link.text.casefold() == "website" and (target := google_navigation_url(link.url, page_url)):
            return target, 'google_sidebar'
    if external_url(catalog_website):
        return catalog_website, 'catalog'
    if not name:
        return "", ""
    tokens = {t for t in normalize(name) if len(t) >= 4}
    if not tokens:
        return "", ""
    for link in links:
        target = google_link_destination(link.url)
        if not target and is_google_order_redirect(link.url):
            # The result breadcrumb can identify the merchant while the href is signed.
            shown = re.findall(r'https?://[^\s"<>›]+', link.text)
            target = external_url(shown[-1]) if shown else ''
        if not target:
            continue
        host = domain_of(target)
        if not host or "google" in host or "gstatic" in host:
            continue
        if any(host == d or host.endswith("." + d) for d in NOT_OWN_SITE):
            continue
        if match_domain(target, MARKETPLACE_DOMAINS) or storefront(target, host_hint=True) in ROUTE_PROVIDERS:
            continue
        flat = re.sub(r"[^a-z0-9]", "", host.rsplit(".", 1)[0])
        if any(t in flat for t in tokens):
            return google_navigation_url(link.url, page_url), 'search_result_hostname'
    return "", ""


def organic_homepage_candidates(snap, name, city, page_url):
    """Yield merchant website leads from result cards, each subject to a landing-page check."""
    lines = snap.splitlines()
    tokens = {token for token in normalize(name) - normalize(city) if len(token) >= 4}
    for link in parse_links(lines):
        card = organic_result_content(lines, link.line_index, link)
        navigation = google_navigation_url(link.url, page_url)
        if not card or not navigation:
            continue
        shown = re.findall(r'https?://[^\s"<>›]+', link.text)
        destination = google_link_destination(link.url) or (external_url(shown[-1]) if shown else '')
        host = domain_of(destination)
        if (not host or 'google' in host or 'gstatic' in host
                or any(host == excluded or host.endswith('.' + excluded) for excluded in NOT_OWN_SITE)
                or ordering_platform(destination, host_hint=True)):
            continue
        flat = re.sub(r'[^a-z0-9]', '', host.rsplit('.', 1)[0])
        if organic_result_name_matches(name, card[0], city) or any(token in flat for token in tokens):
            yield navigation, canonical_url(destination)


@lru_cache(maxsize=1)
def ordering_surface_script():
    return (ROOT/'external-data/scripts/discovery_ordering_surface.js').read_text()


ORDER_LINK_LABELS = {'order online', 'order online here', 'order now', 'order here', 'start order', 'order',
                     'order pickup', 'order pick up', 'start your order', 'start my order', 'order ahead',
                     'order to-go', 'order to go', 'see menu & order', 'online ordering'}


def is_order_label(text):
    label = text.strip().casefold()
    return label in ORDER_LINK_LABELS or bool(re.match(r'^order online (?:from|at) \d+\b', label))


def merchant_link_url(landed: str, href: str) -> str:
    href = href.strip()
    if len(href) >= 2 and href[0] in {'"', "'"} and href[-1] == href[0]:
        href = href[1:-1]  # Quoted fragment hrefs occur in the accessibility snapshot.
    url = external_url(urllib.parse.urljoin(landed, href)) if href and href != '#' else ''
    return '' if url.endswith('#') else url


def readable_merchant_content(url: str, snap: str) -> str | None:
    """Return public merchant content, or None when human verification prevents inspection."""
    if not is_bot_check(url, snap):
        return snap
    lines = snap.splitlines()
    outside = []
    i = 0
    while i < len(lines):
        if re.match(r'\s*- (?:iframe\b|form "[^"]*\b(?:newsletter|rewards|contact|sign[ -]?up|email club)\b)',
                    lines[i], re.I):
            end = _subtree_end(lines, i)
            if is_bot_check('', '\n'.join(lines[i:end])):
                i = end
                continue
        outside.append(lines[i])
        i += 1
    public = '\n'.join(outside)
    if is_bot_check(url, public):
        return None
    for link in parse_links(outside):
        label = link.text.strip().casefold()
        if (is_order_label(label) or label in {'menu', 'our menu'}) and merchant_link_url(url, link.url):
            return public
    return None


def visit_external_link(tab: "Tab", url: str, diagnostics=None, *, report_snapshot_timeout=False) -> tuple[str, str]:
    """Follow in the existing browser session and return the actual landing page."""
    def failed(reason):
        if diagnostics is not None:
            diagnostics['failure_reason'] = reason
        return '', ''

    try:
        tab.load(url)
        pause(EXTERNAL_SITE_PAUSE_RANGE, "site load")
        landed, snap = tab.snapshot()
        if is_google_order_redirect(url) and is_google_url(landed):
            def settled(value):
                dest, text = value
                return not is_google_order_redirect(dest) or 'redirect notice' in text.casefold() or is_bot_check(dest, text)
            landed, snap = poll_until(tab.snapshot, ready=settled).value
            if is_google_url(landed) and is_bot_check(landed, snap):
                wait_out_bot_check(tab)
                landed, snap = tab.snapshot()
            if is_google_url(landed) and 'redirect notice' in snap.casefold():
                # Google's notice displays the outbound URL as its link text.
                onward = next((link.url for link in parse_links(snap.splitlines())
                               if external_url(link.url) and link.text == link.url), '')
                if onward:
                    tab.load(onward)
                    landed, snap = tab.snapshot()
        if (external_url(landed) and 'performing security verification' in snap.casefold()
                and 'cloudflare' in snap.casefold()):
            def verification_finished(value):
                dest, text = value
                return not (external_url(dest) and 'performing security verification' in text.casefold()
                            and 'cloudflare' in text.casefold())
            landed, snap = poll_until(tab.snapshot, ready=verification_finished,
                                      timeout_s=CLOUDFLARE_WAIT_SECONDS, poll_s=1.0).value
    except (CamofoxDown, TabOpenError, BotCheckError):
        raise
    except SnapshotTimeout:
        if report_snapshot_timeout:
            raise
        return failed('snapshot_timeout')
    except RuntimeError as error:
        timed_out = re.search(r'timeout|timed out|HTTP 504\b', str(error), re.I)
        return failed('browser_timeout' if timed_out else 'browser_error')
    if external_url(landed):
        return landed, snap
    return failed('remained_on_google' if is_google_url(landed) else 'no_external_destination')


def inspect_first_party_site(tab: "Tab", url: str, *, observe=None) -> tuple[bool, str, str]:
    """Visit the restaurant's own site to see whether it takes orders.

    Google's chooser does not list ordering that lives only on the restaurant's
    own domain — an Owner-powered site is invisible to the search page — so the
    site itself is the only place that evidence exists. Returns
    (takes_orders, platform, ordering_url).
    """
    landed, snap = visit_external_link(tab, url)
    content = readable_merchant_content(landed, snap) if landed else None
    if content is None:
        return False, "", ""
    result = first_party_ordering(landed, content)
    if observe:
        observe(landed, content, result)
    return result


def merchant_branch_content(snapshot, entry):
    """On a locations directory, inspect ordering links inside the matching branch section."""
    # Location cards in merchant directories commonly have a heading, street
    # and Order Now link. Keep ordinary single-venue menus intact.
    sections = re.split(r'(?=^\s*- heading ")', snapshot, flags=re.M)
    address_line = re.compile(r'\b\d{1,6}\s+[\w .’\'-]+?\b(?:rd|road|st|street|ave|avenue|blvd|drive|dr|hwy|highway)\b', re.I)
    locations = [section for section in sections
                 if address_line.search(section) and any(is_order_label(link.text)
                                                         for link in parse_links(section.splitlines()))]
    if len(locations) < 2:
        return snapshot
    return '\n'.join(section for section in locations if address_in_text(
        entry.get('street', ''), entry.get('city', ''), section))


def merchant_branch_identity(entry, landed, content):
    """Corroborate a merchant site's name and location from its own content."""
    city, street = entry.get('city', ''), entry.get('street', '')
    lines = content.splitlines()
    links = parse_links(lines)
    prose = organic_snippet(lines)
    labels = [prose, *re.findall(r'^\s*- (?:heading|img) "([^"]+)"', content, re.M)]
    host_name = re.sub(r'[^a-z0-9]', '', domain_of(landed).rsplit('.', 1)[0])
    name = ''.join(name_words(entry['name']))
    if not ((name and name in host_name)
            or any(organic_result_name_matches(entry['name'], label, city) for label in labels)):
        return ''
    link_labels = [link.text for link in links]
    if any(address_in_text(street, city, text, allow_street_type_conflict=True, expected_zip=branch_zip(entry))
           for text in (content, prose, *link_labels)):
        return 'merchant_website_address'
    point = entry.get('point')
    if not isinstance(point, (tuple, list)) or len(point) != 2 or not all(isinstance(value, (float, int)) for value in point):
        return ''
    for link in links:
        # A merchant's directions link can identify the branch even if its printed street has a typo.
        parts = urllib.parse.urlsplit(link.url)
        if parts.hostname != 'maps.google.com':
            continue
        destination = urllib.parse.parse_qs(parts.query).get('daddr', [''])[0]
        if not re.fullmatch(r'-?\d+\.\d+\s*,\s*-?\d+\.\d+', destination):
            continue
        if all(abs(observed - expected) <= 0.0001
               for observed, expected in zip(map(float, destination.split(',')), point)):
            return 'merchant_website_directions'
    return ''


def first_party_ordering(landed: str, snap: str) -> tuple[bool, str, str]:
    links = parse_links(snap.splitlines())
    order_links = [(link.text.strip().casefold(), url) for link in links
                   if is_order_label(link.text)
                   and (url := merchant_link_url(landed, link.url))]
    # A location page can also carry a chain-wide Order button in its header.
    ordering_url = ''
    if order_links:
        _, ordering_url = max(order_links, key=lambda pair: (
            branch_checkout_url(pair[1], order_link=True), pair[0] in {'order pickup', 'order pick up'},
            urllib.parse.urldefrag(pair[1])[0] != urllib.parse.urldefrag(landed)[0]))
    hosted = storefront(ordering_url)
    if hosted:
        return True, hosted, ordering_url
    order_platform = ordering_platform(ordering_url)
    if order_platform not in DIRECT_PROVIDERS:
        order_platform = None
    if order_platform and (order_platform not in STOREFRONT_PATHS or storefront_path_matches(order_platform, ordering_url)):
        return True, order_platform, ordering_url

    # A checkout may be labelled with the restaurant or the pickup location.
    for link in links:
        url = merchant_link_url(landed, link.url)
        if provider := storefront(url):
            return True, provider, url
    if provider := storefront(landed):
        return True, provider, landed

    if ordering_url and related_merchant_hosts(landed, ordering_url):
        for link in links:
            label = link.text.strip().lower()
            host = domain_of(link.url)
            if host == 'owner.com' and (label == 'powered by owner' or
                    urllib.parse.parse_qs(urllib.parse.urlsplit(link.url).query).get('utm_medium') == ['powered-by']):
                return True, 'Owner', ordering_url
            known = match_domain(link.url, POS_DOMAINS)
            if known and label == 'powered by ' + known.casefold():
                return True, known, ordering_url
            if host == 'zay-os.com' and label == 'powered by zay-os':
                return True, 'Zay-OS', ordering_url
        if ('Powered by Dinevate' in snap and
                re.match(r'/restaurants/[a-z0-9_-]+/online-order(?:/|$)', urllib.parse.urlsplit(ordering_url).path, re.I)):
            return True, 'Dinevate US', ordering_url

    if ordering_url:
        for link in links:
            if (link.text.strip().casefold() == 'powered by toast'
                    and domain_of(link.url) in {'toasttab.com', 'www.toasttab.com', 'toast.com', 'www.toast.com'}):
                return True, 'Toast', ordering_url

    return bool(ordering_url), '', ordering_url


def branch_checkout_url(url, *, order_link=False):
    """A checkout route with a store identifier, excluding generic rewards, menus and locators."""
    if not external_url(url):
        return False
    parts = urllib.parse.urlsplit(url)
    path = (parts.fragment[1:] if parts.fragment.startswith('/') else parts.path).strip('/').casefold()
    segments = path.split('/')
    checkout = bool(re.search(r'(?:^|[/_-])(?:order(?:ing)?|checkout|togo|to-go)(?:$|[/_-])', path))
    checkout |= (parts.hostname or '').split('.')[0].lower() in {'order', 'orders', 'ordering', 'togo'}
    if (not (checkout or order_link) or '//' in path or
            re.search(r'(?:^|/)(?:rewards|gift-?cards?|catering|loyalty|waitlist|store-search|locator)(?:/|$)', path)):
        return False
    if any(key.casefold() in {'store', 'storeid', 'location', 'locationid', 'merchantid', 'restaurantid'}
           and any(values) for key, values in urllib.parse.parse_qs(parts.query).items()):
        return True
    return any(bool(re.search(r'\d', segment)) or (
        i > 0 and segments[i - 1] in {'location', 'locations', 'store', 'stores', 'restaurant', 'restaurants', 'menu'}
        and segment not in {'', 'order', 'menu', 'search', 'all', 'near-me', 'pickup', 'delivery'})
        for i, segment in enumerate(segments))


def related_merchant_hosts(homepage, checkout):
    site = domain_of(homepage).removeprefix('locations.')
    host = domain_of(checkout)
    return bool(site and host and (host == site or host.endswith('.' + site) or site.endswith('.' + host)))



def inspect_merchant_homepage(tab, website, catalog_website='', *, observe=None, website_method=''):
    def visit(url, method):
        callback = (lambda landed, content, result: observe(method, landed, content, result)) if observe else None
        return inspect_first_party_site(tab, url, observe=callback)

    result = visit(website, website_method)
    if (not result[0] and is_google_order_redirect(website) and external_url(catalog_website)
            and not external_url(tab.current_url())):
        return visit(catalog_website, 'catalog')
    return result


@dataclass
class GoogleOrderingLinks:
    # Follow outbound links after all Google surfaces have been read, so navigating
    # the existing tab never discards a chooser or invalidates its native refs.
    targets: dict[tuple[str, str], bool] = field(default_factory=dict)
    observations: list[dict] = field(default_factory=list)
    redirect_sources: dict[tuple[str, str], list[dict]] = field(default_factory=dict)
    pending_homepage: tuple[str, str, str] | None = None
    search_results_collected: bool = False
    verified_homepage: str = ''

    def apply_homepage(self, tab, entry, record, website, method, search_url, *, verify_branch=False):
        takes_orders, platform, order_url = self.merchant_homepage(
            tab, entry, website, method, search_url, verify_branch=verify_branch)
        if not takes_orders:
            return False
        record.note += f" Its website linked to ordering at {domain_of(order_url)}."
        if self.pending_homepage and record.pos_identified and not platform:
            return True  # Preserve the identified organic POS when the homepage only supplies a domain.
        provider = platform or provider_key(domain_of(order_url))
        record.platforms = sorted(set(record.platforms) | {provider})
        record.providers = sorted(set(record.providers) | {provider})
        if not record.pos or platform:
            record.pos, record.pos_url = provider, canonical_url(order_url)
            record.pos_identified = platform in DIRECT_PROVIDERS
        return True

    def verify_homepage_candidates(self, tab, entry, record, pages, *, catalog_website='', tried_website=''):
        checked = {canonical_url(tried_website)} if tried_website else set()
        if external_url(catalog_website):
            self.apply_homepage(tab, entry, record, catalog_website, 'catalog', pages[0][0], verify_branch=True)
            checked.add(canonical_url(catalog_website))
        if self.verified_homepage:
            return
        for search_url, snapshot in pages:
            for candidate, identity in organic_homepage_candidates(snapshot, entry['name'], entry.get('city', ''), search_url):
                if identity in checked or canonical_url(candidate) in checked:
                    continue
                checked.add(identity)
                self.apply_homepage(tab, entry, record, candidate, 'google_organic_result', search_url, verify_branch=True)
                if self.verified_homepage:
                    return

    def checkout_provider(self, tab, landed, order_url, *, allow_navigation=True):
        host = domain_of(order_url)
        site = domain_of(landed)
        chooser = {row['platform'] for row in self.observations
                   if row['method'] in {'google_chooser', 'google_locations_chooser'}}
        for label in chooser:
            if label.casefold().endswith(' ordering channel'):
                domain = ''.join(name_words(label.casefold().removesuffix(' ordering channel'))) + '.com'
                if host == 'order.' + domain and (site == domain or site.endswith('.' + domain)):
                    return label, 'named_merchant_checkout'

        if not hasattr(tab, 'checkout_asset_hosts'):
            return '', ''
        if host != site:
            # A merchant can link its hosted checkout from a separate marketing
            # site. Only inspect that same merchant's order subdomain and only
            # to corroborate a vendor already identified by its pickup chooser.
            if not allow_navigation or host != 'order.' + site or not chooser.intersection({'Toast', 'Menufy'}):
                return '', ''
            landed, snap = visit_external_link(tab, order_url)
            if domain_of(landed) != host or readable_merchant_content(landed, snap) is None:
                return '', ''
        hosts = tab.checkout_asset_hosts(landed)
        processors = {'checkout.menufy.com': 'Menufy', 'payments.toasttab.com': 'Toast'}
        signals = processors.keys() & hosts
        if len(signals) == 1:
            signal, = signals
            return processors[signal], signal
        if not signals and host.startswith('order.') and 'Toast' in chooser and 'toast.fides-cdn.ethyca.com' in hosts:
            return 'Toast', 'pickup_chooser_and_toast_checkout_asset'
        return '', ''

    def merchant_homepage(self, tab, entry, website, method, search_url, *, verify_branch=False):
        detected = None
        def observe(via, landed, content, result):
            nonlocal detected
            scoped = merchant_branch_content(content, entry)
            branch_identity = ''
            if verify_branch:
                branch_identity = merchant_branch_identity(entry, landed, scoped)
                if not branch_identity:
                    detected = False, '', ''
                    return False
                self.verified_homepage = landed
            directory = scoped != content
            if directory:
                content = scoped
                result = first_party_ordering(landed, scoped)
                detected = result
            links = parse_links(content.splitlines())
            for link in links:
                target = merchant_link_url(landed, link.url)
                if vendor := storefront(target):
                    self.observations.append(provider_observation(
                        vendor, 'merchant_website', search_url, landed, link.text, link.url,
                        target_url=target, website_found_via=via, identity='hosted_ordering_route'))
            for row in organic_provider_observations(content, entry['name'], city=entry.get('city', ''),
                                                     street=entry.get('street', ''), merchant_page=True):
                if row['platform'] == 'Owner' and result[1] != 'Owner':
                    continue
                if row['platform'] == result[1] and row['target_url'] == result[2]:
                    continue  # The checkout observation carries the same link and its verification details.
                self.observations.append(provider_observation(
                    row['platform'], 'merchant_website', search_url, landed, row['title'],
                    row['result_url'], target_url=row['target_url'], website_found_via=via))
            takes_orders, platform, order_url = result
            signal = ''
            checkout_access = ''
            source = landed
            followed_checkout = False
            if not directory and hasattr(tab, 'ordering_surfaces'):
                surfaces = tab.ordering_surfaces(landed)
                if len(surfaces) == 1 and (platform or order_url and not related_merchant_hosts(landed, order_url)):
                    # A merchant can embed its own ordering app alongside an external order button.
                    widget = surfaces[0]
                    widget_url = widget.get('url') or landed
                    self.observations.append(provider_observation(
                        widget['provider'], 'merchant_website', search_url, landed, 'Embedded ordering',
                        widget_url, target_url=widget_url, website_found_via=via, identity=widget['evidence'],
                        checkout_access=widget.get('checkout_access')))
                if (not platform and not surfaces and order_url and related_merchant_hosts(landed, order_url)
                        and urllib.parse.urldefrag(landed)[0] != urllib.parse.urldefrag(order_url)[0]):
                    followed_checkout = True
                    dest, page = visit_external_link(tab, order_url)
                    page = readable_merchant_content(dest, page) if dest else None
                    if page is not None:
                        if vendor := storefront(dest):
                            platform, signal, order_url, source = vendor, 'resolved_ordering_route', dest, dest
                        elif related_merchant_hosts(landed, dest):
                            source = dest
                            surfaces = tab.ordering_surfaces(dest)
                            if not surfaces:
                                scoped = merchant_branch_content(page, entry)
                                _, platform, nested_url = first_party_ordering(dest, scoped)
                                if platform and not address_in_text(entry.get('street', ''), entry.get('city', ''), scoped):
                                    platform = ''
                                if platform:
                                    order_url = nested_url
                                    signal = 'checkout_page_ordering_link'
                if len(surfaces) == 1 and not platform and (not order_url or related_merchant_hosts(landed, order_url)):
                    platform, signal = surfaces[0]['provider'], surfaces[0]['evidence']
                    checkout_access = surfaces[0].get('checkout_access')
                    takes_orders, order_url = True, surfaces[0].get('url') or order_url or source
            if takes_orders:
                if not platform:
                    platform, signal = self.checkout_provider(tab, source, order_url, allow_navigation=not followed_checkout)
                link = next((link for link in links if merchant_link_url(landed, link.url) == order_url), None)
                self.observations.append(provider_observation(
                    platform or domain_of(order_url), 'merchant_website', search_url, source,
                    link.text if link else 'Ordering surface', link.url if link else order_url,
                    target_url=order_url, website_found_via=via, identity=signal or branch_identity,
                    branch_identity=branch_identity, checkout_access=checkout_access))
                detected = True, platform, order_url

        catalog_fallback = '' if verify_branch else entry.get('website', '')
        result = inspect_merchant_homepage(tab, website, catalog_fallback, observe=observe, website_method=method)
        return detected if detected is not None else result

    def remember(self, vendor, href, page_url, *, verify_branch=False, observation=None):
        url = google_navigation_url(href, page_url)
        if not vendor or not url:
            return
        key = (vendor, url)
        self.targets[key] = self.targets.get(key, True) and verify_branch
        if observation:
            self.redirect_sources.setdefault(key, []).append(observation)

    def chooser(self, links, page_url, *, search_url=None, control='', mode='', method='google_chooser'):
        for link in links:
            if not google_navigation_url(link.url, page_url):
                continue
            vendor = canonical_platform(link.url, link.text)
            row = provider_observation(vendor, method, search_url or page_url, page_url, link.text,
                                       link.url, target_url=google_link_destination(link.url), control=control, mode=mode)
            self.observations.append(row)
            if is_google_order_redirect(link.url) and not google_link_destination(link.url):
                self.remember(vendor, link.url, page_url, observation=row)

    def panel(self, snap, page_url, entry):
        if self.search_results_collected:
            # The fleet already read the organic cards. Only the branch picker
            # should supply additional Google destinations for this listing.
            return
        for link in panel_field_links(snap.splitlines(), {'menu', 'order'}):
            if re.fullmatch(r'[\w.-]+\.[a-z]{2,}', link.text, re.I):
                host_url = 'https://' + link.text
                vendor = ordering_platform(google_link_destination(link.url) or host_url)
                if vendor:
                    row = provider_observation(vendor, 'google_sidebar', page_url, page_url, link.text,
                                               link.url, target_url=google_link_destination(link.url))
                    self.observations.append(row)
                    self.remember(vendor, link.url, page_url, observation=row)
        self.organic_results(snap, page_url, entry)

    def organic_results(self, snap, page_url, entry, *, matched_listings=None):
        """Queue result cards without borrowing panel fields from other branches."""
        args = dict(city=entry.get('city', ''), street=entry.get('street', ''), expected_zip=branch_zip(entry))
        confirmed = (organic_provider_observations(snap, entry['name'], **args)
                     if matched_listings is None else matched_listings)
        # Toast Local profiles can be informational or reservation-only.
        # Inspect the restaurant page before crediting an ordering provider.
        confirmed = [row for row in confirmed if not (
            row['platform'] == 'Toast' and row.get('method') == 'google_organic_result'
            and domain_of(row.get('target_url') or 'https://' + row.get('visible_domain', '')) == 'toast.app'
            and not urllib.parse.urlsplit(row.get('target_url', '')).path.rstrip('/').endswith('/order'))]
        confirmed_urls = {o['result_url']: o for o in confirmed}
        def observation(row):
            return provider_observation(row['platform'], row['method'], page_url, page_url,
                                        row['title'], row['result_url'], target_url=row['target_url'],
                                        identity=row.get('identity'))
        self.observations.extend(observation(row) for row in confirmed)
        for row in organic_provider_observations(snap, entry['name'], require_opaque_location=False,
                                                 ordering_leads=True, **args):
            if row['platform'] in BRANCH_ORDERING_HOSTS.values():
                continue  # The branch heading and ordering text already identify this channel.
            if matched_listings is not None and (row['method'] != 'google_organic_result'
                    or not organic_result_name_matches(entry['name'], row['title'], args['city'])):
                continue
            proved = confirmed_urls.get(row['result_url'])
            if (matched_listings is not None or is_google_order_redirect(row['result_url'])
                    or row['platform'] in STOREFRONT_PATHS or is_storefront_observation(row)):
                target = proved.get('target_url') if proved else ''
                self.remember(row['platform'], target or row['result_url'], page_url,
                              verify_branch=not proved, observation=observation(proved or row))

    def apply_observations(self, record):
        for row in self.observations:
            if row.get('identity') and row['platform'] not in record.platforms:
                record.platforms.append(row['platform'])
                if row['platform'] not in record.providers:
                    record.providers.append(row['platform'])
        record.doordash = record.doordash or 'DoorDash' in record.platforms
        record.add_provider_sources(row for row in self.observations if row['platform'] in record.platforms)

    def finish(self, tab, entry, record):
        visits = []
        known = KNOWN_PROVIDERS
        self.apply_observations(record)
        picker_families = {PROVIDER_FAMILIES.get(row['platform'], row['platform']) for row in self.observations
                           if row.get('method') in {'google_chooser', 'google_locations_chooser'}
                           and row.get('mode', '') in {'Pickup', ''}}
        for (vendor, url), verify_branch in sorted(self.targets.items(), key=lambda pair: pair[1]):
            if verify_branch and PROVIDER_FAMILIES.get(vendor, vendor) in picker_families:
                continue
            is_pos = vendor in DIRECT_PROVIDERS
            if not verify_branch and vendor in known and vendor not in record.platforms:
                record.platforms.append(vendor)
                if vendor not in record.providers:
                    record.providers.append(vendor)
            merchant = vendor.casefold() == 'business website' or (
                '.' in vendor and (not record.pos or record.pos == vendor) and not record.pos_identified)
            need_pos = not record.pos_url and (merchant or (is_pos and (not record.pos_identified or record.pos == vendor)))
            need_dd = vendor == 'DoorDash' and not record.doordash_url
            need_identity = verify_branch and vendor not in record.platforms
            if not (need_pos or need_dd or need_identity):
                continue
            landed = google_link_destination(url)
            address_match_method = 'landing_page_address'
            if not landed or verify_branch:
                visit = {'provider': vendor, 'source_url': url, 'required_address_check': verify_branch}
                started = time.monotonic()
                landed, snap = visit_external_link(tab, url, visit)
                visit['elapsed_seconds'] = round(time.monotonic() - started, 2)
                matched = True
                if verify_branch:
                    if vendor == 'Grubhub' and domain_of(landed).endswith('grubhub.com') and '/food/' in urllib.parse.urlsplit(landed).path:
                        candidates = []
                        for link in parse_links(snap.splitlines()):
                            target = merchant_link_url(landed, link.url)
                            parts = urllib.parse.urlsplit(target)
                            segments = parts.path.strip('/').split('/')
                            if (not domain_of(target).endswith('grubhub.com') or len(segments) != 3
                                    or segments[0] != 'restaurant'):
                                continue
                            slug = urllib.parse.unquote(segments[1]).replace('-', ' ')
                            if (organic_result_name_matches(entry['name'], slug, entry.get('city', ''))
                                    and address_in_text(entry.get('street', ''), entry.get('city', ''), slug,
                                                        allow_street_type_conflict=True)):
                                candidates.append(target)
                        candidates = list(dict.fromkeys(candidates))
                        matched = len(candidates) == 1
                        if matched:
                            landed = candidates[0]
                    elif vendor in STOREFRONT_PATHS or storefront(landed, host_hint=True) == vendor:
                        matched = storefront_address_matches(entry, landed, snap)
                    else:
                        street, city = entry.get('street', ''), entry.get('city', '')
                        postcode = branch_zip(entry)
                        matched = address_in_text(street, city, snap, expected_zip=postcode)
                        if not matched:
                            slug = urllib.parse.unquote(urllib.parse.urlsplit(landed).path).replace('-', ' ')
                            titles = [slug, *re.findall(r'^\s*- heading "([^"]+)" \[level=1\]', snap, re.M)]
                            if any(organic_result_name_matches(entry['name'], title, city) for title in titles):
                                if address_in_text(street, city, snap, allow_street_type_conflict=True,
                                                   expected_zip=postcode):
                                    matched = True
                                    address_match_method = 'landing_page_address_street_type_conflict'
                                    visit['address_match_method'] = address_match_method
                                elif vendor in {'Uber Eats', 'Postmates'}:
                                    matched = address_with_zip_matches(entry, snap)
                visit.update(landed_url=landed, address_matched=matched if verify_branch else None)
                if vendor in {'Uber Eats', 'Postmates'} and re.search(r'\bnot accepting orders\b', snap, re.I):
                    visit['availability'] = 'not_accepting_orders'
                    if hasattr(tab, 'restaurant_hours'):
                        hours = tab.restaurant_hours()
                        observed_at = datetime.now(ZoneInfo('America/Detroit'))
                        observation = hours_observation(hours, observed_at, 'restaurant_json_ld')
                        observation['conflict'] = observation['status'] == 'within_listed_hours'
                        visit['hours_observation'] = observation
                visits.append(visit)
                if unavailable_marketplace_listing(snap, vendor):
                    continue
                if not matched:
                    continue
                if vendor == 'Toast' and domain_of(landed) == 'toast.app':
                    path = urllib.parse.urlsplit(landed).path.rstrip('/')
                    if not path.endswith('/order'):
                        order_links = [link for link in parse_links(snap.splitlines())
                                       if is_order_label(link.text) and
                                       domain_of(merchant_link_url(landed, link.url)) == 'toast.app' and
                                       urllib.parse.urlsplit(merchant_link_url(landed, link.url)).path.rstrip('/') == path + '/order']
                        if not order_links:
                            continue
            if not landed or domain_of(landed) == 'tables.toasttab.com':
                continue
            observed = ordering_platform(landed)
            if verify_branch and not observed and vendor in ROUTE_PROVIDERS:
                # A directory menu can lead to an actual checkout. Accept only
                # that provider's order route on the same matched merchant host.
                checkout = next((target for link in parse_links(snap.splitlines())
                                 if (target := merchant_link_url(landed, link.url))
                                 and domain_of(target) == domain_of(landed) and storefront(target) == vendor), '')
                if checkout:
                    landed, observed = checkout, vendor
            if not merchant and observed != vendor:
                continue
            if observed in STOREFRONT_PATHS and not storefront_path_matches(observed, landed):
                continue
            if not merchant and urllib.parse.urlsplit(landed).path in ('', '/') and not (
                    storefront(landed) or vendor == 'Toast' and domain_of(landed).endswith('.toast.site')):
                continue  # A generic provider homepage does not identify a branch.
            platform = observed or BRANCH_ORDERING_HOSTS.get(domain_of(landed)) or provider_key(domain_of(landed))
            for row in self.redirect_sources.get((vendor, url), []):
                resolved = {**row, 'platform': platform, 'target_url': landed}
                if verify_branch:
                    resolved['identity'] = ('storefront_name_address'
                                            if vendor in STOREFRONT_PATHS or storefront(landed) == vendor
                                            else address_match_method)
                self.observations.append(resolved)
            if platform not in record.platforms:
                record.platforms.append(platform)
                if platform not in record.providers:
                    record.providers.append(platform)
            if platform == 'DoorDash':
                record.doordash = True
                if not record.doordash_url:
                    record.doordash_url = canonical_url(landed)
            elif platform in DIRECT_PROVIDERS or (merchant and not observed):
                if not record.pos_url:
                    record.pos, record.pos_url = platform, canonical_url(landed)
                    record.pos_identified = bool(observed)
        record.doordash = record.doordash or 'DoorDash' in record.platforms
        if self.targets and not record.pos:
            record.pos = next((vendor for (vendor, _url) in self.targets
                               if vendor in record.platforms and vendor in DIRECT_PROVIDERS), None)
            record.pos_identified = bool(record.pos)
        if visits:
            atomic_json(snapshot_path(entry['name'], entry['city'], 'provider-redirects').with_suffix('.json'), visits)
        record.add_provider_sources(row for row in self.observations if row['platform'] in record.platforms)


DISCOVERY_ORDER_CONTROLS = ('Order pickup', 'Order online', 'Order')


def find_order_button(snap: str) -> tuple[str, str] | None:
    """Prefer pickup, then a generic online chooser. Delivery-only is skipped."""
    buttons = find_buttons(snap)
    for wanted in DISCOVERY_ORDER_CONTROLS:
        for text, ref in buttons:
            if text.strip() == wanted:
                return text.strip(), ref
    return None


def selected_order_mode(snapshot_text: str) -> str:
    return next((mode for mode in ('Pickup', 'Delivery')
                 if re.search(rf'^\s*- button "{mode}"[^\n]*\[pressed\]', snapshot_text, re.M)), '')


def _links_match_mode(links: list[Link], mode: str) -> bool:
    for link in links:
        url = google_link_destination(link.url) or link.url
        query = {key.casefold(): [v.casefold() for v in values]
                 for key, values in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
        if mode == 'Delivery' and (query.get('pickup') == ['true'] or query.get('diningmode') == ['pickup']):
            return False
        if mode == 'Pickup' and (query.get('delivery') == ['true'] or query.get('diningmode') == ['delivery']):
            return False
    return True


def ordering_picker_scope(url, snap, expected_viewer=''):
    if expected_viewer:
        def place_id(value):
            return urllib.parse.parse_qs(urllib.parse.urlsplit(value).query).get('cvd')
        if not is_ordering_viewer(url) or not place_id(expected_viewer) or place_id(url) != place_id(expected_viewer):
            return ''
    return snap if is_ordering_viewer(url) else dialog_snapshot(snap)


def verified_organic_fallback(tab, entry, snapshot, search_url, listings):
    """Only verified branch-specific organic evidence can resolve an unmatched Google panel."""
    if not entry.get('street') or not entry.get('city') or not is_google_url(search_url):
        return None
    pending = GoogleOrderingLinks()
    for row in organic_provider_observations(snapshot, entry['name'], street=entry['street'],
                                              city=entry['city'], ordering_leads=True):
        if (not is_storefront_observation(row) or row.get('identity')
                or row['method'] != 'google_organic_result'):
            continue
        evidence = provider_observation(row['platform'], row['method'], search_url, search_url,
                                        row['title'], row['result_url'])
        pending.remember(row['platform'], row['result_url'], search_url, verify_branch=True,
                         observation=evidence)
    if not pending.targets:
        return None
    record = record_from_address_matched_listings(entry, listings, search_url=search_url)
    pending.finish(tab, entry, record)
    return record if record.platforms else None


def wait_for_ordering_providers(tab: Tab, *, expected_viewer: str = '', mode: str = '',
                                entry: dict | None = None, allow_pickup_switch=False) -> tuple[str, str, list[Link]]:
    """Shared bounded read polling; input is never retried here."""
    def read():
        url, snap = tab.snapshot()
        if is_google_url(url) and is_bot_check(url, snap):
            if entry:
                save_snapshot(entry['name'], entry['city'], 'google-challenge', url, snap)
            wait_out_bot_check(tab)
            url, snap = tab.snapshot()
        return url, snap

    def ready(value):
        url, snap = value
        scope = ordering_picker_scope(url, snap, expected_viewer)
        if not scope:
            return False
        links = ordering_provider_links(url, snap)
        if allow_pickup_switch and selected_order_mode(scope) != 'Pickup' and find_button(scope, 'Pickup'):
            return True
        return bool(links) and (not mode or (selected_order_mode(scope) == mode and _links_match_mode(links, mode)))

    result = poll_until(read, ready=ready)
    url, snap = result.value
    return url, snap, ordering_provider_links(url, snap) if result.ready else []


def read_pickup_providers(tab, *, expected_viewer='', entry=None):
    url, snap, links = wait_for_ordering_providers(tab, expected_viewer=expected_viewer, entry=entry,
                                                  allow_pickup_switch=True)
    scope = ordering_picker_scope(url, snap, expected_viewer)
    if not scope:
        return url, snap, []
    mode = selected_order_mode(scope)
    if mode != 'Pickup' and (ref := find_button(scope, 'Pickup')):
        tab.click(ref)
        pause(ACTION_PAUSE_RANGE, 'switch provider picker to pickup')
        return wait_for_ordering_providers(tab, expected_viewer=expected_viewer, entry=entry, mode='Pickup')
    if mode == 'Pickup' and not _links_match_mode(links, 'Pickup'):
        return wait_for_ordering_providers(tab, expected_viewer=expected_viewer, entry=entry, mode='Pickup')
    if (mode == 'Delivery' or not _links_match_mode(links, 'Pickup')
            or re.search(r'^\s*- (?:dialog|heading) "Order delivery"', scope, re.I | re.M)):
        return url, snap, []
    return url, snap, links


def read_chooser(tab: Tab, ref: str):
    tab.click(ref)
    pause(ACTION_PAUSE_RANGE, "chooser render")
    return read_pickup_providers(tab)


def investigate_location_ordering(tab: Tab, entry: dict, followups=None) -> Record:
    """Open the uniquely matched card and read its pickup or generic ordering list."""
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
    receipt = snapshot_path(entry['name'], entry['city'], 'locations-providers').with_suffix('.json')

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
    observed = []
    try:
        page_url, page_snap, observed = read_pickup_providers(tab, expected_viewer=card.order.url, entry=entry)
    except RuntimeError as exc:
        if '/click' not in str(exc) or not any(code in str(exc) for code in ('HTTP 409', 'HTTP 504')):
            raise
        source['incomplete'].append('Pickup: native action failed; not retried')
    if not observed:
        if not source['incomplete']:
            source['incomplete'].append('No verified pickup or generic provider list')
        atomic_json(receipt, source)
        return Record(name=entry['name'], city=entry['city'], result='chooser_did_not_open',
                      osm_id=entry['id'], checked_at=now(),
                      note='Matched Locations Order link opened no verified provider list; coverage unknown.')
    mode = selected_order_mode(page_snap) or 'Unknown'
    if followups is not None:
        followups.chooser(observed, page_url, search_url=url, control='Locations Order',
                         mode=mode, method='google_locations_chooser')
    save_snapshot(entry['name'], entry['city'], 'locations-' + mode.casefold(), page_url, page_snap)
    source['modes'].append({'mode': mode, 'url': page_url, 'providers': [
        {'label': link.text, 'url': canonical_url(link.url),
         'platform': canonical_platform(link.url, link.text)} for link in observed]})
    atomic_json(receipt, source)
    return record_from_provider_links(entry, observed, 'Locations Order',
                                      note=f'Providers from the matched Locations Order link; observed modes: {mode}.',
                                      result='pickup_chooser' if mode == 'Pickup' else 'order_online_chooser')


def investigate(tab: Tab, entry: dict, cached: tuple[str, str] | None = None, *, followups=None) -> Record:
    # The fleet finishes the same collection after it has inspected the other discovery sources.
    if followups is not None:
        return _investigate(tab, entry, cached, followups)
    pending = GoogleOrderingLinks()
    record = _investigate(tab, entry, cached, pending)
    pending.finish(tab, entry, record)
    if pending.pending_homepage:
        pending.apply_homepage(tab, entry, record, *pending.pending_homepage)
        pending.apply_observations(record)
    return record


def _investigate(tab, entry, cached, followups):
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
                if record := google_overview_closure(entry, search_snapshot):
                    save_snapshot(name, entry['city'], 'google-overview-closure', search_url, search_snapshot)
                    return record
            if is_google_url(url):
                listings = address_matched_organic_listings(entry, snapshot_text)
                if recovered := verified_organic_fallback(tab, entry, snapshot_text, url, listings):
                    return recovered
                if listings:
                    return record_from_address_matched_listings(entry, listings, search_url=url)
        record = Record(name=name, city=entry["city"], result="resolution_failed", osm_id=entry["id"],
                        note="Google did not resolve to this business after location-qualified searches.",
                        checked_at=now())
        if unresolved_searches:
            followups.verify_homepage_candidates(tab, entry, record, unresolved_searches,
                                                catalog_website=entry.get('website', ''))
            if followups.verified_homepage:
                record.result = 'merchant_website_only'
                record.note += ' Branch verified independently on its website.'
                return record
        print("  could not resolve to this restaurant — skipping")
        return record
    page_url, snap = resolved

    if location_cards(snap):
        if matching_location(entry, snap):
            record = investigate_location_ordering(tab, entry, followups)
            if not followups.search_results_collected:
                merge_locations_organic(record, entry, snap, page_url)
            return record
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

    followups.panel(snap, page_url, entry)
    button = find_order_button(snap)
    if button is None:
        # The address can arrive before the ordering row. This is a second
        # bounded read of the already-correct panel, not a new Google query.
        pause(PANEL_HYDRATION_PAUSE_RANGE, "ordering controls")
        refreshed_url, refreshed = tab.snapshot()
        if refreshed_url == page_url:
            snap = refreshed
            followups.panel(snap, page_url, entry)
        button = find_order_button(snap)
    if button is None:
        if followups.search_results_collected:
            return Record(name=name, city=city, result='no_chooser', osm_id=entry['id'], checked_at=now())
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
        website, via = business_website_candidate(snap, name, page_url=page_url, catalog_website=entry.get('website', ''))
        print(f"  no Google ordering chooser; organic platforms: {', '.join(organic) or 'none'}")

        # A POS link in the organic results is already first-party evidence —
        # the Auburn Taverna's Toast page is only ever visible there — so it
        # stands unless the restaurant's own site names a vendor too.
        if website:
            followups.pending_homepage = (website, via, page_url)

        note = "Google's panel showed no pickup or generic ordering chooser. Provider coverage may be incomplete."
        return Record(name=name, city=city, result="no_chooser", providers=list(organic),
                      platforms=list(organic), pos=organic_pos or None, pos_identified=bool(organic_pos),
                      doordash=any(p == "DoorDash" for p in organic),
                      doordash_url=canonical_url(dd_url), pos_url=canonical_url(organic_pos_url) if organic_pos_url else "",
                      osm_id=entry["id"],
                      note=note, checked_at=now())

    label, ref = button
    print(f"  clicking \"{label}\"")
    chooser_url, chooser_snap, links = read_chooser(tab, ref)
    if not links:
        print("  chooser did not open")
        return Record(name=name, city=city, result="chooser_did_not_open", osm_id=entry["id"],
                      note=f'The "{label}" control yielded no verified pickup or generic ordering list.',
                      checked_at=now())

    followups.chooser(links, chooser_url, search_url=page_url, control=label,
                     mode=selected_order_mode(ordering_picker_scope(chooser_url, chooser_snap))
                     or ('Pickup' if label == 'Order pickup' else ''))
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
        target = google_link_destination(link.url)
        if target and target != link.url:
            link = Link(link.text, link.ref, target, link.indent)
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
            if not pos_identified and canonical in DIRECT_PROVIDERS:
                if pos_platform != canonical:
                    pos_url = ''
                pos_platform, pos_identified = canonical, True
            continue
        if not link.url.startswith("http"):
            continue
        provider = clean_provider_name(link.text)
        vendor = ordering_platform(link.url)
        platform = vendor if vendor in DIRECT_PROVIDERS else None
        marketplace = vendor and not platform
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
                pos_platform = platform or provider_key(domain_of(link.url))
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
        canonical = canonical_platform(link.url, link.text)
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
                pause(SEARCH_PAUSE_RANGE, "between restaurants")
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
