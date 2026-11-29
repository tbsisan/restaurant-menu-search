#!/usr/bin/env python3
"""Capture a DoorDash store menu's prices, including promotional pricing.

Companion to the POS-side scrapers (Toast/Clover/SpotOn/AppFront) for the
DoorDash-vs-POS price comparisons in external-data/menu-scraping.

Why this exists rather than reading JSON-LD alone:

- **DoorDash's JSON-LD reports the *sale* price with no indication that it is a
  sale.** The regular price exists only in the rendered DOM, as a
  struck-through span beside the discounted one (usually with a "30% off"
  badge). Reading JSON-LD alone silently publishes promotional prices as if
  they were standing prices, and those prices move within hours. Confirmed at
  Detroit Wing Company, where it made two items appear cheaper on DoorDash when
  their regular prices are +20%.
- **The same store serves different prices for pickup and delivery.**
  `?pickup=true` and the bare store URL return different menus from the same
  JSON-LD block. The uplift is a per-merchant setting: measured at 1.20x for
  Poke Poke and New Hunan, 1.10x for Cheezy, and exactly 1.0 for Brome, Detroit
  Wing Co and El Nacimiento. It must be captured, not assumed.

Both points are written up in
external-data/menu-scraping/price-comparison-methodology.md (sections 1 and 3b).

Output shape:

    {
      "source_url": ...,
      "captured_modes": ["pickup", "delivery"],
      "modes": {
        "pickup": {
          "final_url": ...,
          "item_count": N,
          "promotion_count": M,
          "items": [
            {"section", "name",
             "price",            # the standing price: regular when discounted
             "price_sale",       # only when on promotion
             "price_regular",    # only when on promotion
             "discount_label",   # e.g. "30% off", when shown
             "on_promotion": bool}
          ],
          "store_offers": ["$6 off on $40+", ...]   # basket-level, not per item
        },
        "delivery": {...}
      }
    }

`price` is deliberately the *regular* price when an item is discounted, so a
downstream comparison uses the standing price by default; the promotional price
is kept alongside rather than thrown away.

Requires the official Camoufox REST service (`camoufox-rest --headful` for
headed or `camoufox-rest` for headless).
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path
from typing import Any

import requests

from camoufox_rest_health import is_official_backend
from scrape_network_policy import block_unverified_capture

# JSON-LD carries the menu with one price per item (the sale price when an item
# is discounted). `hasMenuSection` is nested as an array of arrays, so it is
# flattened recursively - a flat parse silently yields zero items.
EXTRACT_JSONLD_JS = r"""
(function() {
  function flat(a) {
    var out = [];
    (Array.isArray(a) ? a : [a]).forEach(function(x) {
      if (Array.isArray(x)) { out = out.concat(flat(x)); }
      else if (x) { out.push(x); }
    });
    return out;
  }
  var rows = [];
  Array.from(document.querySelectorAll('script[type="application/ld+json"]')).forEach(function(s) {
    var j;
    try { j = JSON.parse(s.textContent); } catch (e) { return; }
    var menus = [];
    if (j['@type'] === 'Menu') { menus.push(j); }
    if (j.hasMenu) { menus.push(j.hasMenu); }
    menus.forEach(function(m) {
      flat(m.hasMenuSection || []).forEach(function(sec) {
        flat(sec.hasMenuItem || []).forEach(function(it) {
          var off = it.offers || {};
          rows.push({
            section: sec.name || null,
            name: it.name || null,
            description: it.description || '',
            price: off.price !== undefined ? String(off.price) : null
          });
        });
      });
    });
  });
  // "Most Ordered" and similar shelves repeat items from real sections.
  var seen = {}, dedup = [];
  rows.forEach(function(r) {
    var k = (r.section || '') + '||' + (r.name || '');
    if (!seen[k]) { seen[k] = 1; dedup.push(r); }
  });
  return JSON.stringify(dedup);
})()
""".strip()

# Promotional pricing lives only in the DOM: a struck-through price beside the
# discounted one. Detected by computed style rather than class name, because
# DoorDash's class names are content-hashed.
EXTRACT_PROMOTIONS_JS = r"""
(function() {
  var struck = [];
  Array.from(document.querySelectorAll('*')).forEach(function(e) {
    if (e.children.length !== 0) { return; }
    var decoration = (window.getComputedStyle(e).textDecorationLine || '');
    if (decoration.indexOf('line-through') === -1) { return; }
    var text = (e.textContent || '').trim();
    if (/^\$[0-9]/.test(text)) { struck.push(e); }
  });
  var rows = [];
  struck.forEach(function(e) {
    // Walk up until we reach a block that also carries the item name, i.e. the
    // first ancestor whose first text line is not itself a price.
    var node = e, card = null;
    for (var i = 0; i < 8 && node; i++) {
      node = node.parentElement;
      if (!node) { break; }
      var lines = (node.innerText || '').split('\n')
        .map(function(s) { return s.trim(); })
        .filter(Boolean);
      if (lines.length >= 2 && !/^\$/.test(lines[0])) { card = lines; break; }
    }
    if (!card) { return; }
    var regular = (e.textContent || '').trim();
    var prices = card.filter(function(s) { return /^\$[0-9]/.test(s); });
    var sale = prices.filter(function(p) { return p !== regular; })[0] || null;
    var label = card.filter(function(s) { return /% off/i.test(s); })[0] || null;
    rows.push({name: card[0], price_sale: sale, price_regular: regular, discount_label: label});
  });
  var seen = {}, dedup = [];
  rows.forEach(function(r) {
    var k = r.name + '||' + r.price_regular;
    if (!seen[k]) { seen[k] = 1; dedup.push(r); }
  });
  return JSON.stringify(dedup);
})()
""".strip()

# Store-level offers ("$6 off on $40+", "20% off", "Free delivery") are spend
# thresholds and store-wide promotions, not per-item prices - they must be kept
# separate from the menu so an item price is never quietly discounted by one.
# DoorDash renders them as bare spans with no testid or stable class, so this
# matches on text shape and keeps the raw string rather than trying to parse a
# threshold out of it.
EXTRACT_STORE_OFFERS_JS = r"""
(function() {
  var patterns = [
    /^\$[0-9.]+ off on \$[0-9.]+\+?$/i,
    /^\$[0-9.]+ off\b.{0,40}$/i,
    /^[0-9]{1,2}% off\b.{0,40}$/i,
    /^spend \$[0-9.]+.{0,40}$/i,
    /^save \$[0-9.]+.{0,30}$/i,
    /^free delivery\b.{0,30}$/i,
    /^buy [0-9]+,? get\b.{0,30}$/i
  ];
  var found = [];
  Array.from(document.querySelectorAll('*')).forEach(function(e) {
    if (e.children.length !== 0) { return; }
    var text = (e.textContent || '').trim();
    if (!text || text.length > 60) { return; }
    for (var i = 0; i < patterns.length; i++) {
      if (patterns[i].test(text)) { found.push(text); return; }
    }
  });
  var seen = {}, dedup = [];
  found.forEach(function(t) { if (!seen[t]) { seen[t] = 1; dedup.push(t); } });
  return JSON.stringify(dedup);
})()
""".strip()

PICKUP_PARAM = "pickup=true"


class CamoufoxRestClient:
    def __init__(self, server: str, user_id: str) -> None:
        self.server = server.rstrip("/")
        self.user_id = user_id

    def health(self) -> bool:
        return is_official_backend(self.server)

    def open_tab(self, url: str, lat: float, lon: float, timezone_id: str, attempts: int = 3) -> str:
        """Open a tab, retrying a navigation timeout.

        Camoufox REST can return HTTP 500 wrapping `page.goto: Timeout 30000ms exceeded`
        when a heavy DoorDash store page misses the domcontentloaded deadline.
        Observed to be transient - the same URL succeeds on the next attempt -
        so a failure here should not abort a multi-restaurant run.
        """
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self._open_tab_once(url, lat, lon, timezone_id)
            except requests.RequestException as exc:
                last = exc
                if attempt < attempts:
                    print(f"    tab open failed (attempt {attempt}/{attempts}); retrying",
                          file=sys.stderr)
                    time.sleep(random.uniform(4.0, 7.0))
        raise last  # type: ignore[misc]

    def _open_tab_once(self, url: str, lat: float, lon: float, timezone_id: str) -> str:
        resp = requests.post(
            f"{self.server}/tabs",
            json={
                "userId": self.user_id,
                "sessionKey": "default",
                "url": url,
                "locale": "en-US",
                "timezoneId": timezone_id,
                "geolocation": {"latitude": lat, "longitude": lon},
            },
            timeout=120,
        )
        resp.raise_for_status()
        return resp.json()["tabId"]

    def current_tab(self) -> str | None:
        try:
            resp = requests.get(f"{self.server}/tabs", params={"userId": self.user_id}, timeout=15)
            resp.raise_for_status()
            tabs = resp.json().get("tabs") or []
            return tabs[0].get("tabId") if tabs else None
        except (requests.RequestException, IndexError, KeyError):
            return None

    def evaluate(self, tab_id: str, expression: str, timeout: int = 90) -> Any:
        resp = requests.post(
            f"{self.server}/tabs/{tab_id}/evaluate",
            json={"userId": self.user_id, "expression": expression},
            timeout=timeout,
        )
        resp.raise_for_status()
        result = resp.json().get("result")
        if isinstance(result, str):
            try:
                return json.loads(result)
            except json.JSONDecodeError:
                return result
        return result

    def close_tab(self, tab_id: str) -> None:
        try:
            requests.delete(
                f"{self.server}/tabs/{tab_id}",
                headers={"Content-Type": "application/json"},
                data=json.dumps({"userId": self.user_id}),
                timeout=30,
            )
        except requests.RequestException:
            pass


def mode_url(store_url: str, mode: str) -> str:
    """Pickup and delivery are the same page with a different query flag."""
    base = store_url.split("?")[0].rstrip("/")
    return f"{base}/?{PICKUP_PARAM}" if mode == "pickup" else f"{base}/"


def merge_promotions(
    items: list[dict[str, Any]], promotions: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], int]:
    """Fold struck-through regular prices into the JSON-LD rows.

    JSON-LD gives the sale price for a discounted item, so where a promotion is
    found the regular price replaces `price` and both are retained.
    """
    by_name = {p["name"]: p for p in promotions if p.get("name")}
    matched = 0
    merged: list[dict[str, Any]] = []
    for item in items:
        row = dict(item)
        promo = by_name.get(item.get("name"))
        if promo and promo.get("price_regular"):
            row["price"] = promo["price_regular"]
            row["price_regular"] = promo["price_regular"]
            row["price_sale"] = promo.get("price_sale") or item.get("price")
            row["discount_label"] = promo.get("discount_label")
            row["on_promotion"] = True
            matched += 1
        else:
            row["on_promotion"] = False
        merged.append(row)
    return merged, matched


def capture_mode(client: CamoufoxRestClient, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    block_unverified_capture("DoorDash legacy price scraper")
    url = mode_url(args.url, mode)
    tab_id = client.open_tab(url, args.latitude, args.longitude, args.timezone)
    try:
        time.sleep(random.uniform(8.0, 11.0))  # let the SPA hydrate before reading
        final_url = client.evaluate(tab_id, "location.href")
        body = client.evaluate(tab_id, "(document.body.innerText || '').slice(0, 4000)") or ""
        blocked = any(
            phrase in str(body).lower()
            for phrase in ("verify you are human", "access denied", "unusual traffic")
        )
        items = client.evaluate(tab_id, EXTRACT_JSONLD_JS) or []
        promotions = client.evaluate(tab_id, EXTRACT_PROMOTIONS_JS) or []
        store_offers = client.evaluate(tab_id, EXTRACT_STORE_OFFERS_JS) or []
    finally:
        client.close_tab(tab_id)

    if not isinstance(items, list):
        items = []
    if not isinstance(promotions, list):
        promotions = []
    if not isinstance(store_offers, list):
        store_offers = []
    merged, matched = merge_promotions(items, promotions)
    unmatched = [p["name"] for p in promotions if p.get("name") not in {i.get("name") for i in items}]
    return {
        "final_url": final_url,
        "blocked": blocked,
        "item_count": len(merged),
        "priced_item_count": sum(1 for i in merged if i.get("price")),
        "promotion_count": matched,
        "promotions_found_in_dom": len(promotions),
        # Spend-threshold coupons and store-wide promos. Kept separate from item
        # prices: they apply to a basket, not to any single item, so folding
        # them into a price would understate every item.
        "store_offers": store_offers,
        # A promotion whose name never matched a JSON-LD row is evidence the
        # merge is incomplete, not something to quietly drop.
        "unmatched_promotions": unmatched,
        "items": merged,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("url", help="DoorDash store URL, e.g. https://www.doordash.com/store/<slug-id>/")
    parser.add_argument("output", type=Path)
    parser.add_argument("--mode", choices=("pickup", "delivery", "both"), default="both",
                        help="fulfilment mode(s) to capture (default: both, since prices can differ)")
    parser.add_argument("--latitude", type=float, default=42.197513)
    parser.add_argument("--longitude", type=float, default=-83.269677)
    parser.add_argument("--timezone", default="America/Detroit")
    parser.add_argument("--server", default="http://localhost:9377")
    parser.add_argument("--user", default="doordash-prices", help="Camoufox REST profile id")
    args = parser.parse_args()

    client = CamoufoxRestClient(args.server, args.user)
    if not client.health():
        print(f"Camoufox REST service unavailable or not using the official backend at {args.server}. "
              "Start camoufox-rest --headful (or camoufox-rest for headless).", file=sys.stderr)
        sys.exit(2)

    modes = ["pickup", "delivery"] if args.mode == "both" else [args.mode]
    captured: dict[str, Any] = {}
    for index, mode in enumerate(modes):
        if index:
            time.sleep(random.uniform(4.0, 8.0))
        captured[mode] = capture_mode(client, args, mode)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(
            {"source_url": args.url, "captured_modes": modes, "modes": captured},
            indent=2,
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )

    for mode in modes:
        c = captured[mode]
        warn = "  *** BOT CHECK ***" if c["blocked"] else ""
        promo = f", {c['promotion_count']} on promotion" if c["promotion_count"] else ""
        stray = (f", {len(c['unmatched_promotions'])} promotions UNMATCHED"
                 if c["unmatched_promotions"] else "")
        print(f"  {mode:<9} {c['priced_item_count']:>3} priced / {c['item_count']:>3} items{promo}{stray}{warn}")
        for offer in c["store_offers"]:
            print(f"            store offer: {offer}")
    if len(modes) == 2:
        def priced(mode: str) -> dict[str, float]:
            out = {}
            for i in captured[mode]["items"]:
                p = str(i.get("price") or "").lstrip("$")
                if p:
                    try:
                        out[i["name"]] = float(p)
                    except ValueError:
                        pass
            return out
        p, d = priced("pickup"), priced("delivery")
        ratios = sorted(d[k] / p[k] for k in p if k in d and p[k])
        if ratios:
            print(f"  delivery/pickup ratio: median {ratios[len(ratios) // 2]:.4f} "
                  f"(min {ratios[0]:.4f}, max {ratios[-1]:.4f}) across {len(ratios)} items")
    print(f"Wrote {args.output}")


if __name__ == "__main__":
    main()
