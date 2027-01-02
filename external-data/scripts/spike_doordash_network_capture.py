#!/usr/bin/env python3
"""Spike: intercept DoorDash's in-page network traffic to find item modifier data.

Discover the live menu from the embedded storepageFeed, validating it against
the rendered page before trusting its inventory. Legacy card traversal remains
available when the feed cannot be verified. Modifier groups and size variants
still come from itemPage, the request the page makes when opening an item.

Method: monkeypatch window.fetch and XMLHttpRequest *after* page load, so every
subsequent request records {method, url, request body, status, response body}
into window.__netlog. Then click an item and read the log back out.

Subcommands keep one headed tab alive across invocations so the flow can be
driven step by step:

  open    - open the store page under a persistent profile
  record  - install the fetch/XHR recorder into the live page
  probe   - list item-card selector candidates found in the DOM
  click   - click the Nth item card (fires the request we want)
  dump    - write the netlog to disk (summary + full bodies)
  close   - close the tab and session

Requires camoufox-rest running: `camoufox-rest --headful` for headed or
`camoufox-rest` for headless. /health must report `official-camoufox`.

Harvest mode is inferred from the live URL (pickup=true means Pickup;
otherwise Delivery). --order-mode can require a specific mode. Recovery
preserves that flag, and each detail response records its request mode.
Pre-fix checkpoints without mode evidence require a new output path rather
than being silently reused or overwritten.

For a proxied run, provide CAMOUFOX_PROXY_HOST, CAMOUFOX_PROXY_PORT,
CAMOUFOX_PROXY_USERNAME, and CAMOUFOX_PROXY_PASSWORD. The older CAMOFOX_
environment names remain accepted for existing profile tooling.  A replacement tab compares
an IP-echo result in the browser with this process's unproxied egress address,
then visits DoorDash only if they differ.  This supports proxy providers whose
exit address rotates between sessions.
"""

from __future__ import annotations

import argparse
import copy
import contextlib
import datetime as dt
import json
import math
import random
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import requests

from camoufox_rest_health import read_proxy_environment as proxy_from_environment
from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError, run_capture_cli
from scrape_network_policy import verify_existing_capture_profile, require_capture_proxy
from menu_detail_queue import plan_batch, sample_categories, sample_overlap_keys, capture_progress, poisson_count
from menu_browser_interactions import (
    PAGE_CHALLENGE_TIMEOUT_S, PAGE_IDENTITY_JS, page_challenge_signal, wait_for_page_challenge,
    poll_until, dismiss_blockers, reload_stalled_menu, scroll_into_view, InteractionError,
)
from menu_capture_control import Pacing, run_capture, retry_allowed
from menu_virtualized_discovery import discover, Observation, Viewport, StopDiscovery
from menu_capture_storage import (
    atomic_json as write_json_checkpoint, atomic_write, capture_lock, load_checkpoint,
    validate_object, CheckpointError, CaptureLockedError,
)
from menu_options_storage import compact_doordash_harvest, expand_doordash_harvest
from menu_ratings import card_feedback, restaurant_rating, stamp_feedback
from menu_daypart_merge import (
    infer_live_window_slice, ledger_path, publish_merged_slice, read_ledger,
)
from menu_daypart_policy import (
    DEFAULT_POLICY, assess_doordash_dayparting, collect_paired_daypart_assessments,
    format_utc, plan_doordash_daypart_probes,
)
from doordash_pickup_lookahead import INACTIVE_PATTERN_JS, pickup_slots, schedule_expression
from menu_observation_history import (
    new_history, make_observation, record_observation, read_history,
)

MENU_CARD_SELECTORS = (
    '[data-anchor-id="MenuItem"]',
    '[data-testid="MenuItem"]',
    '[data-anchor-id="MenuItemDisplayCard"]',
    'div[data-testid^="MenuItem"]',
    'a[href*="?itemId="]',
    'a[href*="/item/"]',
)
MENU_CARD_SELECTORS_JS = json.dumps(MENU_CARD_SELECTORS)
STORE_FEED_JS = Path(__file__).with_name("doordash_store_feed.js").read_text(encoding="utf-8")
MAX_ITEM_PAGE_CAPTURE_ATTEMPTS = 2
MAX_DISCOVERY_STATE_ATTEMPTS = 3
DISCOVERY_SCROLL_BUDGET = 60
DISCOVERY_SCROLL_CEILING = 120
DISCOVERY_STABLE_FRAMES = 4


# Patches fetch + both XHR entry points. Kept idempotent so re-running `record`
# after a soft navigation doesn't double-wrap. Bodies are capped per entry so a
# stray image/HTML response can't blow up the evaluate payload; the cap is high
# enough that a menu-item JSON payload arrives whole.
INSTALL_RECORDER_JS = r"""
(function() {
  if (window.__netlogInstalled) {
    // A new manual `record` command begins a new diagnostic session; retain
    // wrappers but never carry an earlier page's entries into its dump.
    window.__netlog = [];
    window.__netlogMeta = {url: location.href, reset_at: Date.now()};
    return JSON.stringify({already: true, reset: true, count: 0});
  }
  window.__netlog = [];
  window.__netlogInstalled = true;
  window.__netlogMeta = {url: location.href, reset_at: Date.now()};
  var CAP = 2000000;

  var origFetch = window.fetch;
  window.fetch = function() {
    var args = arguments;
    var req = args[0];
    var init = args[1] || {};
    var url = (typeof req === 'string') ? req : (req && req.url) || '';
    var method = (init && init.method) || (req && req.method) || 'GET';
    var reqBody = null;
    try { reqBody = (init && init.body) ? String(init.body).slice(0, CAP) : null; } catch (e) {}
    var entry = {kind: 'fetch', method: method, url: url, request_body: reqBody, status: null, response_body: null, error: null, t: Date.now()};
    window.__netlog.push(entry);
    return origFetch.apply(this, args).then(function(resp) {
      entry.status = resp.status;
      try {
        resp.clone().text().then(function(text) { entry.response_body = text.slice(0, CAP); },
                                function(e) { entry.error = 'body read failed: ' + e; });
      } catch (e) { entry.error = 'clone failed: ' + e; }
      return resp;
    }, function(err) { entry.error = String(err); throw err; });
  };

  var origOpen = XMLHttpRequest.prototype.open;
  var origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function(method, url) {
    this.__netlogEntry = {kind: 'xhr', method: method, url: url, request_body: null, status: null, response_body: null, error: null, t: Date.now()};
    return origOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function(body) {
    var entry = this.__netlogEntry;
    if (entry) {
      try { entry.request_body = body ? String(body).slice(0, CAP) : null; } catch (e) {}
      window.__netlog.push(entry);
      this.addEventListener('load', function() {
        entry.status = this.status;
        try { entry.response_body = String(this.responseText || '').slice(0, CAP); } catch (e) { entry.error = 'responseText unavailable'; }
      });
      this.addEventListener('error', function() { entry.error = 'xhr error'; });
    }
    return origSend.apply(this, arguments);
  };

  return JSON.stringify({already: false, count: 0});
})()
""".strip()

# Summary view: everything except the bodies, so the list stays readable.
NETLOG_SUMMARY_JS = r"""
JSON.stringify((window.__netlog || []).map(function(e, i) {
  return {
    i: i, kind: e.kind, method: e.method, status: e.status, url: e.url,
    req_len: e.request_body ? e.request_body.length : 0,
    resp_len: e.response_body ? e.response_body.length : 0,
    error: e.error,
  };
}))
""".strip()

NETLOG_FULL_JS = "JSON.stringify(window.__netlog || [])"

# The store menu is a virtualized grid: cards mount/unmount as you scroll, so a
# single querySelectorAll only ever sees a window of ~10. The same selector
# contract powers `probe`, page readiness, and collection. Collection is bound
# to the URL present at reset time so manual commands cannot silently combine
# cards from a prior soft navigation with the current store.
RESET_COLLECTION_JS = r"""
(function() {
  window.__ddCollectionMeta = {url: location.href, reset_at: Date.now()};
  return JSON.stringify({url: location.href, reset: true});
})()
""".strip()

COLLECT_STEP_JS = r"""
(function() {
  var selectors = __MENU_CARD_SELECTORS__;
  if (!window.__ddCollectionMeta) {
    return JSON.stringify({error: 'collection_state_not_initialized'});
  }
  if (window.__ddCollectionMeta.url !== location.href) {
    return JSON.stringify({error: 'collection_state_url_mismatch', collection_url: window.__ddCollectionMeta.url, page_url: location.href});
  }
  function itemId(card) {
    var id = card.getAttribute('data-item-id');
    if (id) { return id; }
    var link = card.matches && card.matches('a[href]') ? card : card.querySelector('a[href]');
    if (!link) { return null; }
    try { return new URL(link.href, location.href).searchParams.get('itemId'); } catch (e) { return null; }
  }
  var selectorCounts = {};
  var cards = [], seenCards = new Set();
  selectors.forEach(function(selector) {
    var eligible = 0;
    Array.from(document.querySelectorAll(selector)).forEach(function(card) {
      var id = itemId(card);
      if (!id) { return; }
      eligible += 1;
      if (!seenCards.has(card)) { seenCards.add(card); cards.push(card); }
    });
    selectorCounts[selector] = eligible;
  });
  var heads = Array.from(document.querySelectorAll('h2'));
  var items = cards.map(function(card) {
    var id = itemId(card);
    if (!id) { return; }
    var section = null;
    for (var i = heads.length - 1; i >= 0; i--) {
      var rel = heads[i].compareDocumentPosition(card);
      if (rel & Node.DOCUMENT_POSITION_FOLLOWING) { section = heads[i].textContent.trim(); break; }
    }
    var nameEl = card.querySelector('h3');
    var priceEl = card.querySelector('[data-testid="StoreMenuItemPrice"]');
    // DoorDash displays item sentiment as e.g. "92% (48)" on cards that
    // have enough ratings. Keep it independent from the itemPage response,
    // which supplies modifiers but not card-level popularity data.
    var cardText = (card.innerText || '').replace(/\s+/g, ' ').trim();
    var ratingMatch = cardText.match(/\b(100|[1-9]?\d)%\s*\((\d{1,3}(?:,\d{3})+|\d+)(\+?)\)/);
    var rank = cardText.match(/#(\d+)\s+most liked\b/i);
    var rect = card.getBoundingClientRect();
    var inViewport = rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.top < innerHeight &&
      rect.right > 0 && rect.left < innerWidth && window.getComputedStyle(card).visibility !== 'hidden';
    return {item_id: id, section: section, sections: section ? [section] : [],
      in_viewport: inViewport,
      name: nameEl ? nameEl.textContent.trim() : null,
      card_price: priceEl ? priceEl.textContent.trim() : null,
      like_percent: ratingMatch ? Number(ratingMatch[1]) : null,
      like_review_count_text: ratingMatch ? ratingMatch[2] + ratingMatch[3] : null,
      featured_rank: rank ? Number(rank[1]) : null,
      like_review_count: ratingMatch ? Number(ratingMatch[2].replace(/,/g, '')) : null};
  });
  return JSON.stringify({
    items: items,
    eligible_cards_in_view: cards.length,
    selector_counts: selectorCounts,
    collection_url: window.__ddCollectionMeta.url
  });
})()
""".replace("__MENU_CARD_SELECTORS__", MENU_CARD_SELECTORS_JS).strip()

# Read-only: native input is sent separately so retries cannot scroll twice.
SCROLL_STATE_JS = """(function(){
  var h = document.documentElement.scrollHeight || document.body.scrollHeight || 0;
  var viewport = window.innerHeight || 0;
  var y = window.scrollY || window.pageYOffset || 0;
  return JSON.stringify({y: y, h: h, viewport: viewport, at_bottom: y + viewport >= h - 2});
})()"""

SCROLL_TOP_PROBE_JS = """(() => {
  const y=window.scrollY||window.pageYOffset||0;
  return {found:true,visible:y<=2,direction:'up',amount:Math.max(1,y)};
})()"""

# Both legacy h2 headings and Mosaic section titles are scroll targets.
# Revisit one before harvesting that category's selected items so the visible
# browser state follows the request sequence rather than remaining at the
# bottom after discovery.
SECTION_TARGET_JS = r"""(function(){
  var wanted = __SECTION_NAME__;
  function normalized(value) { return (value || '').replace(/\s+/g, ' ').trim(); }
  var headings = Array.from(document.querySelectorAll('[data-testid="rx-section-title"]'));
  if (!headings.length) { headings = Array.from(document.querySelectorAll('h2')); }
  var heading = headings.find(function(node) {
    return normalized(node.textContent) === wanted;
  });
  if (!heading) { return JSON.stringify({found: false, section: wanted}); }
  var rect = heading.getBoundingClientRect(), height = window.innerHeight;
  return JSON.stringify({
    found: true,
    visible: rect.top >= 100 && rect.top <= height - 40,
    direction: rect.top < 100 ? 'up' : 'down',
    amount: Math.max(80, Math.min(height * .7, Math.abs(rect.top - height * .3))),
    section: wanted,
    y: window.scrollY || window.pageYOffset || 0
  });
})()"""

# Keep discovery evidence compact.  This deliberately records only counts,
# headings, and high-confidence problem phrases rather than dumping page text
# into every raw menu artifact.  A non-empty menu is the strongest usable-page
# signal; an empty page is never promoted to success merely because the DOM has
# finished loading.
DISCOVERY_PAGE_STATE_JS = r"""
(function() {
  var selectors = __MENU_CARD_SELECTORS__;
  function itemId(card) {
    var id = card.getAttribute('data-item-id');
    if (id) { return id; }
    var link = card.matches && card.matches('a[href]') ? card : card.querySelector('a[href]');
    if (!link) { return null; }
    try { return new URL(link.href, location.href).searchParams.get('itemId'); } catch (e) { return null; }
  }
  var cardById = {};
  Array.from(document.querySelectorAll(selectors.join(','))).forEach(function(card) {
    var id = itemId(card);
    if (id && !cardById[id]) { cardById[id] = card; }
  });
  var cards = Object.keys(cardById).map(function(id) { return cardById[id]; });
  var mosaicCards = Array.from(document.querySelectorAll('[data-testid^="rx-item-card-"]'));
  cards = cards.concat(mosaicCards);
  var visibleCards = cards.filter(function(el) {
    var rect = el.getBoundingClientRect();
    var style = window.getComputedStyle(el);
    return rect.width > 0 && rect.height > 0 && style.display !== 'none' && style.visibility !== 'hidden';
  });
  var headings = Array.from(document.querySelectorAll('h2')).map(function(el) {
    return (el.textContent || '').replace(/\s+/g, ' ').trim();
  }).filter(Boolean);
  var text = ((document.body && document.body.innerText) || '').replace(/\s+/g, ' ').toLowerCase();
  var phrases = [
    'something went wrong',
    'access denied',
    'verify you are human',
    'this store is not available',
    'this store is currently unavailable',
    'this store is closed'
  ];
  var problems = phrases.filter(function(phrase) { return text.indexOf(phrase) !== -1; });
  // A disabled store can still have cards behind its modal. Don't classify
  // the text of a dish, a hidden dialog, or an ordinary after-hours message.
  const inactive = __INACTIVE_PATTERN__;
  const shown = el => el.getClientRects().length && window.getComputedStyle(el).visibility !== 'hidden';
  let notice = null;
  let menuNotice = null;
  for (const el of document.querySelectorAll(
      '[role=dialog], [role=alertdialog], [aria-modal=true], [data-testid^="LAYER-MANAGER-"], ' +
      '[data-testid^="storeAvailability"], [role=alert], [role=status], h1, h2, h3, [role=heading]')) {
    if (!shown(el)) continue;
    const lines = (el.innerText || '').split('\n').map(s => s.replace(/\s+/g, ' ').trim());
    notice = lines.find(line => line.length <= 180 && inactive.test(line));
    if (notice) {
      problems.push('inactive_listing');
      break;
    }
    // DoorDash can show a store-wide dialog over a locked, empty page.
    // Never take an unavailable dish or an ordinary closed-store dialog as this notice.
    if (el.matches?.('[role=dialog], [role=alertdialog], [aria-modal=true], [data-testid^="LAYER-MANAGER-"]')) {
      menuNotice ||= lines.find(line => /^menu unavailable[.!]?$/i.test(line) ||
        /^this store['’]s menu (?:isn['’]t|is not) available right now\b/i.test(line)) || null;
    }
  }
  if (menuNotice && !notice) problems.push('menu_unavailable');
  // Restrict availability to the ordering widget. Closed buttons alone
  // are also common after hours on stores with a valid pickup inventory.
  let orderingNotice = null, bothClosed = false;
  for (const box of document.querySelectorAll(
      '[data-testid="scheduling-container"], [data-testid="store-page-scheduling"], [data-testid="store-status-header"]')) {
    if (!shown(box)) continue;
    const label = (box.innerText || '').trim().replace(/\s+/g, ' ');
    if (/^unavailable[.!]?$/i.test(label)) orderingNotice = label;
    const closed = mode => Array.from(box.querySelectorAll('[data-testid="' + mode + '-section"]'))
      .some(el => shown(el) && new RegExp('^' + mode + ',?\\s*(closed|unavailable)$', 'i')
        .test((el.getAttribute('aria-label') || el.innerText || '').trim()));
    if (closed('pickup') && closed('delivery')) bothClosed = true;
  }
  if (orderingNotice) {
    const controls = document.querySelectorAll(
      '[data-testid="pickup-section"], [data-testid="delivery-section"], [data-testid^="MenuOrderMethodToggle"]');
    if (Array.from(controls).some(el => shown(el) && !el.disabled && el.getAttribute('aria-disabled') !== 'true')) {
      orderingNotice = null;
    } else {
      problems.push('ordering_unavailable');
    }
  }
  // The store header precedes menu cards. Never use Restaurant JSON-LD here:
  // DoorDash has returned ratingCount=50 even for stores with 30k+ ratings.
  var header = text.split(/\b(?:featured items|most ordered|full menu)\b/, 1)[0];
  var stars = header.match(/(?:^|\s)([1-5]\.\d{1,2})\s*(?:★\s*)?\(([\d,.]+[km]?\+?)\)/);
  // Mosaic and scrolling fallback can lack the Apollo store header. Keep
  // only an unambiguous Restaurant, never an Organization, Menu or user address.
  const listings = [];
  for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
    const raw = script.textContent || '';
    if (!raw.includes('"Restaurant"')) continue;
    let data;
    try { data = JSON.parse(raw); } catch { continue; }
    for (const entry of [data].flat()) {
      const nodes = Array.isArray(entry?.['@graph']) ? entry['@graph'] : [entry];
      for (const row of nodes) {
        if (row?.['@type'] !== 'Restaurant') continue;
        const a = row.address;
        listings.push({name:row.name, url:row.url, address:{streetAddress:a?.streetAddress,
          addressLocality:a?.addressLocality, addressRegion:a?.addressRegion,
          postalCode:a?.postalCode, addressCountry:a?.addressCountry}});
      }
    }
  }
  return JSON.stringify({
    listing: listings.length === 1 ? listings[0] : null,
    store_rating: stars ? {score:stars[1],count:stars[2]} : null,
    ready_state: document.readyState,
    feed_candidate: !!document.scripts && document.scripts.length > 0,
    mosaic_card_count: mosaicCards.length,
    rendered_menu_card_count: cards.length,
    visible_menu_card_count: visibleCards.length,
    category_headings: Array.from(new Set(headings)).slice(0, 100),
    problem_signals: problems,
    inactive_notice: notice || null,
    menu_unavailable_notice: menuNotice,
    ordering_unavailable_notice: orderingNotice,
    both_methods_closed: bothClosed,
    url: location.href,
    title: document.title
  });
})()
""".replace("__MENU_CARD_SELECTORS__", MENU_CARD_SELECTORS_JS).replace(
    "__INACTIVE_PATTERN__", INACTIVE_PATTERN_JS).strip()

# Same-origin fetch of the endpoint the item modal uses. Confirmed live: only
# storeId + itemId matter - the cursorContext blob, consumerId and CSRF token
# the real page sends are all omissible, and no sign-in is needed. The client
# headers are kept because they're what the real app sends.
ITEMPAGE_FETCH_JS = r"""
(async function() {
  var body = %s;
  try {
    var r = await fetch('/graphql/itemPage?operation=itemPage', {
      method: 'POST',
      credentials: 'include',
      headers: {
        'content-type': 'application/json',
        'x-experience-id': 'doordash',
        'apollographql-client-name': '@doordash/app-consumer-production-ssr-client',
        'apollographql-client-version': '3.0'
      },
      body: JSON.stringify(body)
    });
    var t = await r.text();
    return JSON.stringify({
      status: r.status,
      status_text: r.statusText,
      content_type: r.headers.get('content-type'),
      body: t
    });
  } catch (error) {
    return JSON.stringify({fetch_error: String(error)});
  }
})()
""".strip()

QUERY_PATH = Path(__file__).resolve().parent.parent / "menu-scraping" / "doordash_spike" / "itempage-query.graphql"

# Layer hosts persist even when empty. Only act on a visible, recognized button
# in its matching interstitial; an unrelated "Browse" control is not a target.
DISMISS_PROBE_JS = r"""
(function() {
  var rules = [
    {root: '[data-testid="LAYER-MANAGER-SHEET"]',
     buttons: /^(keep using web|not now|continue in browser)$/i,
     kind: 'app-install sheet'},
    {root: '[data-testid="LAYER-MANAGER-MODAL"], [role="dialog"]',
     heading: /(?:this store is (?:currently )?closed|we[’']?re closed|esta tienda est[áa] cerrada actualmente)/i,
     buttons: /^(?:browse menu|explorar el men[úu])$/i,
     kind: 'closed-store modal'}
  ];
  for (var j = 0; j < rules.length; j++) {
    var rule = rules[j];
    var roots = Array.from(document.querySelectorAll(rule.root));
    for (var k = 0; k < roots.length; k++) {
      var root = roots[k];
      var heading = (root.innerText || '').replace(/\s+/g, ' ').trim();
      if (rule.heading && !rule.heading.test(heading)) { continue; }
      var buttons = Array.from(root.querySelectorAll('button'));
      for (var i = 0; i < buttons.length; i++) {
        var b = buttons[i];
        var text = (b.textContent || '').replace(/\s+/g, ' ').trim();
        if (!rule.buttons.test(text) || b.disabled) { continue; }
        var r = b.getBoundingClientRect();
        var style = window.getComputedStyle(b);
        if (r.width > 0 && r.height > 0 && style.visibility !== 'hidden' && style.display !== 'none') {
          // DoorDash nests its label inside spans. :has-text includes those
          // descendants; :text-is on the button itself misses the live label.
          // The probe above checks the exact normalized label first.
          var selector = rule.root.split(', ').map(function(s) {
            return s + ' button:visible:has-text(' + JSON.stringify(text) + ')';
          }).join(', ');
          return JSON.stringify({visible: true, button: text, selector: selector,
                                 heading: heading.slice(0, 300), kind: rule.kind});
        }
      }
    }
  }
  return JSON.stringify({visible: false});
})()
""".strip()

# Item cards on the DoorDash store page. DoorDash's markup is class-hashed, so
# this leans on data-anchor-id / testid attributes plus a generic fallback.
PROBE_JS = r"""
(function() {
  var out = {};
  var sels = __MENU_CARD_SELECTORS__;
  function itemId(card) {
    var id = card.getAttribute('data-item-id');
    if (id) { return id; }
    var link = card.matches && card.matches('a[href]') ? card : card.querySelector('a[href]');
    if (!link) { return null; }
    try { return new URL(link.href, location.href).searchParams.get('itemId'); } catch (e) { return null; }
  }
  sels.forEach(function(s) {
    try {
      var matches = Array.from(document.querySelectorAll(s));
      out[s] = {
        matching_nodes: matches.length,
        eligible_items: matches.filter(function(el) { return !!itemId(el); }).length
      };
    } catch (e) { out[s] = {error: String(e)}; }
  });
  var first = null;
  for (var i = 0; i < sels.length; i++) {
    var els = Array.from(document.querySelectorAll(sels[i])).filter(function(el) { return !!itemId(el); });
    if (els.length) {
      first = {selector: sels[i], eligible_items: els.length,
               sample: els.slice(0, 5).map(function(el) {
                 return (el.textContent || '').trim().slice(0, 90);
               })};
      break;
    }
  }
  out.__chosen = first;
  return JSON.stringify(out);
})()
""".replace("__MENU_CARD_SELECTORS__", MENU_CARD_SELECTORS_JS).strip()


def human_delay(min_s: float = 0.9, max_s: float = 2.2) -> None:
    Pacing({'reaction': (min_s, max_s)}).pause('reaction')


class Pacer(Pacing):
    """Human-ish pacing for a long harvest.

    A uniform 0.9-2.2s gap before every request is itself a fingerprint: real
    inter-action gaps are heavy-tailed, not boxed. This draws from a log-normal
    body (most actions quick) with two kinds of interruption layered on -
    occasional short distractions - so the distribution has the shape a
    person browsing a menu actually produces without pausing long enough to
    make a small or partial harvest feel stalled.

    ``human`` is intentionally capped below five seconds.  ``human-breaks``
    retains the older 12--130 second breaks for a deliberately slow run.
    ``fast`` uses shorter flat gaps and omits browse scrolls for quick spot
    checks.
    """

    def __init__(self, mode: str = "human", *, delays=None) -> None:
        if mode not in ('human','human-breaks','fast'):
            raise ValueError('Unknown DoorDash pacing mode')
        self.mode = mode
        self.count = 0
        self.next_browse = random.randint(3, 7)
        self.next_long_break = random.randint(12, 22) if mode == "human-breaks" else None
        super().__init__({'item': self._next_request_delay, 'retry': (1.0, 2.0),
                          'browse': (.65, 1.75), 'section': (.65, 1.75), **(delays or {})})

    def wait(self) -> float:
        return self.pause('item')

    def _next_request_delay(self) -> float:
        if self.mode == "fast":
            return random.uniform(0.7, 1.4)

        self.count += 1
        if self.mode == "human-breaks" and self.next_long_break is not None and self.count >= self.next_long_break:
            delay = random.uniform(45, 130)
            self.next_long_break = self.count + random.randint(12, 22)
        else:
            roll = random.random()
            if self.mode == "human-breaks" and roll < 0.06:
                delay = random.uniform(12, 40)
            elif roll < 0.10:
                delay = random.uniform(4.11, 4.93)  # briefly reading an item
            elif roll < 0.30:
                delay = random.uniform(2.8, 4.11)  # short consideration
            else:
                # Even a quick person takes a moment to locate the next dish;
                # keep the ordinary band above 1.51 seconds.  Re-draw the
                # low tail rather than clamping it to one conspicuous value.
                delay = random.lognormvariate(0.75, 0.25)
                if delay < 1.51:
                    delay = random.uniform(1.51, 1.7)
                delay = min(delay, 2.8)
        return delay

    def maybe_browse_menu(self, client: "CamoufoxRestClient", tab_id: str) -> dict[str, Any] | None:
        """Occasionally make one small menu-browsing scroll between requests.

        This runs only after a successful option capture and is independent
        of structured discovery or the virtualized scroll fallback.
        """
        if self.mode == "fast" or self.count < self.next_browse:
            return None

        direction = -1 if random.random() < 0.7 else 1
        pixels = direction * random.randint(180, 460)
        try:
            client.scroll(tab_id, abs(pixels), direction="up" if pixels < 0 else "down")
            state = client.evaluate(tab_id, SCROLL_STATE_JS, timeout=30)
        except requests.RequestException:
            # The completed item is already checkpointed.  Let the next normal
            # itemPage request take the established browser-recovery path.
            self.next_browse = self.count + random.randint(3, 7)
            return None
        settle = self.pause('browse')
        self.next_browse = self.count + random.randint(3, 7)
        return {
            "pixels": pixels,
            "settle_seconds": round(settle, 2),
            "scroll_y": state.get("y") if isinstance(state, dict) else None,
        }


def harvest_section(item: dict[str, Any]) -> str | None:
    """Choose the ordinary menu category to show before harvesting an item."""
    memberships = item_section_memberships(item)
    if not memberships:
        return None
    # Recommendation shelves commonly precede an item's ordinary category in
    # collection order.  Prefer a later non-shelf membership when present.
    shelf_names = {"most ordered", "popular items", "featured items", "recommended"}
    ordinary = [name for name in memberships if name.casefold() not in shelf_names]
    return ordinary[-1] if ordinary else memberships[-1]


def sectioned_fetch_plan(items: list[dict[str, Any]], *, shuffle: bool) -> list[tuple[str | None, dict[str, Any]]]:
    """Keep each selected category together while varying category/item order."""
    by_section: dict[str | None, list[dict[str, Any]]] = {}
    for item in items:
        by_section.setdefault(harvest_section(item), []).append(item)
    sections = list(by_section)
    if shuffle:
        random.shuffle(sections)
    plan: list[tuple[str | None, dict[str, Any]]] = []
    for section in sections:
        section_items = list(by_section[section])
        if shuffle:
            random.shuffle(section_items)
        plan.extend((section, item) for item in section_items)
    return plan


def browse_to_menu_section(client: "CamoufoxRestClient", tab_id: str, section: str) -> dict[str, Any] | None:
    """Show a category heading before its selected itemPage requests."""
    try:
        state = scroll_into_view(
            client, tab_id,
            lambda: client.evaluate(tab_id, SECTION_TARGET_JS.replace(
                "__SECTION_NAME__", json.dumps(section)), timeout=30),
            max_scrolls=24, before_probe=lambda: dismiss_interstitials(client, tab_id),
        )
    except (requests.RequestException, InteractionError):
        return None
    return state if isinstance(state, dict) else None


def require_tab(client: CamoufoxRestClient) -> str:
    tab_id = client.current_tab()
    if not tab_id:
        print(f"No open tab for user {client.user_id!r}. Run `open` first.", file=sys.stderr)
        sys.exit(2)
    return tab_id


def _wait_for_doordash_challenge(read, challenged, initial, timeout_s):
    """A fresh URL and title are required to confirm the end of a challenge."""
    deadline = time.monotonic() + timeout_s

    def probe():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return initial
        # The normal REST read timeout (90s) can exceed the entire wait.
        state = read(timeout=remaining)
        if (time.monotonic() > deadline
                or not isinstance(state.get("url"), str) or not state["url"].strip()
                or not isinstance(state.get("title"), str)):
            return initial
        return state

    return wait_for_page_challenge(probe, challenged, initial, provider="DoorDash", timeout_s=timeout_s)


def read_page_identity(client: CamoufoxRestClient, tab_id: str) -> dict[str, Any]:
    def read(**kwargs):
        state = client.evaluate(tab_id, PAGE_IDENTITY_JS, **kwargs)
        return state if isinstance(state, dict) else {}

    def challenged(state):
        return page_challenge_signal(state.get("url"), state.get("title"))

    state = read()
    if challenged(state):
        state = _wait_for_doordash_challenge(read, challenged, state, PAGE_CHALLENGE_TIMEOUT_S).value
    return state


def cmd_open(client: CamoufoxRestClient, args: argparse.Namespace) -> str:
    tab_id = client.open_tab(args.url, args.latitude, args.longitude, args.timezone)
    client.wait(tab_id, timeout_ms=25000)
    time.sleep(3)
    state = read_page_identity(client, tab_id)
    final_url, title = state.get("url"), state.get("title")
    print(f"tab={tab_id}\nurl={final_url}\ntitle={title}")
    challenge = page_challenge_signal(final_url, title)
    if challenge:
        print(f"DoorDash page challenge timed out ({challenge}).", file=sys.stderr)
        sys.exit(2)
    if not final_url:
        print("DoorDash open could not inspect the browser tab.", file=sys.stderr)
        sys.exit(2)
    dismissed = dismiss_interstitials(client, tab_id)
    if dismissed:
        print(f"dismissed: {dismissed!r}")
    return tab_id


def cmd_record(client: CamoufoxRestClient, args: argparse.Namespace) -> None:
    tab_id = require_tab(client)
    print(json.dumps(client.evaluate(tab_id, INSTALL_RECORDER_JS), indent=2))


def cmd_probe(client: CamoufoxRestClient, args: argparse.Namespace) -> None:
    tab_id = require_tab(client)
    print(json.dumps(client.evaluate(tab_id, PROBE_JS), indent=2))


def cmd_click(client: CamoufoxRestClient, args: argparse.Namespace) -> None:
    tab_id = require_tab(client)
    human_delay()
    client.click(tab_id, args.selector)
    print(f"clicked=True selector={args.selector}")
    time.sleep(args.settle)
    print(f"url={client.evaluate(tab_id, 'location.href')}")


def cmd_dump(client: CamoufoxRestClient, args: argparse.Namespace) -> None:
    tab_id = require_tab(client)
    summary = client.evaluate(tab_id, NETLOG_SUMMARY_JS) or []
    print(f"{len(summary)} recorded requests")
    for entry in summary:
        print(f"  [{entry['i']:>3}] {entry['kind']:<5} {str(entry['status']):<4} "
              f"resp={entry['resp_len']:<8} {entry['url'][:140]}")
    if args.output:
        full = client.evaluate(tab_id, NETLOG_FULL_JS, timeout=180) or []
        write_json_checkpoint(args.output, full)
        print(f"\nWrote {args.output} ({len(full)} entries)")


def dismiss_interstitials(client: CamoufoxRestClient, tab_id: str) -> str | None:
    """Click recognized app-install/closed-store controls and verify dismissal.

    Both can appear in sequence. Empty persistent layer hosts are ignored;
    failure to dismiss a recognized blocker must not look like menu readiness.
    """
    def probe():
        found = client.evaluate(tab_id, DISMISS_PROBE_JS)
        if not isinstance(found, dict) or not isinstance(found.get("visible"), bool):
            raise InteractionError("Cannot inspect DoorDash interstitials")
        return found if found["visible"] else None

    def report(found):
        print(f'  dismissed {found["kind"]} via "{found["button"]}"', flush=True)

    dismissed = dismiss_blockers(
        client, tab_id, probe, max_actions=3, timeout_s=1.5, poll_s=.3,
        before_click=lambda found: human_delay(1.2, 2.8), on_dismiss=report,
    )
    return "; ".join(found["kind"] for found in dismissed) or None


def discovery_page_state(client: CamoufoxRestClient, tab_id: str, **kwargs) -> dict[str, Any]:
    """Get compact evidence about whether the rendered page is menu-usable."""
    state = client.evaluate(tab_id, DISCOVERY_PAGE_STATE_JS, **kwargs) or {}
    if not isinstance(state, dict):
        return {
            "ready_state": "unknown",
            "rendered_menu_card_count": 0,
            "visible_menu_card_count": 0,
            "category_headings": [],
            "problem_signals": ["discovery_page_state_unavailable"],
        }
    problems = state.get("problem_signals") or []
    challenge = page_challenge_signal(state.get("url"), state.get("title"))
    if not challenge and "verify you are human" in problems:
        challenge = "verify you are human"
    if challenge:
        state = {**state, "challenge_signal": challenge, "problem_signals": list(dict.fromkeys([*problems, challenge]))}
    return state


def wait_for_initial_menu_render(
    client: CamoufoxRestClient,
    tab_id: str,
    timeout_s: float = 12.0,
    poll_s: float = 0.4,
    *,
    try_feed: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Wait for a usable menu, giving an observed challenge its own time budget."""
    challenge_wait_s = 0.0
    attempts = 0
    started = time.monotonic()

    def read_state(**kwargs):
        return discovery_page_state(client, tab_id, **kwargs)

    def read():
        nonlocal challenge_wait_s, attempts
        state = read_state()
        if not state.get("challenge_signal") and dismiss_interstitials(client, tab_id):
            state = read_state()
        if state.get("challenge_signal"):
            waited = _wait_for_doordash_challenge(
                read_state, lambda state: state.get("challenge_signal"), state,
                timeout_s=max(0.0, PAGE_CHALLENGE_TIMEOUT_S - challenge_wait_s),
            )
            challenge_wait_s += waited.elapsed_s
            attempts += waited.attempts
            state = waited.value
        return state

    checked_feed = verified_feed = False

    def ready(state):
        nonlocal checked_feed, verified_feed
        if state.get("rendered_menu_card_count", 0) > 0 or state.get("problem_signals"):
            return True
        # A tall store header can keep every menu card off screen. Try the
        # feed once, without parsing it every poll while the page is loading.
        if try_feed and not checked_feed and state.get("feed_candidate") and state.get("category_headings"):
            checked_feed = True
            verified_feed = try_feed(state)
        return verified_feed

    result = poll_until(
        read, ready=ready,
        timeout_s=timeout_s, poll_s=poll_s, clock=lambda: time.monotonic() - challenge_wait_s,
    )
    latest = result.value
    outcome = ("challenge_timeout" if latest.get("challenge_signal") else
               "feed_verified_before_cards" if verified_feed else
               "page_problem_signaled" if any(latest.get(k) for k in (
                   "inactive_notice", "menu_unavailable_notice", "ordering_unavailable_notice")) else
               "menu_cards_rendered" if latest.get("rendered_menu_card_count", 0) > 0 else
               "page_problem_signaled" if latest.get("problem_signals") else "timed_out_without_menu_cards")
    return latest, {
        "outcome": outcome,
        "waited_ms": round((time.monotonic() - started) * 1000),
        "polls": result.attempts + attempts,
    }


def evaluate_discovery_state_with_retry(
    client: CamoufoxRestClient,
    tab_id: str,
    expression: str,
    *,
    is_valid: Callable[[Any], bool],
) -> tuple[Any | None, int]:
    """Retry a transient malformed browser result without advancing the menu.

    A virtualized DoorDash menu can briefly return an empty/null result while a
    scroll is mounting new cards.  Retrying the *same* collection or scroll
    state avoids losing the rest of a menu because of that one response.  A
    request exception is intentionally still allowed to propagate: it denotes
    an unavailable browser, not a malformed state that can safely be retried
    in place.
    """
    result = poll_until(
        lambda: client.evaluate(tab_id, expression), ready=is_valid,
        timeout_s=3, poll_s=lambda: random.uniform(0.45, 0.95),
        max_attempts=MAX_DISCOVERY_STATE_ATTEMPTS,
    )
    return (result.value if result.ready else None), result.attempts - int(result.ready)


def item_section_memberships(item: dict[str, Any]) -> list[str]:
    """Return every observed category for an item, retaining legacy artifacts."""
    raw = item.get("sections")
    values = raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []
    memberships: list[str] = []
    for value in values:
        if isinstance(value, str) and value.strip() and value.strip() not in memberships:
            memberships.append(value.strip())
    legacy = item.get("section")
    if isinstance(legacy, str) and legacy.strip() and legacy.strip() not in memberships:
        memberships.append(legacy.strip())
    return memberships or ["?"]


def merge_discovery_item(previous, current):
    """Keep first useful card fields and every observed DoorDash membership."""
    merged={**previous}
    for field in ('name','card_price','like_percent','like_review_count','like_review_count_text','featured_rank'):
        if merged.get(field) is None or merged.get(field)=='':
            merged[field]=current.get(field)
    sections=[]
    for item in (previous,current):
        for section in (item.get('sections') or [])+[item.get('section')]:
            if section and section not in sections:sections.append(section)
    merged['section']=previous.get('section') or current.get('section')
    merged['sections']=sections
    return merged


def summarize_discovery(
    *,
    items: list[dict[str, Any]],
    initial_page: dict[str, Any],
    final_page: dict[str, Any],
    initial_wait: dict[str, Any],
    stop_reason: str,
    scrolls_attempted: int,
    max_scrolls: int,
    scroll_trace: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a small, inspectable discovery record for the harvest artifact."""
    sections: dict[str, int] = {}
    for item in items:
        for section in item_section_memberships(item):
            sections[section] = sections.get(section, 0) + 1

    problems = list(dict.fromkeys(
        (initial_page.get("problem_signals") or []) + (final_page.get("problem_signals") or [])
    ))
    if problems:
        if stop_reason != "challenge_timeout":
            stop_reason = "page_problem_signaled"
        status = "incomplete"
        page_usable = "no"
    elif not items:
        if stop_reason in {"bottom_stable", "scroll_limit_reached"}:
            stop_reason = "no_menu_items_observed"
        status = "incomplete"
        page_usable = "unknown"
    elif stop_reason in {"bottom_stable", "structured_verified"}:
        status = "complete"
        page_usable = "yes"
    else:
        status = "incomplete"
        page_usable = "yes"

    return {
        "source": "live_structured" if stop_reason == "structured_verified" else "live_virtualized_scroll",
        "status": status,
        "stop_reason": stop_reason,
        "page_usable": page_usable,
        "initial_wait": initial_wait,
        "initial_page": initial_page,
        "final_page": final_page,
        "problem_signals": problems,
        "scrolls_attempted": scrolls_attempted,
        "max_scrolls": max_scrolls,
        "observed_item_count": len(items),
        "observed_sections": sections,
        "scroll_trace": scroll_trace,
    }


def discovery_budget_exhausted(frame: dict[str, Any]) -> bool:
    """Permit extra scrolling for a growing menu or to confirm its bottom."""
    if frame['scrolls'] < DISCOVERY_SCROLL_BUDGET:
        return False
    # A footer can leave no cards visible while the bottom settles. Require
    # prior item evidence, and bound mid-list stalls even if the page moves.
    return not frame['observed_item_count'] or (
        not frame['at_bottom'] and frame['stalled_frames'] > DISCOVERY_STABLE_FRAMES
    )


def _check_feed_identity(feed: dict[str, Any], url: str, menu: str | None) -> None:
    parsed = urlsplit(url)
    path = re.fullmatch(r"/store/[^/]+(?:/(\d+))?/?", parsed.path)
    store = store_id_from_url(url)
    if (parsed.scheme != "https" or parsed.hostname not in {"doordash.com", "www.doordash.com"}
            or not path or not store or feed.get("store_id") != store
            or not isinstance(menu, str) or not menu.isdecimal() or path[1] not in (None, menu)
            or feed.get("mode") != fulfillment_type_from_url(url)):
        raise ValueError("feed_identity_mismatch")


def store_feed_items(feed: dict[str, Any], url: str) -> list[dict[str, Any]]:
    """Bind a projected feed to the live store, then fold placements by item ID."""
    _check_feed_identity(feed, url, feed.get("menu_id"))
    by_id = {}
    groups = feed["groups"]
    if not any(g["items"] and not g["shelf"] for g in groups):
        raise ValueError("no_regular_items")
    # Prefer the regular listing and menu order over a shorter shelf card.
    for group in sorted(groups, key=lambda g: g["shelf"]):
        section = group["section"]
        if not section or not group["category_id"]:
            raise ValueError("missing_category")
        for rank, card in enumerate(group["items"], 1):
            key = card["item_id"]
            if not isinstance(key, str) or not key.isdecimal() or not card["name"]:
                raise ValueError("invalid_card")
            callout = card.get("rating") or ""
            rating = re.search(r"\b(100|[1-9]?\d)%\s*\((\d{1,3}(?:,\d{3})+|\d+)(\+?)\)", callout)
            rank_badge = re.search(r"#(\d+)\s+most liked\b", callout, re.I)
            item = by_id.setdefault(key, {
                "item_id": key, "name": card["name"], "description": None,
                "card_price": None, "like_percent": None, "like_review_count": None,
                "section": section, "sections": [], "category_ids": [], "shelf_positions": {},
            })
            for field in ("description", "card_price"):
                if not item[field] and card.get(field):
                    item[field] = card[field]
            if rating and item["like_percent"] is None:
                item["like_percent"] = int(rating[1])
                item["like_review_count"] = int(rating[2].replace(",", ""))
                item["like_review_count_text"] = rating[2] + rating[3]
            if card.get("featured_rank"):
                item["featured_rank"] = card["featured_rank"]
            elif rank_badge:
                item["featured_rank"] = int(rank_badge[1])
            if group["shelf"]:
                item["shelf_positions"].setdefault(section, rank)
            else:
                if section not in item["sections"]:
                    item["sections"].append(section)
                if group["category_id"] not in item["category_ids"]:
                    item["category_ids"].append(group["category_id"])
    for item in by_id.values():
        if not item["sections"]:
            item["section"] = "Uncategorized"
            item["sections"] = ["Uncategorized"]
    return list(by_id.values())


def _store_listing(row, source):
    """Retain only provider text, with separate provenance from the ratings."""
    result = {}
    if not isinstance(row, dict):
        return result
    name = row.get("name")
    if isinstance(name, str) and name.strip():
        result.update(name=" ".join(name.split()), name_source=source)
    addr = row.get("address")
    if isinstance(addr, dict):
        fields = {key: value.strip() for key, value in addr.items()
                  if isinstance(value, str) and value.strip()}
        if fields.get("streetAddress") or fields.get("displayAddress"):
            result.update(address=fields, address_source=source)
    return result


def _page_listing(page, collection_url, restaurant):
    """Reject a stale or conflicting JSON-LD block without losing a valid menu."""
    row = page.get("listing")
    if not isinstance(row, dict) or not collection_url or page.get("url") != collection_url:
        return {}
    link = row.get("url")
    if isinstance(link, str):
        try:
            store = store_id_from_url(link)
        except ValueError:
            return {}
        if store and store != store_id_from_url(collection_url):
            return {}
    fields = _store_listing(row, "doordash.restaurant_jsonld")
    if (restaurant.get("name") and fields.get("name")
            and restaurant["name"].casefold() != fields["name"].casefold()):
        return {}
    return fields


def read_store_feed(client, tab_id, url, initial_page):
    """Return verified items or a compact rejection reason for the scroll fallback."""
    evidence = {}
    try:
        feed = client.evaluate(tab_id, STORE_FEED_JS)
        if not isinstance(feed, dict) or not feed.get("url"):
            return [], {"error": "invalid_feed"}
        if feed.get("url") != url or initial_page.get("url") != url:
            raise StopDiscovery("collection_state_url_mismatch")
        evidence["layout"] = feed.get("layout")
        if feed.get("error") == "invalid_feed" and isinstance(feed.get("diagnostic"), dict):
            evidence["diagnostic"] = feed["diagnostic"]
        if feed.get("error") == "menu_selection_missing":
            _check_feed_identity(feed, url, feed.get("card_menu_id"))
            evidence["card_menu_id"] = feed["card_menu_id"]
        if feed.get("error"):
            return [], {**evidence, "error": feed["error"]}
        items = store_feed_items(feed, url)
        if feed["layout"] == "apollo":
            if initial_page.get("mosaic_card_count"):
                raise ValueError("layout_mismatch")
            step = client.evaluate(tab_id, COLLECT_STEP_JS)
            if not isinstance(step, dict) or step.get("error"):
                raise ValueError("rendered_cards_unavailable")
            if initial_page.get("rendered_menu_card_count") and not step["items"]:
                raise ValueError("rendered_cards_disappeared")
            by_id = {item["item_id"]: item for item in items}
            for card in step["items"]:
                match = by_id.get(str(card["item_id"]))
                if not match or any(card.get(k) and card[k] != match[k] for k in ("name", "card_price")):
                    raise ValueError("rendered_card_mismatch")
                if card.get("featured_rank"):
                    match["featured_rank"] = card["featured_rank"]
                if match.get("like_percent") is None and card.get("like_percent") is not None:
                    for field in ("like_percent", "like_review_count", "like_review_count_text"):
                        match[field] = card.get(field)
            evidence["rendered_cards"] = len(step["items"])
        elif feed["layout"] == "mosaic" and feed["rendered_cards"] > 0:
            evidence["rendered_cards"] = feed["rendered_cards"]
        else:
            raise ValueError("unknown_layout")
        evidence.update(menu_id=feed["menu_id"], groups=len(feed["groups"]),
                        placements=sum(len(g["items"]) for g in feed["groups"]),
                        unique_items=len(items))
        if isinstance(feed.get("menu_list"), list):
            evidence["menu_list"] = feed["menu_list"]
        if feed.get("display_open_hours") is not None:
            evidence["display_open_hours"] = feed["display_open_hours"]
        if feed.get("menu_name"):
            evidence["menu_name"] = feed["menu_name"]
        observed_at = utc_timestamp()
        rating = feed.get("store_rating") or {}
        restaurant = restaurant_rating(rating.get("score"), rating.get("count"),
                                       "doordash.storeHeader.ratings", observed_at,
                                       display=rating.get("display"))
        if not restaurant:
            header = initial_page.get("store_rating") or {}
            restaurant = restaurant_rating(header.get("score"), header.get("count"),
                                           "doordash.store_header", observed_at)
        restaurant.update(_store_listing(feed.get("listing"), "doordash.storeHeader"))
        if restaurant:
            evidence["restaurant"] = restaurant
        for item in items:
            stamp_feedback(item, "doordash." + feed["layout"] + ".menu_card", observed_at)
        return items, evidence
    except StopDiscovery:
        raise
    except (KeyError, TypeError, AttributeError, RuntimeError) as exc:
        if evidence.get("layout") == "mosaic":
            evidence["diagnostic"] = {"stage": "projection", "type": type(exc).__name__}
        return [], {**evidence, "error": "invalid_feed"}
    except ValueError as error:
        reason = str(error)
        return [], {**evidence, "error": reason if re.fullmatch("[a-z_]+", reason) else "invalid_feed"}


def _wait_for_store_menu(client, tab_id, *, store_id=None):
    """Keep a verified early inventory, or let the normal card wait finish."""
    early = None

    def try_feed(page):
        nonlocal early
        live = page.get("url") or ""
        if not live or (store_id is not None and store_id_from_url(live) != str(store_id)):
            return False
        reset = client.evaluate(tab_id, RESET_COLLECTION_JS)
        if not isinstance(reset, dict) or reset.get("url") != live:
            return False
        items, evidence = read_store_feed(client, tab_id, live, page)
        if not items:
            return False
        early = (items, evidence)
        return True

    page, wait = wait_for_initial_menu_render(client, tab_id, try_feed=try_feed)
    return page, wait, early


def collect_items(
    client: CamoufoxRestClient,
    tab_id: str,
    max_scrolls: int | None = None,
    checkpoint_path: Path | None = None,
    checkpoint_callback: Callable[[list[dict[str, Any]]], None] | None = None,
    progress_callback: Callable | None = None,
    blocked_screenshot: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Adapt shared traversal to DoorDash's URL-bound cards and evidence schema."""
    adaptive = max_scrolls is None
    if adaptive:
        max_scrolls = DISCOVERY_SCROLL_CEILING
    if type(max_scrolls) is not int or max_scrolls<0:
        raise ValueError('Invalid discovery scroll budget')
    items = []
    initial_page = {"ready_state":"unknown", "rendered_menu_card_count":0,
                    "visible_menu_card_count":0, "category_headings":[], "problem_signals":[]}
    final_page = initial_page
    initial_wait = {"outcome":"not_started", "waited_ms":0, "polls":0}
    progress = {'scrolls':0,'frames':0,'scroll_trace':[],'stop_reason':None}
    collection_url = None
    structured = None
    browser_error = None
    retries = {'collection_step':0,'scroll_state':0}
    reload_diagnostics = {}

    def save_progress(observed, snapshot):
        nonlocal items, progress
        items, progress = observed, snapshot
        if checkpoint_path and progress.get('stop_reason') != 'challenge_timeout':
            write_json_checkpoint(checkpoint_path, items)
        if checkpoint_callback:checkpoint_callback(items)
        if progress_callback:progress_callback(items,snapshot)

    def read_items():
        step, invalid = evaluate_discovery_state_with_retry(client,tab_id,COLLECT_STEP_JS,
            is_valid=lambda value: isinstance(value,dict) and (bool(value.get('error')) or isinstance(value.get('items'),list)))
        retries['collection_step'] += invalid
        if step is None:raise StopDiscovery('collection_step_invalid')
        if step.get('error'):raise StopDiscovery(str(step['error']))
        visible={str(item['item_id']) for item in step['items'] if isinstance(item,dict) and item.get('item_id') not in (None,'') and item.get('in_viewport',True)}
        items=[{k:v for k,v in item.items() if k!='in_viewport'} if isinstance(item,dict) else item for item in step['items']]
        return Observation(items,{key:step.get(key) for key in ('eligible_cards_in_view','selector_counts')},visible)

    def valid_position(value):
        if not isinstance(value,dict):return False
        try:Viewport(value.get('y'),value.get('viewport'),value.get('h'))
        except ValueError:return False
        return True

    def read_position():
        value,invalid=evaluate_discovery_state_with_retry(client,tab_id,SCROLL_STATE_JS,is_valid=valid_position)
        retries['scroll_state']+=invalid
        if value is None:raise StopDiscovery('scroll_state_unavailable')
        return Viewport(value['y'],value['viewport'],value['h'])

    def reload_collection():
        if not store_id_from_url(collection_url) or (structured or {}).get('error') in {
                'feed_identity_mismatch', 'apollo_identity_mismatch', 'card_identity_mismatch'}:
            reload_diagnostics["skip_reason"] = "unverified_store_or_mode"
            return False

        def restore():
            nonlocal initial_page, initial_wait, final_page
            initial_page, initial_wait = wait_for_initial_menu_render(client, tab_id)
            final_page = initial_page
            if initial_wait['outcome'] == 'challenge_timeout':
                raise StopDiscovery('challenge_timeout')
            if initial_page.get('problem_signals'):
                raise StopDiscovery('page_problem_signaled')
            # The collection URL also binds fulfillment and menu selection.
            reset = client.evaluate(tab_id, RESET_COLLECTION_JS)
            if not isinstance(reset, dict) or reset.get('url') != collection_url:
                raise StopDiscovery('collection_state_url_mismatch')

        refreshed = reload_stalled_menu(client, tab_id, matches_url=lambda url: url == collection_url,
                                        restore=restore, diagnostics=reload_diagnostics)
        # Capture the verified storefront before any further collection or dismissal.
        if not refreshed and blocked_screenshot and reload_diagnostics.get("skip_reason") in {
                "dialog_visible", "challenge_frame", "dialog_and_challenge_frame", "dialog_or_challenge_frame"}:
            try:
                image = client.screenshot(tab_id)
                if not isinstance(image, bytes) or not image.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError("Invalid screenshot")
                atomic_write(blocked_screenshot, image)
                reload_diagnostics["screenshot"] = "saved"
            except (OSError, ValueError, requests.RequestException):
                # An evidence failure must not replace the original stall diagnosis.
                reload_diagnostics["screenshot"] = "failed"
        return refreshed

    try:
        initial_page, initial_wait, early = _wait_for_store_menu(client, tab_id)
        final_page=initial_page
        if initial_wait['outcome'] in {'page_problem_signaled', 'challenge_timeout'}:
            raise StopDiscovery(initial_wait['outcome'])
        if early:
            collection_url = initial_page["url"]
            candidate, structured = early
        else:
            reset = client.evaluate(tab_id, RESET_COLLECTION_JS)
            if not isinstance(reset, dict) or not isinstance(reset.get('url'), str):
                raise StopDiscovery('collection_state_reset_failed')
            collection_url = reset['url']
            candidate = []
            if initial_page.get("feed_candidate"):
                candidate, structured = read_store_feed(client, tab_id, collection_url, initial_page)
        if (structured or {}).get("error") == "menu_selection_missing":
            # Scrolling can't establish which menu is active. Retain fresh
            # fulfillment evidence without promoting the card menu to a selection.
            final_page = discovery_page_state(client, tab_id)
            if final_page.get("url") != collection_url:
                raise StopDiscovery("collection_state_url_mismatch")
            raise StopDiscovery("menu_selection_missing")
        if candidate:
            final_page = discovery_page_state(client, tab_id)
            if final_page.get("problem_signals"):
                raise StopDiscovery("page_problem_signaled")
            if final_page.get("url") != collection_url:
                raise StopDiscovery("collection_state_url_mismatch")
            if structured["layout"] == "apollo" and final_page.get("mosaic_card_count"):
                raise StopDiscovery("layout_mismatch")
            save_progress(candidate, {**progress, "phase": "finished", "frames": 1,
                                      "observed_item_count": len(candidate),
                                      "stop_reason": "structured_verified"})
        else:
            scroll_into_view(client,tab_id,lambda:client.evaluate(tab_id,SCROLL_TOP_PROBE_JS),
                             max_scrolls=3,before_probe=lambda:dismiss_interstitials(client,tab_id))
            time.sleep(1.)
            pacing=Pacing({'discovery_scroll':(.85,1.55),'overlap_recovery':(1.6,2.6)})
            result=discover(read_items,read_position,lambda amount:client.scroll(tab_id,amount),
                lambda item:str(item['item_id']) if item.get('item_id') not in (None,'') else None,
                merge=merge_discovery_item,max_scrolls=max_scrolls,stable_bottom_frames=DISCOVERY_STABLE_FRAMES,
                scroll_limit_reached=discovery_budget_exhausted if adaptive else None,
                max_scroll_pixels=700,bottom_tolerance=2,
                before_read=lambda:dismiss_interstitials(client,tab_id),
                on_progress=save_progress,settle=lambda:pacing.pause('discovery_scroll'),
                reload_on_stall=reload_collection,
                scroll_back=lambda amount:client.scroll(tab_id,amount,direction='up'),
                recovery_settle=lambda:pacing.pause('overlap_recovery'),
                browser_errors=(requests.RequestException,))
            items,progress=result.items,result.progress
            browser_error=result.error
            if browser_error is None:final_page=discovery_page_state(client,tab_id)
    except StopDiscovery as error:
        save_progress(items,{**progress,'phase':'finished','stop_reason':error.reason})
    except requests.RequestException as error:
        browser_error=error
        save_progress(items,{**progress,'phase':'finished','stop_reason':'browser_error'})

    reason=progress['stop_reason']
    if (reload := progress.get("scroll_reload")) and reload["outcome"] == "skipped":
        reload.update(reload_diagnostics)
    if reason == "bottom_stable" and (initial_page.get("mosaic_card_count") or final_page.get("mosaic_card_count")):
        # Legacy scrolling cannot identify Mosaic-only cards by stable ID.
        reason = "unverified_mosaic_inventory"
    if reason=='browser_error':reason='browser_lost_during_discovery'
    trace=[{'step':row['frame'],'observed_item_count':row['observed_item_count'],
            'new_items_since_previous_step':row['new_items'],'updated_items':row['updated_items'],
            'scroll_y':row['scroll_y'],'scroll_height':row['scroll_height'],
            'viewport_height':row['viewport_height'],'at_bottom':row['at_bottom'],
            'stable_steps':row['stalled_frames'],'stable_bottom_frames':row['stable_bottom_frames'],
            'stationary_frames':row['stationary_frames'],**row['extraction']}
           for row in progress['scroll_trace']]
    discovery=summarize_discovery(items=items,initial_page=initial_page,final_page=final_page,
        initial_wait=initial_wait,stop_reason=reason,scrolls_attempted=progress['scrolls'],
        max_scrolls=max_scrolls,scroll_trace=trace)
    if adaptive:
        discovery['initial_scroll_budget'] = DISCOVERY_SCROLL_BUDGET
    if structured is not None:
        discovery["structured"] = structured
    if discovery["status"] == "complete":
        restaurant = dict((structured or {}).get("restaurant") or {})
        if "rating" not in restaurant:
            header = final_page.get("store_rating") or initial_page.get("store_rating") or {}
            restaurant.update(restaurant_rating(header.get("score"), header.get("count"),
                                                "doordash.store_header", utc_timestamp()))
        restaurant = {**_page_listing(final_page, collection_url, restaurant), **restaurant}
        if restaurant:
            discovery["restaurant"] = restaurant
        if reason != "structured_verified":
            observed_at = utc_timestamp()
            for item in items:
                stamp_feedback(item, "doordash.menu_card", observed_at)
    discovery['traversal']=progress
    discovery['overlap_review_required']=progress.get('overlap_review_required',False)
    if any(retries.values()):discovery['transient_evaluation_retries']={k:v for k,v in retries.items() if v}
    if browser_error is not None:
        discovery['browser_error']={'kind':'camofox_evaluate_error','message':response_excerpt(browser_error)}
    if collection_url:
        selectors = (['[data-testid^="rx-item-card-"]'] if structured and structured.get("layout") == "mosaic"
                     and reason == "structured_verified" else list(MENU_CARD_SELECTORS))
        discovery["collection_state"] = {"url": collection_url, "selector_contract": selectors}
    return items,discovery


def build_harvest_status(
    *,
    selected_items: list[dict[str, Any]],
    results: list[dict[str, Any]],
    discovery: dict[str, Any],
    selection: dict[str, Any],
    finished: bool,
) -> dict[str, Any]:
    """Summarize exactly why a harvest can, or cannot, claim completeness.

    ``complete`` is intentionally conservative.  It means every selected item
    received an itemPage payload *and* the selection represents an unbounded
    live discovery that reached the bottom-of-menu condition.  It never means
    merely "the loop ended without raising an exception."
    """
    selected_ids = {str(item["item_id"]) for item in selected_items if item.get("item_id")}
    successful_ids = {
        str(item["item_id"])
        for item in results
        if item.get("item_id") and isinstance(item.get("item_page"), dict)
    }
    failed = [
        {
            "item_id": item.get("item_id"),
            "name": item.get("name"),
            "menu_position": item.get("menu_position"),
            "error": item.get("error") or "itemPage was not captured",
            "capture": item.get("item_page_capture"),
        }
        for item in results
        if item.get("item_id") and not isinstance(item.get("item_page"), dict)
    ]
    progress = capture_progress(selected_ids, successful_ids,
                                (str(item['item_id']) for item in failed))
    failed_ids = set(progress['failed_keys'])
    failed = [item for item in failed if str(item['item_id']) in failed_ids]
    pending_ids = progress['pending_keys']

    reasons: list[str] = []
    if not finished:
        reasons.append("item_page_capture_in_progress")
    if discovery.get("status") != "complete":
        reasons.append(f"discovery_{discovery.get('stop_reason') or 'not_verified'}")
    if selection.get("source") != "live_discovery":
        reasons.append("item_selection_not_live_verified")
    if selection.get("sample_per_section"):
        reasons.append("item_selection_sampled")
    if selection.get("item_limit"):
        reasons.append("item_selection_limited")
    if not selected_ids:
        reasons.append("no_items_selected")
    if failed:
        reasons.append("item_page_failures")
    if pending_ids:
        reasons.append("item_page_captures_pending")

    if not finished:
        state = "in_progress"
    elif reasons:
        state = "incomplete"
    else:
        state = "complete"

    return {
        "schema_version": 2,
        "state": state,
        "reasons": reasons,
        "discovery": discovery,
        "selection": selection,
        "counts": {
            "selected_items": progress["selected_items"],
            "successful_item_pages": progress["successful"],
            "failed_item_pages": progress["failed"],
            "pending_item_pages": progress["pending"],
        },
        "failed_items": failed,
        "pending_item_ids": pending_ids,
    }


def write_harvest(
    path: Path,
    store_url: str,
    store_id: str,
    results: list[dict[str, Any]],
    *,
    selected_items: list[dict[str, Any]],
    discovery: dict[str, Any],
    selection: dict[str, Any],
    finished: bool,
    item_feedback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Checkpoint. Called periodically during the run, not just at the end - a
    143-item harvest is ~25 minutes and the browser has been observed dying
    mid-run (see recover_tab), which previously discarded every completed
    fetch."""
    ordered = sorted(results, key=lambda r: r.get("menu_position", 0))
    harvest = build_harvest_status(
        selected_items=selected_items,
        results=ordered,
        discovery=discovery,
        selection=selection,
        finished=finished,
    )
    write_json_checkpoint(path, compact_doordash_harvest({
        "source_url": store_url,
        "store_id": store_id,
        # Keep the existing top-level field for the offline parser and older
        # artifacts.  It is derived from the evidence-bearing state above,
        # never supplied by a caller as an optimistic assertion.
        "complete": harvest["state"] == "complete",
        "harvest": harvest,
        "item_feedback": item_feedback if item_feedback is not None else card_feedback(selected_items),
        **({"restaurant": discovery["restaurant"]} if discovery.get("restaurant") else {}),
        "items": ordered,
    }))
    return harvest


def fulfillment_type_from_url(url: str) -> str:
    """Preserve DoorDash's meaningful pickup flag while ignoring tracking."""
    pickup = parse_qs(urlsplit(url).query).get("pickup", ["false"])[-1]
    return "Pickup" if pickup.lower() == "true" else "Delivery"


def canonical_store_url(url: str) -> str:
    """Normalize a store request without discarding its fulfillment mode."""
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    query = "pickup=true" if fulfillment_type_from_url(url) == "Pickup" else ""
    return urlunsplit((parsed.scheme, parsed.netloc, path, query, ""))


def store_id_from_url(url: str) -> str | None:
    """Extract DoorDash's store ID from its normal ``/store/<slug-id>/...`` URL."""
    parts = [part for part in urlsplit(url).path.split("/") if part]
    try:
        store_index = parts.index("store")
    except ValueError:
        return None
    for part in parts[store_index + 1:]:
        suffix = part.rsplit("-", 1)[-1]
        if suffix.isdigit():
            return suffix
    return None


def harvest_source_url(
    store_id: str,
    live_url: str,
    requested_url: str | None,
    saved_url: str | None,
    *,
    previous_collection_url: str | None = None,
    collection_url: str | None = None,
) -> str:
    """Bind a verified DoorDash redirect to the existing history/checkpoint key.

    The saved slug must be the one explicitly opened or the one verified on the
    live tab. A missing menu suffix may be filled in, but explicit menu IDs
    must agree across all evidence, even if the initial tab omitted its ID.
    """
    live = canonical_store_url(live_url)
    requested = canonical_store_url(requested_url) if requested_url else live
    saved = canonical_store_url(saved_url) if saved_url is not None else live
    origin = urlsplit(live)
    if origin.scheme != "https" or origin.netloc not in ("www.doordash.com", "doordash.com"):
        raise ValueError("Invalid DoorDash origin")
    menus = set()

    def store_segment(url: str) -> str:
        parsed = urlsplit(url)
        if (parsed.scheme, parsed.netloc, parsed.query) != (origin.scheme, origin.netloc, origin.query):
            raise ValueError("DoorDash origin or fulfillment mismatch")
        match = re.fullmatch(r"/(?:en/)?store/((?:[^/]+-)?([0-9]+))(?:/([0-9]+))?", parsed.path)
        if not match or match[2] != store_id:
            raise ValueError("DoorDash store path or ID mismatch")
        if match[3]:
            menus.add(match[3])
        return unquote(match[1])

    verified = store_segment(live)
    aliases = {verified, store_segment(requested)}
    if store_segment(saved) not in aliases:
        raise ValueError("DoorDash checkpoint slug mismatch")
    if previous_collection_url and store_segment(canonical_store_url(previous_collection_url)) not in aliases:
        raise ValueError("DoorDash previous collection slug mismatch")
    if collection_url is not None and store_segment(canonical_store_url(collection_url)) != verified:
        raise ValueError("DoorDash collection slug mismatch")
    if len(menus) > 1:
        raise ValueError("DoorDash menu ID mismatch")
    return saved


def same_store_collection_url(
    collection_url: str, verified_store_url: str, *, requested_url: str | None = None,
    saved_url: str | None = None, previous_collection_url: str | None = None,
) -> bool:
    """Validate the collection against the verified tab and any earlier menu IDs."""
    try:
        store_id = store_id_from_url(verified_store_url)
        if not store_id:
            return False
        harvest_source_url(store_id, verified_store_url, requested_url, saved_url,
                           previous_collection_url=previous_collection_url, collection_url=collection_url)
    except ValueError:
        return False
    return True


def verify_tab_store(client: CamoufoxRestClient, tab_id: str, store_id: str) -> dict[str, Any]:
    """Require a live tab to identify itself as the intended DoorDash store."""
    try:
        state = read_page_identity(client, tab_id)
    except requests.RequestException as exc:
        return {"status": "unavailable", "message": response_excerpt(exc)}
    url = state.get("url")
    if not isinstance(url, str) or not url:
        return {"status": "unverified", "message": "location.href was unavailable"}
    challenge = page_challenge_signal(url, state.get("title"))
    if challenge:
        return {"status": "challenge_timeout", "message": challenge}
    observed_store_id = store_id_from_url(url)
    if observed_store_id is None:
        return {"status": "unverified", "url": canonical_store_url(url), "message": "store ID not present in URL"}
    if observed_store_id != str(store_id):
        return {
            "status": "mismatch",
            "url": canonical_store_url(url),
            "expected_store_id": str(store_id),
            "observed_store_id": observed_store_id,
        }
    return {"status": "match", "url": canonical_store_url(url), "store_id": observed_store_id}


def selection_contract(selection: dict[str, Any]) -> dict[str, Any]:
    """The fields that make a checkpoint's requested item set comparable."""
    return {
        key: selection.get(key)
        for key in (
            "source",
            "sample_per_section",
            "sample_seed",
            "item_limit",
            "incremental_per_section",
            "incremental_mean_per_section",
            "fulfillment_type",
        )
    }


def checkpoint_fulfillment_error(document: dict[str, Any], fulfillment_type: str) -> str | None:
    """Old checkpoints did not record request mode, so cannot be safely reused."""
    selection = (document.get("harvest") or {}).get("selection") or {}
    recorded = selection.get("fulfillment_type")
    if recorded is None:
        return "checkpoint_fulfillment_unverified"
    if recorded != fulfillment_type:
        return "checkpoint_fulfillment_mismatch"
    for item in document.get("items") or []:
        if isinstance(item.get("item_page"), dict):
            recorded = (item.get("item_page_capture") or {}).get("fulfillment_type")
            if recorded != fulfillment_type:
                return "checkpoint_item_fulfillment_unverified_or_mismatched"
    return None


def merged_section_memberships(*records: dict[str, Any]) -> list[str]:
    memberships: list[str] = []
    for record in records:
        values = record.get("sections")
        if not isinstance(values, list):
            values = [record.get("section")]
        for value in values:
            if isinstance(value, str) and value and value not in memberships:
                memberships.append(value)
    return memberships


def merge_checkpoint_item(checkpoint_item: dict[str, Any], selected_item: dict[str, Any]) -> dict[str, Any]:
    """Retain a validated payload while refreshing current discovery metadata."""
    merged = {**checkpoint_item, **selected_item}
    # A current sighting supersedes old memberships. Historical categories live
    # in the observation ledger, not in today's card's category list.
    memberships = merged_section_memberships(selected_item) or merged_section_memberships(checkpoint_item)
    if memberships:
        merged["sections"] = memberships
        merged["section"] = memberships[0]
    # A fresh live discovery must update the current observation without
    # erasing when the item was first seen in this harvest's observation
    # history.  Older checkpoints simply acquire their first timestamp when
    # they are next observed live.
    first_seen_at = checkpoint_item.get("first_seen_at") or selected_item.get("first_seen_at")
    if isinstance(first_seen_at, str) and first_seen_at:
        merged["first_seen_at"] = first_seen_at
    last_seen_at = selected_item.get("last_seen_at") or checkpoint_item.get("last_seen_at")
    if isinstance(last_seen_at, str) and last_seen_at:
        merged["last_seen_at"] = last_seen_at
    first_seen_sections = checkpoint_item.get("first_seen_sections") or selected_item.get("first_seen_sections")
    if isinstance(first_seen_sections, list):
        merged["first_seen_sections"] = first_seen_sections
    last_seen_sections = selected_item.get("last_seen_sections") or checkpoint_item.get("last_seen_sections")
    if isinstance(last_seen_sections, list):
        merged["last_seen_sections"] = last_seen_sections
    return merged


def upsert_capture_result(results_by_id: dict[str, dict[str, Any]], result: dict[str, Any]) -> None:
    """Keep one coherent record per DoorDash item across retries and resumes."""
    item_id = result.get("item_id")
    if item_id is None:
        return
    key = str(item_id)
    existing = results_by_id.get(key)
    if existing and isinstance(existing.get("item_page"), dict) and not isinstance(result.get("item_page"), dict):
        # A later transient failure must not overwrite an already validated
        # payload from this same verified selection.
        return
    if existing:
        result = merge_checkpoint_item(existing, result)
    if isinstance(result.get('item_page'),dict):
        result.pop('error',None)
    results_by_id[key] = result


def ordered_capture_results(results_by_id: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(results_by_id.values(), key=lambda result: result.get("menu_position", 0))


def read_harvest_checkpoint(path: Path) -> dict[str, Any] | None:
    document = load_checkpoint(path)
    if document is None:
        return None
    if 'snapshots' in document or ('state' in document and 'discovery' in document):
        raise CheckpointError(path, 'checkpoint_not_harvest', 'discovery sidecar')
    try:
        if 'items' in document:
            validate_object(document, fields={'items': list})
            for item in document['items']:
                validate_object(item)
        if 'harvest' in document:
            harvest = validate_object(document['harvest'])
            if 'selection' in harvest:
                validate_object(harvest, fields={'selection': dict})
            if harvest.get('schema_version') == 2:
                validate_object(document, fields={'items': list})
                validate_object(harvest, fields={'selection': dict})
        for item in document.get('items', []):
            if item.get('item_page_capture') is not None:
                validate_object(item, fields={'item_page_capture': dict})
    except ValueError as exc:
        raise CheckpointError(path, 'checkpoint_invalid_schema', str(exc)) from exc
    return expand_doordash_harvest(document)


def load_previous(
    path: Path,
    *,
    store_url: str,
    store_id: str,
    selection: dict[str, Any],
    selected_items: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Reuse only checkpoint successes proven compatible with this exact run.

    Pre-contract artifacts are deliberately not resumed: their store, discovery,
    and selection evidence is insufficient to prove they belong to this run.
    They remain fully usable by the offline parser.
    """
    try:
        doc = read_harvest_checkpoint(path)
    except CheckpointError as exc:
        return {}, exc.reason
    if doc is None:
        return {}, None
    harvest = doc.get("harvest")
    try:
        validate_object(harvest, schema_version=2)
    except ValueError:
        return {}, "checkpoint_has_no_compatible_harvest_contract"
    if str(doc.get("store_id")) != str(store_id):
        return {}, "checkpoint_store_id_mismatch"
    mode_error = checkpoint_fulfillment_error(doc, fulfillment_type_from_url(store_url))
    if mode_error:
        return {}, mode_error
    if canonical_store_url(str(doc.get("source_url") or "")) != canonical_store_url(store_url):
        return {}, "checkpoint_store_url_mismatch"
    if selection_contract(harvest.get("selection") or {}) != selection_contract(selection):
        return {}, "checkpoint_selection_mismatch"

    selected_by_id = {str(item["item_id"]): item for item in selected_items if item.get("item_id")}
    previous: dict[str, dict[str, Any]] = {}
    for item in doc.get("items") or []:
        item_id = item.get("item_id")
        if item_id is None or not isinstance(item.get("item_page"), dict):
            continue
        selected_item = selected_by_id.get(str(item_id))
        if selected_item is None:
            continue
        previous[str(item_id)] = merge_checkpoint_item(item, selected_item)
    return previous, None


def load_incremental_checkpoint(
    path: Path,
    *,
    store_url: str,
    store_id: str,
    all_items: list[dict[str, Any]],
    incremental_per_section: int | None,
    incremental_mean_per_section: float | None,
    incremental_target_fraction: float | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str], int | None, str | None]:
    """Load the aggregate results plus the one active incremental batch.

    Unlike diagnostic sampling, this mode grows one harvest artifact toward a
    complete menu.  The selected ids themselves are checkpointed, so a
    browser/process interruption resumes that exact batch without requiring a
    predictable random seed.
    """
    try:
        doc = read_harvest_checkpoint(path)
    except CheckpointError as exc:
        return {}, [], None, exc.reason
    if doc is None:
        return {}, [], None, None
    harvest = doc.get("harvest")
    try:
        validate_object(harvest, schema_version=2)
    except ValueError:
        return {}, [], None, "checkpoint_has_no_compatible_harvest_contract"
    if str(doc.get("store_id")) != str(store_id):
        return {}, [], None, "checkpoint_store_id_mismatch"
    mode_error = checkpoint_fulfillment_error(doc, fulfillment_type_from_url(store_url))
    if mode_error:
        return {}, [], None, mode_error
    if canonical_store_url(str(doc.get("source_url") or "")) != canonical_store_url(store_url):
        return {}, [], None, "checkpoint_store_url_mismatch"
    selection = harvest.get("selection") or {}
    previous_uses_poisson = (
        selection.get("incremental_mean_per_section") is not None
        or selection.get("incremental_target_fraction") is not None
    )
    current_uses_poisson = incremental_mean_per_section is not None or incremental_target_fraction is not None
    # A Poisson mean is deliberately jittered per job.  The active item IDs
    # are already committed in the checkpoint, so a new mean should govern
    # only the *next* batch, not discard the unfinished one.  Switching
    # sampling families still invalidates the active batch.
    selection_changed = previous_uses_poisson != current_uses_poisson
    if not previous_uses_poisson and not current_uses_poisson:
        selection_changed = selection_changed or selection.get("incremental_per_section") != incremental_per_section

    current_by_id = {str(item["item_id"]): item for item in all_items if item.get("item_id") is not None}
    results: dict[str, dict[str, Any]] = {}
    for previous in doc.get("items") or []:
        item_id = previous.get("item_id")
        if item_id is None or previous.get("daypart_variant") is True:
            continue
        key = str(item_id)
        # Keep historical successful data even if an item was removed from the
        # current menu; refresh current metadata whenever it still exists.
        results[key] = merge_checkpoint_item(previous, current_by_id[key]) if key in current_by_id else previous

    if selection_changed:
        # The selected active batch belongs to the old sampling strategy and
        # must not be resumed.  Successful GraphQL responses, however, remain
        # valid evidence for this same store and are safely carried forward so
        # changing an incremental mode never discards or needlessly re-fetches
        # those item pages.
        successes = {
            item_id: result for item_id, result in results.items()
            if isinstance(result.get("item_page"), dict)
        }
        return successes, [], None, "checkpoint_incremental_selection_changed"

    active_ids = selection.get("active_batch_item_ids") or []
    if not isinstance(active_ids, list) or not all(isinstance(value, str) for value in active_ids):
        return {}, [], None, "checkpoint_active_batch_invalid"
    seed = selection.get("active_batch_seed")
    if seed is not None and not isinstance(seed, int):
        return {}, [], None, "checkpoint_active_batch_seed_invalid"
    return results, active_ids, seed, None


def discovery_checkpoint_path(harvest_path: Path) -> Path:
    return harvest_path.with_name(f"{harvest_path.stem}.discovery.json")


def discovery_history_path(harvest_path: Path) -> Path:
    """Observation history that survives replacement of the current sidecar."""
    return harvest_path.with_name(f"{harvest_path.stem}.discovery-history.json")


def utc_timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def stamp_live_discovery_items(items: list[dict[str, Any]], observed_at: str) -> None:
    """Attach this run's observation time and current category membership."""
    for item in items:
        sections = item_section_memberships(item)
        item["first_seen_at"] = observed_at
        item["last_seen_at"] = observed_at
        item["first_seen_sections"] = sections
        item["last_seen_sections"] = sections


def discovery_snapshot(items: list[dict[str, Any]], discovery: dict[str, Any], observed_at: str) -> dict[str, Any]:
    """Compact time-stamped view of one menu discovery, with no item-page data."""
    category_items: dict[str, list[str]] = {}
    item_ids: list[str] = []
    for item in items:
        item_id = item.get("item_id")
        if item_id is None:
            continue
        item_id_text = str(item_id)
        item_ids.append(item_id_text)
        for section in item_section_memberships(item):
            category_items.setdefault(section, []).append(item_id_text)
    return {
        "observed_at": observed_at,
        "state": discovery.get("status"),
        "stop_reason": discovery.get("stop_reason"),
        "overlap_review_required": discovery.get("overlap_review_required",
            discovery.get("traversal", {}).get("overlap_review_required", False)),
        "overlap_gaps": copy.deepcopy(discovery.get("traversal", {}).get("overlap_gaps", [])),
        "item_ids": sorted(set(item_ids)),
        "categories": {section: sorted(set(ids)) for section, ids in sorted(category_items.items())},
    }


def update_discovery_history(
    path: Path,
    *,
    store_url: str,
    store_id: str,
    items: list[dict[str, Any]],
    discovery: dict[str, Any],
    observed_at: str,
    started_at: str | None = None,
    timezone: str | None = None,
    verified_tab_url: str | None = None,
    requested_url: str | None = None,
    previous_collection_url: str | None = None,
) -> dict[str, Any]:
    """DoorDash projection; generic storage/absence semantics live in the library."""
    scope = discovery_history_scope(store_url, store_id)
    collection_url = (discovery.get('collection_state') or {}).get('url')
    if collection_url and not same_store_collection_url(
        collection_url, verified_tab_url or store_url, requested_url=requested_url, saved_url=store_url,
        previous_collection_url=previous_collection_url,
    ):
        raise ValueError(
            f"Discovery collection URL differs from the verified store/mode: "
            f"{canonical_store_url(collection_url)!r} != {scope['source_url']!r}"
        )
    snapshot = discovery_snapshot(items, discovery, observed_at)
    warnings = ['overlap_review_required'] if snapshot['overlap_review_required'] else []
    if any(item_section_memberships(item) == ['?'] for item in items):
        warnings.append('unknown_category_membership')
    return record_observation(path, scope=scope,
        upgrade=lambda old: upgrade_discovery_history(old, scope),
        items=[{'item_id': str(item['item_id']), 'category_ids': item_section_memberships(item),
                'fields': {key: item[key] for key in ('name', 'card_price', 'description') if key in item}}
               for item in items if item.get('item_id') is not None],
        categories={name: name for name in snapshot['categories']},
        started_at=started_at or observed_at, finished_at=observed_at, timezone=timezone,
        context={'schedule_kind': 'unverified', 'mode_evidence': 'page_url',
                 'timezone_evidence': 'configured' if timezone else 'unknown'},
        complete=discovery.get('status') == 'complete',
        stop_reason=discovery.get('stop_reason') or 'unknown', warnings=warnings,
        diagnostics={key: snapshot[key] for key in ('state', 'overlap_review_required', 'overlap_gaps')})


def discovery_history_scope(store_url, store_id):
    return {'provider': 'doordash', 'restaurant_id': str(store_id),
            'source_url': canonical_store_url(store_url),
            'order_mode': fulfillment_type_from_url(store_url).lower()}


def upgrade_discovery_history(old, scope):
    """Project v1 sightings without inventing their missing window/context."""
    validate_object(old, schema_version=1, fields={'snapshots': list, 'items': dict, 'categories': dict})
    if discovery_history_scope(old.get('source_url') or '', old.get('store_id')) != scope:
        raise ValueError('Legacy discovery history store/mode mismatch')
    history = new_history(scope)
    for index, previous in enumerate(old['snapshots']):
        validate_object(previous, fields={'item_ids': list, 'categories': dict, 'observed_at': str})
        memberships = {item_id: [] for item_id in previous['item_ids']}
        for category, ids in previous['categories'].items():
            if not isinstance(ids, list):
                raise ValueError('Invalid legacy category membership')
            for item_id in ids:
                if item_id not in memberships:
                    raise ValueError('Unresolved legacy item membership')
                memberships[item_id].append(category)
        warnings = ['legacy_context_unverified']
        if previous.get('overlap_review_required'):
            warnings.append('overlap_review_required')
        key, inventory, snapshot = make_observation(
            items=[{'item_id': key, 'category_ids': values} for key, values in memberships.items()],
            categories={name: name for name in previous['categories']},
            started_at=previous['observed_at'], finished_at=previous['observed_at'], timezone=None,
            context={'schedule_kind': 'unverified', 'timezone_evidence': 'legacy_unknown'},
            complete=previous.get('state') == 'complete', stop_reason=previous.get('stop_reason') or 'unknown',
            warnings=warnings, observation_id=f'legacy-{index}',
            diagnostics={key: value for key, value in previous.items() if key not in ('item_ids', 'categories', 'observed_at')})
        history['inventories'].setdefault(key, inventory)
        history['snapshots'].append(snapshot)
    return history


def read_discovery_history(path):
    """Read either version without rewriting the source or creating an archive."""
    old = load_checkpoint(path)
    if old is None:
        return None
    scope = old.get('scope') if old.get('schema_version') == 2 else discovery_history_scope(old.get('source_url') or '', old.get('store_id'))
    if not isinstance(scope, dict) or scope.get('provider') != 'doordash':
        raise CheckpointError(path, 'observation_history_scope_mismatch')
    return read_history(path, scope=scope, upgrade=lambda document: upgrade_discovery_history(document, scope))


def write_discovery_checkpoint(
    path: Path,
    *,
    store_url: str,
    store_id: str,
    items: list[dict[str, Any]],
    discovery: dict[str, Any] | None,
    state: str,
) -> None:
    write_json_checkpoint(path, {
        "schema_version": 1,
        "state": state,
        "source_url": store_url,
        "store_id": str(store_id),
        "discovery": discovery,
        "items": items,
    })


def load_completed_discovery_checkpoint(
    path: Path,
    *,
    store_url: str,
    store_id: str,
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None, str | None]:
    """Return only a fully completed discovery sidecar for this exact store."""
    try:
        doc = load_checkpoint(path, schema_version=1)
    except CheckpointError as exc:
        return None, None, 'discovery_' + exc.reason
    if doc is None:
        return None, None, None
    discovery = doc.get("discovery")
    if doc.get("schema_version") != 1 or doc.get("state") != "complete" or not isinstance(discovery, dict):
        return None, None, "discovery_checkpoint_not_complete"
    if str(doc.get("store_id")) != str(store_id):
        return None, None, "discovery_checkpoint_store_id_mismatch"
    if canonical_store_url(str(doc.get("source_url") or "")) != canonical_store_url(store_url):
        return None, None, "discovery_checkpoint_store_url_mismatch"
    items = doc.get("items")
    if discovery.get("status") != "complete" or not isinstance(items, list) or not items:
        return None, None, "discovery_checkpoint_not_usable"
    return items, discovery, None


def recover_tab(
    client: CamoufoxRestClient,
    store_url: str,
    store_id: str,
    lat: float,
    lon: float,
    tz: str,
) -> str | None:
    """Re-open the store page after the tab (or the whole browser) goes away.

    Confirmed failure mode: mid-harvest the camofox browser exited entirely -
    `browserConnected: false`, zero camoufox processes, and every subsequent
    /evaluate returned 404. Reopening under the same profile restores cookies
    and the session, so the harvest can carry on.
    """
    try:
        existing = client.current_tab()
    except requests.RequestException as exc:
        print(f"  cannot inspect browser during recovery: {exc}", file=sys.stderr)
        return None
    if existing:
        identity = verify_tab_store(client, existing, store_id)
        if (identity.get("status") == "match"
                and fulfillment_type_from_url(identity["url"]) == fulfillment_type_from_url(store_url)):
            return existing
        print(f"  refusing existing tab during recovery: {identity}", file=sys.stderr)
        return None
    print("  tab gone - reopening store page", file=sys.stderr)
    try:
        tab_id = client.open_tab(store_url, lat, lon, tz)
    except (requests.RequestException, ProxyVerificationError, RuntimeError) as exc:
        print(f"  reopen failed: {exc}", file=sys.stderr)
        return None
    client.wait(tab_id, timeout_ms=25000)
    time.sleep(3)
    identity = verify_tab_store(client, tab_id, store_id)
    if (identity.get("status") != "match"
            or fulfillment_type_from_url(identity["url"]) != fulfillment_type_from_url(store_url)):
        print(f"  recovered tab did not match target store: {identity}", file=sys.stderr)
        return None
    dismiss_interstitials(client, tab_id)
    return tab_id


def response_excerpt(value: Any, limit: int = 600) -> str:
    """Keep failure artifacts useful without embedding arbitrary response bodies."""
    text = " ".join(str(value or "").split())
    return text[:limit]


def item_page_failure(kind: str, *, retryable: bool = False, **details: Any) -> dict[str, Any]:
    return {
        "ok": False,
        "item_page": None,
        "diagnostic": {
            "outcome": "failure",
            "kind": kind,
            "retryable": retryable,
            **details,
        },
    }


def should_retry_item_page_capture(diagnostic: dict[str, Any], attempt: int) -> bool:
    """Whether this completed attempt is eligible for one more itemPage request."""
    return retry_allowed(diagnostic, attempt, MAX_ITEM_PAGE_CAPTURE_ATTEMPTS)


def fetch_item_page(
    client: CamoufoxRestClient,
    tab_id: str,
    store_id: str,
    item_id: str,
    query: str,
    *,
    fulfillment_type: str,
) -> dict[str, Any]:
    """Require an explicit mode and record it on success and failure alike."""
    if fulfillment_type not in {"Pickup", "Delivery"}:
        raise ValueError("fulfillment_type must be Pickup or Delivery")
    capture = _fetch_item_page_response(client, tab_id, store_id, item_id, query, fulfillment_type)
    capture["diagnostic"]["fulfillment_type"] = fulfillment_type
    return capture


def _fetch_item_page_response(
    client: CamoufoxRestClient,
    tab_id: str,
    store_id: str,
    item_id: str,
    query: str,
    fulfillment_type: str,
) -> dict[str, Any]:
    """Fetch and validate one ``itemPage`` response with a durable diagnosis.

    A successful HTTP response is not sufficient: GraphQL can return errors
    with HTTP 200, and a changed/incorrect payload can otherwise look like an
    empty modifier list.  The returned diagnostic is compact enough to persist
    beside the affected item in a checkpoint.
    """
    payload = {
        "operationName": "itemPage",
        "variables": {
            "itemId": item_id,
            "consumerId": None,
            "storeId": store_id,
            "isMerchantPreview": False,
            "isNested": False,
            "shouldFetchPresetCarousels": False,
            "fulfillmentType": fulfillment_type,
            "shouldFetchStoreLiteData": False,
        },
        "query": query,
    }
    try:
        result = client.evaluate(tab_id, ITEMPAGE_FETCH_JS % json.dumps(payload), timeout=120)
    except requests.RequestException as exc:
        # This is a Camoufox REST/browser-control failure, not an HTTP response from
        # DoorDash.  The caller may reopen the tab and retry once.
        return item_page_failure(
            "camofox_evaluate_error",
            retryable=True,
            message=response_excerpt(exc),
            requested_item_id=str(item_id),
        )
    if not isinstance(result, dict):
        return item_page_failure(
            "camofox_evaluate_invalid_result",
            retryable=True,
            result_type=type(result).__name__,
            requested_item_id=str(item_id),
        )
    if result.get("fetch_error"):
        return item_page_failure(
            "network_fetch_error",
            retryable=True,
            message=response_excerpt(result.get("fetch_error")),
            requested_item_id=str(item_id),
        )

    status = result.get("status")
    if not isinstance(status, int):
        return item_page_failure(
            "malformed_response_wrapper",
            status_value=repr(status),
            requested_item_id=str(item_id),
        )
    body = result.get("body")
    if not isinstance(body, str):
        return item_page_failure(
            "malformed_response_wrapper",
            http_status=status,
            body_type=type(body).__name__,
            requested_item_id=str(item_id),
        )
    response_meta = {
        "http_status": status,
        "http_status_text": response_excerpt(result.get("status_text"), 160),
        "content_type": response_excerpt(result.get("content_type"), 160),
        "response_bytes": len(body.encode("utf-8")),
        "requested_item_id": str(item_id),
    }
    if not 200 <= status < 300:
        return item_page_failure(
            "http_error",
            retryable=status == 408 or status == 429 or status >= 500,
            response_excerpt=response_excerpt(body),
            **response_meta,
        )
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        return item_page_failure(
            "response_not_json",
            response_excerpt=response_excerpt(body),
            json_error=response_excerpt(exc),
            **response_meta,
        )
    if not isinstance(parsed, dict):
        return item_page_failure("malformed_graphql_payload", payload_type=type(parsed).__name__, **response_meta)

    graphql_errors = parsed.get("errors")
    if graphql_errors:
        errors = graphql_errors if isinstance(graphql_errors, list) else [graphql_errors]
        error_summaries = []
        for error in errors[:3]:
            if isinstance(error, dict):
                summary = {key: error.get(key) for key in ("message", "path") if error.get(key) is not None}
                extensions = error.get("extensions")
                if isinstance(extensions, dict) and extensions.get("code") is not None:
                    summary["code"] = extensions["code"]
                error_summaries.append(summary or {"value": response_excerpt(error)})
            else:
                error_summaries.append({"value": response_excerpt(error)})
        return item_page_failure("graphql_errors", graphql_errors=error_summaries, **response_meta)

    data = parsed.get("data")
    if not isinstance(data, dict):
        return item_page_failure("malformed_graphql_payload", missing="data", **response_meta)
    page = data.get("itemPage")
    if not isinstance(page, dict):
        return item_page_failure("missing_item_page", item_page_type=type(page).__name__, **response_meta)
    header = page.get("itemHeader")
    if not isinstance(header, dict):
        return item_page_failure("malformed_item_page", missing="itemHeader", **response_meta)
    response_item_id = header.get("id")
    if response_item_id is None:
        return item_page_failure("malformed_item_page", missing="itemHeader.id", **response_meta)
    if str(response_item_id) != str(item_id):
        return item_page_failure(
            "item_identity_mismatch",
            response_item_id=str(response_item_id),
            **response_meta,
        )
    return {
        "ok": True,
        "item_page": page,
        "diagnostic": {
            "outcome": "success",
            "response_item_id": str(response_item_id),
            **response_meta,
        },
    }


def _sample_section_items(items, seed, excluded, **policy):
    groups = {}
    for item in items:
        if item.get('item_id') is None:
            continue
        key = str(item['item_id'])
        for section in item_section_memberships(item):
            groups.setdefault(section, []).append(key)
    keys, section_count = sample_categories(dict(sorted(groups.items())), excluded or (),
                                           rng=random.Random(seed), **policy)
    selected = set(keys)
    # Capture once per item, restoring the menu order rather than sample order.
    ordered = {}
    for item in items:
        key = str(item.get('item_id'))
        if key in selected:
            ordered.setdefault(key, item)
    return list(ordered.values()), section_count


def sample_items_by_section(
    items: list[dict[str, Any]], sample_per_section: int, sample_seed: int | None, *,
    jitter: int = 1, excluded_item_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """DoorDash memberships/menu order around the shared bounded sampler."""
    return _sample_section_items(items, sample_seed, excluded_item_ids,
                                 count=sample_per_section, jitter=jitter)


def sample_items_by_section_poisson(
    items: list[dict[str, Any]], mean_per_section: float, sample_seed: int | None, *,
    max_per_section: int | None = None,
    excluded_item_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Capped Poisson sampling; overlapping memberships produce one fetch."""
    return _sample_section_items(
        items, sample_seed, excluded_item_ids,
        mean=mean_per_section, max_per_section=max_per_section,
    )


def sample_items_by_section_fraction(
    items: list[dict[str, Any]], target_fraction: float, sample_seed: int | None, *,
    max_per_section: int | None = None,
    excluded_item_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Proportional per-section Poisson sampling; optional cap for large sections."""
    return _sample_section_items(
        items, sample_seed, excluded_item_ids,
        fraction=target_fraction, max_per_section=max_per_section,
    )


def complete_near_finished_current_menu_batch(
    items: list[dict[str, Any]],
    sampled_items: list[dict[str, Any]],
    succeeded_item_ids: set[str],
    *,
    remaining_threshold: int = 5,
) -> tuple[list[dict[str, Any]], int | None]:
    """Expand a new batch when it would nearly finish today's visible menu.

    Incremental harvesting normally deliberately samples only a small, varied
    subset. When that normal sample would leave at most ``remaining_threshold``
    *currently visible* items without itemPage data, completing the active menu
    is the more useful action. Historical items absent from this live discovery
    are intentionally excluded: they may be daypart-gated and are not part of
    this decision.

    The return value's second member is the number a normal sample would have
    left. It is ``None`` when no expansion is warranted (including an already
    complete current menu).
    """
    if remaining_threshold < 0:
        raise ValueError("remaining_threshold must not be negative")

    current_remaining = [
        item for item in items
        if item.get("item_id") is not None and str(item["item_id"]) not in succeeded_item_ids
    ]
    sampled_ids = {
        str(item["item_id"])
        for item in sampled_items
        if item.get("item_id") is not None
    }
    normal_remaining_count = sum(
        str(item["item_id"]) not in sampled_ids
        for item in current_remaining
    )
    if current_remaining and normal_remaining_count <= remaining_threshold:
        return current_remaining, normal_remaining_count
    return sampled_items, None


def cmd_items(client: CamoufoxRestClient, args: argparse.Namespace) -> None:
    require_capture_proxy(getattr(client, 'proxy', None), 'DoorDash items')
    lock = capture_lock(args.output.with_suffix(args.output.suffix + '.lock')) if args.output else contextlib.nullcontext()
    with lock:
        return _cmd_items_locked(client, args)


def _cmd_items_locked(client: CamoufoxRestClient, args: argparse.Namespace) -> None:
    verify_existing_capture_profile(client, args, "DoorDash items")
    tab_id = require_tab(client)
    items, discovery = collect_items(client, tab_id, checkpoint_path=args.output)
    if discovery['stop_reason'] == 'challenge_timeout':
        sys.exit("DoorDash page challenge timed out during menu discovery.")
    sections: dict[str, int] = {}
    for it in items:
        for section in item_section_memberships(it):
            sections[section] = sections.get(section, 0) + 1
    print(f"{len(items)} items across {len(sections)} sections")
    for name, count in sections.items():
        print(f"  {count:>3}  {name}")
    print(f"Discovery: {discovery['status']} ({discovery['stop_reason']})")
    if args.output:
        write_json_checkpoint(args.output, items)
        url = (discovery.get("collection_state") or {}).get("url")
        store_id = store_id_from_url(url) if url else None
        if store_id and discovery.get("status") == "complete":
            write_discovery_checkpoint(discovery_checkpoint_path(args.output), store_url=url,
                                       store_id=store_id, items=items, discovery=discovery,
                                       state=discovery["status"])
        print(f"Wrote {args.output}")


def cmd_harvest(client: CamoufoxRestClient, args: argparse.Namespace) -> None:
    require_capture_proxy(getattr(client, 'proxy', None), 'DoorDash harvest')
    with capture_lock(args.output.with_suffix(args.output.suffix + '.lock')):
        return _cmd_harvest_locked(client, args)


def _cmd_harvest_locked(client: CamoufoxRestClient, args: argparse.Namespace) -> None:
    existing_document = read_harvest_checkpoint(args.output)
    ZoneInfo(args.timezone)  # Fail before browser work for an invalid configured timezone.
    verify_existing_capture_profile(client, args, "DoorDash harvest")
    tab_id = require_tab(client)
    if not QUERY_PATH.exists():
        print(f"Missing GraphQL query at {QUERY_PATH} (captured from a traced item click).", file=sys.stderr)
        sys.exit(2)
    query = QUERY_PATH.read_text()

    store_id = str(args.store_id)
    tab_identity = verify_tab_store(client, tab_id, store_id)
    if tab_identity.get("status") != "match":
        print(f"Open tab is not verified for store {store_id}: {tab_identity}", file=sys.stderr)
        sys.exit(2)
    live_url = tab_identity["url"]
    fulfillment_type = fulfillment_type_from_url(live_url)
    requested_mode = getattr(args, "order_mode", "auto")
    if requested_mode != "auto" and requested_mode.lower() != fulfillment_type.lower():
        sys.exit(f"Requested {requested_mode} mode does not match the live URL; open the correct mode first.")
    # Never overwrite an old/mixed-mode checkpoint just because it cannot be
    # resumed. Preserve that evidence and require a new destination instead.
    history_path = discovery_history_path(args.output)
    history = read_discovery_history(history_path) if not args.items_file else None
    saved_url = history["scope"]["source_url"] if history else None
    previous_collection_url = None
    if existing_document is not None:
        mode_error = checkpoint_fulfillment_error(existing_document, fulfillment_type)
        if mode_error:
            sys.exit(f"Refusing to overwrite {args.output}: {mode_error}. Use a new output path.")
        if str(existing_document.get('store_id')) != store_id:
            sys.exit(f"Refusing to overwrite {args.output}: checkpoint store/source mismatch. Use a new output path.")
        saved_url = str(existing_document.get('source_url') or '')
        previous_discovery = existing_document["harvest"].get("discovery") or {}
        previous_collection_url = (previous_discovery.get("collection_state") or {}).get("url")
    try:
        store_url = harvest_source_url(store_id, live_url, args.url, saved_url,
                                       previous_collection_url=previous_collection_url)
    except ValueError as exc:
        sys.exit(f"Refusing to overwrite {args.output}: checkpoint store/source mismatch ({exc}).")
    if history and history["scope"] != discovery_history_scope(store_url, store_id):
        raise CheckpointError(history_path, "observation_history_scope_mismatch")
    print(f"Fulfillment mode: {fulfillment_type} (page URL, itemPage requests, and checkpoints)")

    discovery_path = discovery_checkpoint_path(args.output)
    if args.items_file:
        try:
            loaded_items = json.loads(args.items_file.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Could not read --items-file {args.items_file}: {exc}", file=sys.stderr)
            sys.exit(2)
        if not isinstance(loaded_items, list):
            print(f"--items-file {args.items_file} must contain a JSON item array.", file=sys.stderr)
            sys.exit(2)
        items = loaded_items
        discovery = {
            "source": "items_file",
            "status": "unverified",
            "stop_reason": "items_file_supplied",
            "observed_item_count": len(items),
        }
    else:
        # Daypart menus can change at arbitrary times, including on a half
        # hour.  Every normal harvest therefore discovers the *current* live
        # menu; the current sidecar is a crash checkpoint only, never a future
        # source of truth.  Historical observations live separately.
        def checkpoint_discovery(observed_items, progress) -> None:
            write_discovery_checkpoint(
                discovery_path,
                store_url=store_url,
                store_id=store_id,
                items=observed_items,
                discovery={'status':'in_progress','traversal':progress},
                state="in_progress",
            )

        discovery_started_at = utc_timestamp()
        items, discovery = collect_items(client, tab_id, progress_callback=checkpoint_discovery)
        observed_at = utc_timestamp()
        stamp_live_discovery_items(items, observed_at)
        history = update_discovery_history(
            history_path,
            store_url=store_url,
            verified_tab_url=live_url,
            requested_url=args.url,
            previous_collection_url=previous_collection_url,
            store_id=store_id,
            items=items,
            discovery=discovery,
            observed_at=observed_at,
            started_at=discovery_started_at,
            timezone=args.timezone,
        )
        latest_observation = history['snapshots'][-1]
        discovery['observation'] = {'history_path': str(history_path.resolve()),
            'observation_id': latest_observation['observation_id'],
            'inventory_id': latest_observation['inventory_id']}
        write_discovery_checkpoint(
            discovery_path, store_url=store_url, store_id=store_id, items=items,
            discovery=discovery, state=discovery['status'],
        )
        print(
            f"Live discovery: {len(items)} items; recorded observation {len(history['snapshots'])} "
            f"in {history_path}"
        )
        if discovery['stop_reason'] == 'challenge_timeout':
            sys.exit("DoorDash page challenge timed out during menu discovery.")

    all_items = items
    # Keep the card data independent of --limit, sampling, failures and the resume queue.
    feedback = card_feedback(all_items)
    results_by_id: dict[str, dict[str, Any]] = {}
    active_batch_ids: list[str] = []
    active_batch_seed: int | None = None
    status_items = all_items

    incremental_target_fraction = getattr(args, "incremental_target_fraction", None)
    incremental_max_per_section = getattr(args, "incremental_max_per_section", None)
    incremental_overlap_rate = getattr(args, "incremental_overlap_rate", 0.0) or 0.0
    revisit_id_set: set[str] = set()

    incremental_requested = (
        bool(args.incremental_per_section)
        or args.incremental_mean_per_section is not None
        or incremental_target_fraction is not None
    )
    if incremental_requested and not args.items_file and discovery.get('status') != 'complete':
        sys.exit('Incremental discovery is incomplete; the committed detail queue was left unchanged.')
    if incremental_requested:
        checkpoint_reason = None
        if args.resume:
            results_by_id, active_batch_ids, active_batch_seed, checkpoint_reason = load_incremental_checkpoint(
                args.output,
                store_url=store_url,
                store_id=store_id,
                all_items=all_items,
                incremental_per_section=args.incremental_per_section,
                incremental_mean_per_section=args.incremental_mean_per_section,
                incremental_target_fraction=incremental_target_fraction,
            )
        if checkpoint_reason:
            if checkpoint_reason == "checkpoint_incremental_selection_changed":
                print(
                    f"Changing incremental selection mode; retaining {len(results_by_id)} prior successful item pages "
                    "and replacing the unfinished batch",
                    file=sys.stderr,
                )
            else:
                print(f"Ignoring incremental checkpoint: {checkpoint_reason}", file=sys.stderr)
                results_by_id, active_batch_ids, active_batch_seed = {}, [], None

        succeeded_ids = {
            item_id for item_id, result in results_by_id.items()
            if isinstance(result.get("item_page"), dict)
        }
        items_by_id = {str(item["item_id"]): item for item in all_items if item.get("item_id") is not None}
        section_count = 0
        normal_remaining_count = None
        def sample_new_batch():
            nonlocal active_batch_seed, section_count, normal_remaining_count
            active_batch_seed = secrets.randbits(63)
            if incremental_target_fraction is not None:
                sampled, section_count = sample_items_by_section_fraction(
                    all_items, incremental_target_fraction, active_batch_seed,
                    max_per_section=incremental_max_per_section,
                    excluded_item_ids=succeeded_ids)
            elif args.incremental_mean_per_section is not None:
                sampled, section_count = sample_items_by_section_poisson(
                    all_items, args.incremental_mean_per_section, active_batch_seed,
                    max_per_section=incremental_max_per_section,
                    excluded_item_ids=succeeded_ids)
            else:
                sampled, section_count = sample_items_by_section(
                    all_items, args.incremental_per_section, active_batch_seed,
                    jitter=3, excluded_item_ids=succeeded_ids)
            sampled, normal_remaining_count = complete_near_finished_current_menu_batch(
                all_items, sampled, succeeded_ids)
            return [str(item['item_id']) for item in sampled]

        plan = plan_batch(items_by_id, succeeded_ids, sample_new_batch, selected_keys=active_batch_ids)
        if plan['previous_deferred_keys']:
            print(f"Retiring {len(plan['previous_deferred_keys'])} active item(s) no longer present in the menu",
                  file=sys.stderr)
        # DoorDash's legacy format retires absent IDs by removing them from the
        # active list. Historical receipts remain in results_by_id, untouched.
        active_batch_ids = [key for key in plan['selected_keys'] if key not in plan['deferred_keys']]
        batch_items = [items_by_id[key] for key in plan['pending_keys']]
        revisit_items: list[dict[str, Any]] = []
        if not plan['resumed'] and incremental_overlap_rate > 0 and batch_items and succeeded_ids:
            sec_groups: dict[str, list[str]] = {}
            for it in all_items:
                if it.get('item_id') is None:
                    continue
                k = str(it['item_id'])
                for sec in item_section_memberships(it):
                    sec_groups.setdefault(sec, []).append(k)
            revisit_keys = sample_overlap_keys(
                sec_groups, succeeded_ids, len(batch_items),
                overlap_rate=incremental_overlap_rate,
                rng=random.Random((active_batch_seed or 0) ^ 0x5A5A5A),
            )
            revisit_id_set = set(revisit_keys)
            revisit_items = [items_by_id[k] for k in revisit_keys if k in items_by_id]
        if plan['resumed']:
            print(f"Resuming incremental batch: {len(batch_items)} pending items (seed={active_batch_seed})")
        elif normal_remaining_count is not None:
            print(f"Near-completion override: normal batch would leave {normal_remaining_count} "
                  f"current-menu item(s); fetching all {len(batch_items)} remaining current-menu items "
                  f"(seed={active_batch_seed})")
        elif incremental_target_fraction is not None:
            cap_note = f"; max={incremental_max_per_section}/section" if incremental_max_per_section else ""
            ov_note = f" + {len(revisit_items)} overlap revisits" if revisit_items else ""
            print(f"New fractional incremental batch: {len(batch_items)} unique items{ov_note} from {section_count} sections "
                  f"(fraction={incremental_target_fraction:.3g}{cap_note}; seed={active_batch_seed})")
        elif args.incremental_mean_per_section is not None:
            ov_note = f" + {len(revisit_items)} overlap revisits" if revisit_items else ""
            print(f"New Poisson incremental batch: {len(batch_items)} unique items{ov_note} from {section_count} sections "
                  f"(mean={args.incremental_mean_per_section} per section; zero allowed; seed={active_batch_seed})")
        else:
            print(f"New incremental batch: {len(batch_items)} unique items from {section_count} sections "
                  f"({args.incremental_per_section} +/- 3 per section; seed={active_batch_seed})")
        selection = {
            "source": "items_file" if args.items_file else "live_discovery",
            "fulfillment_type": fulfillment_type,
            "sample_per_section": None,
            "sample_seed": None,
            "incremental_per_section": args.incremental_per_section,
            "incremental_mean_per_section": args.incremental_mean_per_section,
            "incremental_target_fraction": incremental_target_fraction,
            "incremental_max_per_section": incremental_max_per_section,
            "incremental_overlap_rate": incremental_overlap_rate or None,
            "active_batch_seed": active_batch_seed,
            "active_batch_item_ids": active_batch_ids,
            "item_limit": None,
            "selected_item_count": len(all_items),
        }
        fetch_order = batch_items + revisit_items
    else:
        if args.sample_per_section:
            items, section_count = sample_items_by_section(
                items, args.sample_per_section, args.sample_seed, jitter=1,
            )
            print(
                f"Stratified sample: {len(items)} unique items from {section_count} sections "
                f"({args.sample_per_section} +/- 1 per section, seed={args.sample_seed})"
            )
        if args.limit:
            items = items[: args.limit]
        status_items = items
        selection = {
            "source": "items_file" if args.items_file else "live_discovery",
            "fulfillment_type": fulfillment_type,
            "sample_per_section": args.sample_per_section or None,
            "sample_seed": args.sample_seed if args.sample_per_section else None,
            "incremental_per_section": None,
            "incremental_mean_per_section": None,
            "item_limit": args.limit or None,
            "selected_item_count": len(items),
        }
        previous: dict[str, dict[str, Any]] = {}
        resume_reason = None
        if args.resume:
            previous, resume_reason = load_previous(
                args.output,
                store_url=store_url,
                store_id=store_id,
                selection=selection,
                selected_items=items,
            )
        if resume_reason:
            print(f"Ignoring harvest checkpoint: {resume_reason}", file=sys.stderr)
        if previous:
            print(f"Resuming: {len(previous)} items already captured in {args.output}")
        results_by_id = dict(previous)
        fetch_order = [i for i in items if str(i["item_id"]) not in previous]

    # Menu position is recorded against the full visible menu, while the fetch
    # sequence is shuffled separately so partial batches do not walk downward.
    positions = {str(item["item_id"]): position for position, item in enumerate(all_items) if item.get("item_id") is not None}
    for item in fetch_order:
        item["menu_position"] = positions.get(str(item.get("item_id")), 0)
    fetch_plan = sectioned_fetch_plan(fetch_order, shuffle=args.pacing != "fast")

    pacer = Pacer(args.pacing)
    print(f"Harvesting optionLists for {len(fetch_plan)} items (store {store_id}, pacing={args.pacing})")

    # Persist the exact queue/seed before pacing, browsing or the first request.
    write_harvest(
        args.output, store_url, store_id, ordered_capture_results(results_by_id),
        item_feedback=feedback,
        selected_items=status_items, discovery=discovery, selection=selection, finished=False,
    )
    failures = 0
    fetch_total = len(fetch_plan)
    visible_section: str | None = None
    for i, (section, item) in enumerate(fetch_plan, 1):
        slept = pacer.wait()
        if section != visible_section:
            section_state = browse_to_menu_section(client, tab_id, section) if section else None
            visible_section = section
            if section_state and section_state.get("found"):
                section_settle = pacer.pause('section')
                print(f"    browsing section {section!r} ({section_settle:.1f}s settle)")
        def describe(capture):
            return {**capture['diagnostic'], 'recovery_required': capture['diagnostic'].get('kind') in {
                'camofox_evaluate_error', 'camofox_evaluate_invalid_result'}}

        def checkpoint_attempt(capture, attempts):
            if not capture['ok'] and str(item.get('item_id')) in revisit_id_set:
                # Never overwrite a previously saved valid receipt when a realism revisit fails.
                return
            entry = {**item, 'item_page': capture.get('item_page') if capture['ok'] else None,
                     'item_page_capture': attempts[-1], 'item_page_capture_attempts': attempts}
            if not capture['ok']:
                entry['error'] = attempts[-1]['kind']
            upsert_capture_result(results_by_id, entry)
            write_harvest(
                args.output, store_url, store_id, ordered_capture_results(results_by_id),
                item_feedback=feedback,
                selected_items=status_items, discovery=discovery, selection=selection, finished=False,
            )

        def restore(diagnostic):
            nonlocal tab_id, visible_section
            print(f"  [{i}/{fetch_total}] restoring browser after {diagnostic['kind']}", file=sys.stderr)
            recovered = recover_tab(client, store_url, store_id, args.latitude, args.longitude, args.timezone)
            if not recovered:
                return False
            tab_id = recovered
            visible_section = None
            return True

        result = run_capture(
            lambda: fetch_item_page(client, tab_id, store_id, item['item_id'], query,
                                    fulfillment_type=fulfillment_type),
            describe, checkpoint_attempt, max_attempts=MAX_ITEM_PAGE_CAPTURE_ATTEMPTS,
            pacing=pacer, recover=restore,
        )
        capture = result.value
        if result.stop_reason == 'recovery_failed' or (not capture['ok'] and result.attempts[-1].get('recovery_required')):
            print("  browser unavailable after bounded recovery - checkpoint saved; rerun to resume", file=sys.stderr)
            return
        page = capture.get('item_page') if capture['ok'] else None
        if page is None:
            failures += 1
            print(f"  [{i}/{fetch_total}] FAILED {item['name']!r} ({item['item_id']}; "
                  f"{result.attempts[-1]['kind']})")
            continue
        groups = page.get("optionLists") or []
        required = sum(1 for g in groups if not g.get("isOptional"))
        nested = sum(1 for g in groups for o in g.get("options") or [] if o.get("nestedExtrasList"))
        nested_note = f" +{nested} nested" if nested else ""
        print(f"  [{i}/{fetch_total}] {slept:>5.1f}s  {item['name'][:38]:<38} "
              f"{len(groups)} groups ({required} req){nested_note}")
        browse = pacer.maybe_browse_menu(client, tab_id)
        if browse:
            print(
                f"    browsed menu ({browse['pixels']:+d}px; "
                f"{browse['settle_seconds']:.1f}s settle)"
            )

    results = ordered_capture_results(results_by_id)
    print(f"  elapsed in deliberate pauses: {pacer.total_slept/60:.1f} min")

    harvest = write_harvest(
        args.output, store_url, store_id, results,
        item_feedback=feedback,
        selected_items=status_items, discovery=discovery, selection=selection, finished=True,
    )
    if harvest["state"] == "complete" and not args.items_file:
        observed_at = utc_timestamp()
        parsed_q = parse_qs(urlsplit(live_url).query)
        sched_min = (parsed_q.get("scheduled_min_time_utc") or [None])[-1]
        sched_max = (parsed_q.get("scheduled_max_time_utc") or [None])[-1]
        explicit_sid = getattr(args, "daypart_slice_id", None)
        explicit_kind = getattr(args, "daypart_slice_kind", None)
        explicit_label = getattr(args, "daypart_slice_label", None)
        structured_info = discovery.get("structured") if isinstance(discovery.get("structured"), dict) else {}
        menu_list_info = structured_info.get("menu_list") if isinstance(structured_info.get("menu_list"), list) else []
        active_mid = str(structured_info.get("menu_id") or "")
        if explicit_sid:
            slice_id = explicit_sid
            slice_kind = explicit_kind or ("window" if sched_min else "live")
            slice_label = explicit_label or explicit_sid
        elif sched_min:
            slice_id = f"window:{sched_min}"
            slice_kind = "window"
            slice_label = explicit_label or f"Scheduled ({sched_min})"
        elif len(menu_list_info) > 1 and active_mid:
            slice_id = f"menu:{active_mid}"
            slice_kind = "menu"
            slice_label = explicit_label or structured_info.get("menu_name") or f"Menu {active_mid}"
        else:
            slice_id, slice_kind, slice_label = infer_live_window_slice(
                observed_at, timezone_name=args.timezone
            )
            if explicit_label:
                slice_label = explicit_label
        status_ids = {str(it["item_id"]) for it in status_items if it.get("item_id") is not None}
        slice_items = [r for r in results if str(r.get("item_id")) in status_ids]
        slice_doc = {
            "source_url": store_url,
            "store_id": store_id,
            "complete": True,
            "harvest": harvest,
            "items": slice_items,
            "item_feedback": feedback,
            **({"restaurant": discovery["restaurant"]} if discovery.get("restaurant") else {}),
        }
        scheduled_for = (
            {"scheduled_min_time_utc": sched_min, "scheduled_max_time_utc": sched_max}
            if sched_min else None
        )
        menu_id_from_url = None
        url_parts = [p for p in urlsplit(live_url).path.split("/") if p]
        if len(url_parts) >= 3 and url_parts[0] == "store" and url_parts[2].isdigit():
            menu_id_from_url = url_parts[2]
        publish_merged_slice(
            args.output,
            scope={
                "provider": "doordash",
                "restaurant_id": store_id,
                "order_mode": fulfillment_type.lower(),
            },
            slice_id=slice_id,
            kind=slice_kind,
            label=slice_label,
            document=slice_doc,
            observed_at=observed_at,
            complete=True,
            slices_dir=args.output.parent / f"{args.output.stem}-daypart-slices",
            scheduled_for=scheduled_for,
            menu_ids=[menu_id_from_url] if menu_id_from_url else [],
            writer=write_json_checkpoint,
        )
        if getattr(args, "sweep_dayparts", False):
            sweep_doordash_dayparts(
                client=client,
                tab_id=tab_id,
                output_path=args.output,
                store_url=store_url,
                live_url=live_url,
                store_id=store_id,
                fulfillment_type=fulfillment_type,
                discovery=discovery,
                results_by_id=results_by_id,
                query=query,
                pacer=pacer,
                timezone_name=args.timezone,
                restaurant_slug=getattr(args, "restaurant_slug", None),
                menu_scraping_root=getattr(args, "menu_scraping_root", None),
            )
    print(
        f"\nWrote {args.output} ({len(results)} items, {failures} failures; "
        f"{harvest['state']}: {', '.join(harvest['reasons']) or 'all checks passed'})"
    )


def _doordash_menu_url(store_url: str, menu_id: str, fulfillment_type: str) -> str:
    """Build a DoorDash same-store menu URL ``/store/<slug-id>/<menu_id>/?pickup=true``."""
    parsed = urlsplit(store_url)
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[0] == "store":
        path = f"/store/{parts[1]}/{menu_id}/"
    else:
        path = parsed.path.rstrip("/") + f"/{menu_id}/"
    query = "pickup=true" if fulfillment_type.lower() == "pickup" else ""
    return urlunsplit((parsed.scheme or "https", parsed.netloc or "www.doordash.com", path, query, ""))


def _navigate_and_read_doordash_feed(
    client: CamoufoxRestClient, tab_id: str, target_url: str, store_id: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Navigate inside the verified proxied tab and read DoorDash's SSR Flight feed."""
    if client.route_verified is not True:
        raise RuntimeError("DoorDash daypart navigation requires a verified proxy route")
    client._post(f"/tabs/{tab_id}/navigate", {"url": target_url})
    initial_page, initial_wait, early = _wait_for_store_menu(client, tab_id, store_id=store_id)
    if initial_wait.get("outcome") == "challenge_timeout":
        return [], {"error": "challenge_timeout"}
    if initial_page.get("problem_signals"):
        return [], {"error": "page_problem_signaled"}
    live = initial_page.get("url") or ""
    if store_id_from_url(live) != str(store_id):
        return [], {"error": "store_id_mismatch", "url": live}
    if early:
        return early
    client.evaluate(tab_id, RESET_COLLECTION_JS)
    items, evidence = read_store_feed(client, tab_id, live, initial_page)
    return items, evidence


def read_pickup_calendar(client: CamoufoxRestClient, tab_id: str, store_id: str):
    """Read the open store page's dated pickup slots with one same-page request."""
    href = client.evaluate(tab_id, "location.href")
    if store_id_from_url(href) != str(store_id):
        raise ValueError("Pickup calendar requires the store's own page")
    return pickup_slots(client.evaluate(tab_id, schedule_expression(href, str(store_id))))


def _infer_slug_from_doordash_output(output_path: Path, explicit_slug: str | None) -> str | None:
    if explicit_slug and explicit_slug.strip():
        return explicit_slug.strip()
    stem = output_path.stem
    for suffix in (
        "-pickup-poisson-incremental-harvest",
        "-delivery-poisson-incremental-harvest",
        "-poisson-incremental-harvest",
        "-pickup-harvest",
        "-delivery-harvest",
        "-harvest",
    ):
        if stem.endswith(suffix):
            return stem[: -len(suffix)]
    return stem or None


def sweep_doordash_dayparts(
    *,
    client: CamoufoxRestClient,
    tab_id: str,
    output_path: Path,
    store_url: str,
    live_url: str,
    store_id: str,
    fulfillment_type: str,
    discovery: dict[str, Any],
    results_by_id: dict[str, dict[str, Any]],
    query: str,
    pacer: Pacer,
    timezone_name: str = "America/Detroit",
    restaurant_slug: str | None = None,
    menu_scraping_root: Path | None = None,
    policy=DEFAULT_POLICY,
) -> dict[str, Any]:
    """Read every listed DoorDash menu, then the menu at other times and weekdays.

    Policy:
    - Always traverses every extra ``menu_id`` in ``menuBook.menuList`` (e.g. Dinner Schedule).
    - Loads the menu at each time of day and on each weekday the store's pickup
      calendar offers, except checks already done within the recheck period.
    - Fetches ``itemPage`` options ONLY for newly discovered or price-differing items,
      reusing existing receipts for all shared items, and merges each slice cleanly via
      ``publish_merged_slice``.
    """
    scope = {"provider": "doordash", "restaurant_id": str(store_id), "order_mode": fulfillment_type.lower()}
    structured = discovery.get("structured") if isinstance(discovery.get("structured"), dict) else {}
    menu_list = structured.get("menu_list") if isinstance(structured.get("menu_list"), list) else []
    active_menu_id = str(structured.get("menu_id") or "")

    hist = read_discovery_history(discovery_history_path(output_path))
    obs_sections = list((discovery.get("observed_sections") or {}).keys())
    dd_assessment = assess_doordash_dayparting(
        menu_list=menu_list,
        section_names=obs_sections,
        history=hist,
        observed_at=utc_timestamp(),
    )

    root = Path(menu_scraping_root) if menu_scraping_root else Path(__file__).resolve().parents[1] / "menu-scraping"
    slug = _infer_slug_from_doordash_output(output_path, restaurant_slug)
    paired = collect_paired_daypart_assessments(slug, menu_scraping_root=root, order_mode=fulfillment_type.lower()) if slug else []

    lpath = ledger_path(output_path)
    existing_ledger = read_ledger(lpath, scope=scope)
    cached_probe = (existing_ledger or {}).get("probe_state") or None
    existing_slices = (existing_ledger or {}).get("slices") or {}

    now_utc = dt.datetime.now(dt.timezone.utc)
    errors: list[dict[str, Any]] = []
    calendar = None
    try:
        calendar = read_pickup_calendar(client, tab_id, store_id)
    except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as exc:
        errors.append({"reason": f"pickup_calendar_unavailable:{type(exc).__name__}: {exc}"})
    plan = plan_doordash_daypart_probes(
        base_url=canonical_store_url(store_url),
        reference_now=now_utc,
        doordash_assessment=dd_assessment,
        paired_assessments=paired,
        menu_list=menu_list,
        pickup_calendar=calendar,
        cached_probe_state=cached_probe,
        timezone_name=timezone_name,
        policy=policy,
    )
    print(f"DoorDash daypart plan: action={plan['action']} ({plan['reason']})")

    # Index already-captured (item_id, name, card_price) so we never re-fetch unchanged items!
    seen_signatures: set[tuple[str, str, str | None]] = set()
    for iid, entry in results_by_id.items():
        if isinstance(entry.get("item_page"), dict):
            seen_signatures.add((str(iid), str(entry.get("name") or ""), entry.get("card_price")))

    def _capture_slice_delta(slice_items: list[dict[str, Any]], evidence: dict[str, Any], *, slice_id: str, kind: str,
                             label: str, scheduled_for: dict[str, Any] | None, menu_ids: list[str]) -> tuple[bool, int]:
        slice_results: list[dict[str, Any]] = []
        new_fetched = 0
        all_ok = True
        for pos, item in enumerate(slice_items, 1):
            iid = str(item["item_id"])
            sig = (iid, str(item.get("name") or ""), item.get("card_price"))
            prior = results_by_id.get(iid)
            if sig in seen_signatures and prior and isinstance(prior.get("item_page"), dict):
                reused = merge_checkpoint_item(prior, {**item, "menu_position": pos})
                slice_results.append(reused)
                continue
            pacer.wait()
            cap_res = run_capture(
                lambda target_id=iid: fetch_item_page(
                    client, tab_id, str(store_id), target_id, query, fulfillment_type=fulfillment_type,
                ),
                lambda c: {**c["diagnostic"], "recovery_required": False},
                lambda c, a: None,
                max_attempts=MAX_ITEM_PAGE_CAPTURE_ATTEMPTS,
                pacing=pacer,
            )
            cap = cap_res.value
            if cap.get("ok") and isinstance(cap.get("item_page"), dict):
                entry = {
                    **item,
                    "menu_position": pos,
                    "item_page": cap["item_page"],
                    "item_page_capture": cap_res.attempts[-1],
                    "item_page_capture_attempts": cap_res.attempts,
                }
                slice_results.append(entry)
                seen_signatures.add(sig)
                if iid not in results_by_id:
                    upsert_capture_result(results_by_id, entry)
                new_fetched += 1
            else:
                all_ok = False
        if all_ok and slice_results:
            slice_harvest = {
                "schema_version": 2,
                "state": "complete",
                "reasons": [],
                "selection": {"source": "live_discovery", "fulfillment_type": fulfillment_type},
                "counts": {
                    "selected_items": len(slice_results),
                    "successful_item_pages": len(slice_results),
                    "failed_item_pages": 0,
                    "pending_item_pages": 0,
                },
            }
            slice_doc = {
                "source_url": store_url,
                "store_id": str(store_id),
                "complete": True,
                "harvest": slice_harvest,
                "items": slice_results,
                "item_feedback": card_feedback(slice_items),
                **({"restaurant": evidence["restaurant"]} if evidence.get("restaurant") else {}),
            }
            publish_merged_slice(
                output_path,
                scope=scope,
                slice_id=slice_id,
                kind=kind,
                label=label,
                document=slice_doc,
                observed_at=utc_timestamp(),
                complete=True,
                slices_dir=output_path.parent / f"{output_path.stem}-daypart-slices",
                scheduled_for=scheduled_for,
                menu_ids=menu_ids,
                authoritative_menu_ids=[m["menu_id"] for m in plan["menu_targets"]] if plan["menu_targets"] else None,
                policy=policy,
                writer=write_json_checkpoint,
            )
        return all_ok, new_fetched

    menus_captured: list[str] = []
    # Within the recheck period, add to what earlier visits checked.
    earlier = (cached_probe or {}) if plan["action"] != "probe_canonical_windows" else {}
    windows_probed: list[str] = list(earlier.get("probed_window_ids") or [])
    windows_with_delta: list[str] = list(earlier.get("windows_with_delta") or [])
    times_checked: list[dict[str, Any]] = list(earlier.get("times_checked") or [])

    # Phase A: Traverse every extra menu_id advertised in menuBook.menuList
    for target in plan["menu_targets"]:
        mid = target["menu_id"]
        if mid == active_menu_id:
            continue
        sid = target["slice_id"]
        prev = existing_slices.get(sid)
        if prev and prev.get("complete") and prev.get("status") == "active" and not prev.get("needs_recheck"):
            continue
        menu_url = _doordash_menu_url(store_url, mid, fulfillment_type)
        try:
            m_items, m_ev = _navigate_and_read_doordash_feed(client, tab_id, menu_url, store_id)
            if not m_items:
                errors.append({"slice_id": sid, "reason": m_ev.get("error") or "empty_menu"})
                continue
            ok, n_new = _capture_slice_delta(
                m_items, m_ev, slice_id=sid, kind="menu", label=target["name"],
                scheduled_for=None, menu_ids=[mid],
            )
            if ok:
                menus_captured.append(sid)
                print(f"  DoorDash extra menu {sid} ({target['name']}): {len(m_items)} items ({n_new} new itemPages)")
            else:
                errors.append({"slice_id": sid, "reason": "incomplete_item_pages"})
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            errors.append({"slice_id": sid, "reason": f"{type(exc).__name__}: {exc}"})

    # Phase B: Canonical scheduled-window probes (when not exempted or cached)
    if plan["action"] in ("probe_canonical_windows", "probe_deferred_horizon_windows"):
        for win in plan["canonical_windows"]["runnable"]:
            wid = win["window_id"]
            sid = win["slice_id"]
            try:
                w_items, w_ev = _navigate_and_read_doordash_feed(client, tab_id, win["url"], store_id)
                if not w_items:
                    errors.append({"window_id": wid, "reason": w_ev.get("error") or "empty_window"})
                    continue
                times_checked.append({
                    "window_id": wid, "local_date": win["local_date"], "local_start": win["local_start"],
                    "items": len(w_items), "on_pickup_calendar": calendar is not None,
                })
                if calendar is not None:  # An unconfirmed time is tried again next visit.
                    windows_probed.extend([wid, *win["also_covers"]])
                delta = [
                    it for it in w_items
                    if (str(it["item_id"]), str(it.get("name") or ""), it.get("card_price")) not in seen_signatures
                ]
                if delta:
                    ok, n_new = _capture_slice_delta(
                        w_items, w_ev, slice_id=sid, kind="window", label=win["label"],
                        scheduled_for={
                            "scheduled_min_time_utc": win["scheduled_min_time_utc"],
                            "scheduled_max_time_utc": win["scheduled_max_time_utc"],
                            "local_date": win["local_date"],
                            "local_start": win["local_start"],
                            "timezone": timezone_name,
                        },
                        menu_ids=[str(w_ev.get("menu_id"))] if w_ev.get("menu_id") else [],
                    )
                    if ok and wid not in windows_with_delta:
                        windows_with_delta.append(wid)
                    print(f"  DoorDash {win['label']} ({wid}): +{len(delta)} delta items ({n_new} fetched, ok={ok})")
                else:
                    print(f"  DoorDash {win['label']} ({wid}): 0 delta items ({len(w_items)} matched existing)")
            except (requests.RequestException, RuntimeError, ValueError) as exc:
                errors.append({"window_id": wid, "reason": f"{type(exc).__name__}: {exc}"})

    # Persist probe_state into <output>.dayparts.json for recheck TTL tracking
    has_dayparting = bool(
        len(plan["menu_targets"]) > 1
        or windows_with_delta
        or dd_assessment.verdict == "confirmed_dayparting"
        or any(a.verdict == "confirmed_dayparting" for a in paired)
    )
    recheck_days = policy.dayparting_recheck_days if has_dayparting else policy.no_dayparting_recheck_days
    probe_state = {
        "last_probed_at": format_utc(now_utc) if plan["action"] != "fresh_probe_cached" else (cached_probe or {}).get("last_probed_at", format_utc(now_utc)),
        "last_evaluated_at": format_utc(now_utc),
        "action": plan["action"],
        "reason": plan["reason"],
        "has_dayparting": has_dayparting,
        "menus_captured": menus_captured,
        "probed_window_ids": sorted(set(windows_probed)),
        "windows_with_delta": sorted(set(windows_with_delta)),
        "times_checked": times_checked,
        "pickup_calendar": {
            d.isoformat(): f"{x[0][0]:%H:%M}-{x[-1][1]:%H:%M}" for d, x in calendar.items()
        } if calendar is not None else None,
        "not_offered": plan["canonical_windows"]["pruned_closed"],
        "deferred_horizon": plan["canonical_windows"]["deferred_horizon"],
        "next_recheck_at": format_utc(now_utc + dt.timedelta(days=recheck_days)),
        "paired_summary": [{"provider": a.provider, "tier": a.tier, "verdict": a.verdict, "observed_at": a.observed_at} for a in paired],
        "errors": errors,
    }
    with capture_lock(Path(str(lpath) + ".lock")):
        ledger = read_ledger(lpath, scope=scope)
        if ledger is not None:
            ledger["probe_state"] = probe_state
            write_json_checkpoint(lpath, ledger)
    return probe_state


def cmd_close(client: CamoufoxRestClient, args: argparse.Namespace) -> None:
    tab_id = client.current_tab()
    if tab_id:
        client.close_tab(tab_id)
    client.close_session()
    print("closed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", default="http://localhost:9377")
    parser.add_argument("--user", default="dd-network-spike", help="Camoufox REST profile id")
    sub = parser.add_subparsers(dest="command", required=True)

    p_open = sub.add_parser("open")
    p_open.add_argument("url")
    p_open.add_argument("--latitude", type=float, default=42.1414)
    p_open.add_argument("--longitude", type=float, default=-83.196733)
    p_open.add_argument("--timezone", default="America/Detroit")
    p_open.set_defaults(func=cmd_open)

    sub.add_parser("record").set_defaults(func=cmd_record)
    sub.add_parser("probe").set_defaults(func=cmd_probe)

    p_click = sub.add_parser("click")
    p_click.add_argument("selector")
    p_click.add_argument("--settle", type=float, default=3.0)
    p_click.set_defaults(func=cmd_click)

    p_dump = sub.add_parser("dump")
    p_dump.add_argument("--output", type=Path)
    p_dump.set_defaults(func=cmd_dump)

    p_items = sub.add_parser("items")
    p_items.add_argument("--output", type=Path)
    p_items.set_defaults(func=cmd_items)

    p_harvest = sub.add_parser("harvest")
    p_harvest.add_argument("store_id", help="numeric DoorDash store id, e.g. 2702259")
    p_harvest.add_argument("output", type=Path)
    p_harvest.add_argument("--limit", type=int, default=0, help="stop after N items (0 = all)")
    p_harvest.add_argument("--items-file", type=Path,
                           help="reuse a prior `items` JSON array for development; a bare array is unverified and always yields an incomplete harvest")
    p_harvest.add_argument("--sample-per-section", type=int, default=0,
                           help="diagnostic sample: randomly select N +/- 1 items per menu section (0 = off)")
    p_harvest.add_argument("--incremental-per-section", type=int, default=0,
                           help="full-menu mode: capture a new N +/- 3 per-section batch, preserving prior batches (0 = off)")
    p_harvest.add_argument("--incremental-mean-per-section", type=float, default=None,
                           help="full-menu mode: Poisson-sample each section with this fractional-capable mean (zero item draws allowed)")
    p_harvest.add_argument("--incremental-target-fraction", type=float, default=None,
                           help="full-menu mode: Poisson-sample this fraction in (0, 1] of each section's items per run")
    p_harvest.add_argument("--incremental-max-per-section", type=int, default=None,
                           help="optional cap on items sampled per section in incremental modes")
    p_harvest.add_argument("--incremental-overlap-rate", type=float, default=0.0,
                           help="optional fraction in [0, 1] of batch size to revisit from already-captured items on run 2+")
    p_harvest.add_argument("--sample-seed", type=int, default=20260813,
                           help="deterministic random seed used with --sample-per-section")
    p_harvest.add_argument("--resume", action="store_true", default=True,
                           help="skip items already present in the output file (default on)")
    p_harvest.add_argument("--no-resume", dest="resume", action="store_false")
    p_harvest.add_argument("--url", default=None, help="original store URL opened before any DoorDash menu redirect")
    p_harvest.add_argument("--order-mode", choices=("auto", "pickup", "delivery"), default="auto",
                           help="infer from live URL, or require it to match this explicit mode")
    p_harvest.add_argument("--latitude", type=float, default=42.197513)
    p_harvest.add_argument("--longitude", type=float, default=-83.269677)
    p_harvest.add_argument("--timezone", default="America/Detroit")
    p_harvest.add_argument("--pacing", choices=("human", "human-breaks", "fast"), default="human",
                           help="human = short varied pauses; human-breaks = adds 12-130s breaks; fast = short flat gaps")
    p_harvest.add_argument("--daypart-slice-id", default=None,
                           help="Optional explicit daypart slice ID (e.g. menu:109549231 or window:weekday_lunch)")
    p_harvest.add_argument("--daypart-slice-kind", choices=("menu", "window", "full_catalog", "live"), default=None,
                           help="Optional explicit daypart slice kind for the shared daypart ledger")
    p_harvest.add_argument("--daypart-slice-label", default=None,
                           help="Optional human label for this daypart slice")
    p_harvest.add_argument("--sweep-dayparts", action=argparse.BooleanOptionalAction, default=True,
                           help="Read every listed menu, then check the menu at each time of day and weekday the pickup calendar offers (default: on)")
    p_harvest.add_argument("--restaurant-slug", default=None,
                           help="Optional restaurant slug for looking up paired-provider daypart assessments")
    p_harvest.add_argument("--menu-scraping-root", type=Path, default=None,
                           help="Root directory of saved menu-scraping artifacts for paired daypart checks")
    p_harvest.set_defaults(func=cmd_harvest)

    sub.add_parser("close").set_defaults(func=cmd_close)

    args = parser.parse_args()
    if args.command == "harvest":
        per_section_modes = sum((
            bool(args.sample_per_section),
            bool(args.incremental_per_section),
            args.incremental_mean_per_section is not None,
            args.incremental_target_fraction is not None,
        ))
        if per_section_modes > 1:
            parser.error("--sample-per-section, --incremental-per-section, --incremental-mean-per-section, and --incremental-target-fraction cannot be combined")
        if (args.incremental_per_section or args.incremental_mean_per_section is not None or args.incremental_target_fraction is not None) and args.limit:
            parser.error("incremental per-section modes cannot be combined with --limit")
        if args.sample_per_section < 0 or args.incremental_per_section < 0:
            parser.error("per-section counts must be positive or zero")
        if args.incremental_mean_per_section is not None and (not math.isfinite(args.incremental_mean_per_section) or args.incremental_mean_per_section <= 0):
            parser.error("--incremental-mean-per-section must be positive and finite")
        if args.incremental_target_fraction is not None and (not math.isfinite(args.incremental_target_fraction) or not (0 < args.incremental_target_fraction <= 1.0)):
            parser.error("--incremental-target-fraction must be in (0, 1]")
        if args.incremental_max_per_section is not None and args.incremental_max_per_section < 1:
            parser.error("--incremental-max-per-section must be a positive integer")
        if not math.isfinite(args.incremental_overlap_rate) or not (0.0 <= args.incremental_overlap_rate <= 1.0):
            parser.error("--incremental-overlap-rate must be in [0, 1]")
    try:
        client = CamoufoxRestClient(args.server, args.user)
    except ValueError as exc:
        parser.error(str(exc))
    if not client.health():
        print(f"Camoufox REST service unavailable or not using the official backend at {args.server}.", file=sys.stderr)
        sys.exit(2)
    try:
        args.func(client, args)
    except (CheckpointError, CaptureLockedError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    run_capture_cli(main)
