#!/usr/bin/env python3
"""Scrape a Grubhub restaurant menu via a running Camoufox REST service.

No LLM involved: accumulate virtualized DOM item cards while scrolling,
then capture full returned modifier trees through the menu-item API in the
same official browser context. Native DOM options remain a limited fallback.

Requires `camoufox-rest --headful` for headed or `camoufox-rest` for
headless. The service must identify backend `official-camoufox`.
"""

from __future__ import annotations

import argparse
import json
import re
import random
import uuid
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "external-data/scripts"))
from scrape_network_policy import require_capture_proxy
from camoufox_rest_client import CamoufoxRestClient as BaseCamoufoxRestClient, BrowserProfileError, run_capture_cli
from grubhub_options import capture_options, capture_key, read_checkpoint, write_checkpoint, complete_capture
from grubhub_options_api import fetch_full_catalog
from grubhub_category_recovery import revisit
from grubhub_branch_recovery import (fresh_branch_candidate, pickup_matches_branch, pickup_reset_signal,
                                     recover_pickup_branch, recover_pickup_reset, select_after_redirect)
from grubhub_order_mode import output_directory, select_order_mode, PickupUnavailable, OrderControlsTimeout, ControlFailure
from grubhub_control_evidence import delivery_only, diagnostics, empty_menu_reason, save_failure, transient_controls
from grubhub_inventory import (ScrollBudget, category_budget, delivery_price_index, label,
                               matches_delivery_price, retail_counts)
from grubhub_order_mode import (ADDRESS_PRESENT_JS, DELIVERY_ADDRESS_PROMPT_JS, ORDER_MODE_STATE_JS, PREORDER_NOTICE_JS,
                                PREORDER_OK, check_pickup_prompt)
from grubhub_harvest_batch import read_batch, select_batch, progress as batch_progress, record_discovery
from grubhub_observation_history import prepare_history, history_path, missing_category_tabs
from menu_capture_storage import atomic_json, capture_lock, CheckpointError, CaptureLockedError
from menu_daypart_merge import infer_live_window_slice, publish_merged_slice
from menu_ratings import grubhub_restaurant_rating, stamp_feedback
from menu_browser_interactions import dismiss_blockers, InteractionError, MenuScroll, poll_until, reload_stalled_menu
from menu_capture_control import Pacing, run_capture
from grubhub_capture_control import capture_attempt, describe_attempt, recover_detail_context, restaurant_identity
from menu_virtualized_discovery import discover, Observation, OverlapPolicy, Viewport, StopDiscovery

# Must stay in sync with the "Extraction Snippet" section of ../SKILL.md.
EXTRACT_JS = r"""
(() => {
const mode = document.querySelector('input[name="orderMethod"]:checked')?.value;
const deliveryAddressPrompt = DELIVERY_ADDRESS_PROMPT;
return JSON.stringify(Array.from(document.querySelectorAll('article.restaurant-menu-item')).map(article => {
  const btn = article.querySelector('button.restaurant-menu-item__button') || article;
  const wrapper = article.closest('[data-testid^="Item"]');
  const testid = wrapper ? wrapper.getAttribute('data-testid') : '';
  const m = /^Item(\d+)-(.+)$/.exec(testid || '');
  const wrapperItemId = m ? m[1] : '';
  const categorySegment = m ? m[2] : '';
  const text = btn.innerText.trim();
  const nameNode = article.querySelector('[data-testid="menu-item-name-container"] h6, h3, h4');
  const name = (nameNode ? nameNode.innerText : '') || text.split('\n')[0] || '';
  const categoryName = categorySegment === 'popularItems'
    ? 'Best Sellers'
    : (wrapper ? (wrapper.getAttribute('impressionid') || '') : '');
  const r=article.getBoundingClientRect();
  return {
    selected_mode:mode,
    page_url:location.origin+location.pathname,
    delivery_address_prompt:deliveryAddressPrompt,
    in_viewport:r.width>0&&r.height>0&&r.bottom>0&&r.top<innerHeight&&r.right>0&&r.left<innerWidth&&getComputedStyle(article).visibility!=='hidden',
    id: btn.getAttribute('impressionid') || wrapperItemId || '',
    category_id: categorySegment || '',
    category_name: categoryName,
    name: name,
    description: (article.querySelector('[data-testid="menu-item-description"]') || {}).innerText || '',
    button_text: text,
    is_best_seller: categorySegment === 'popularItems' || /^best seller$/im.test(text),
    is_popular: /^popular$/im.test(text),
    price: (article.querySelector('[data-testid="menu-item-price"]') || {}).innerText
      || (text.match(/\$[\d.]+\+?/) || [''])[0],
  };
}));
})()
""".strip().replace('DELIVERY_ADDRESS_PROMPT', DELIVERY_ADDRESS_PROMPT_JS)

SCROLL_STATE_JS = (
    "(() => ({"
    "page_url:location.origin+location.pathname,"
    f"delivery_address_prompt:{DELIVERY_ADDRESS_PROMPT_JS},"
    f"address_present:{ADDRESS_PRESENT_JS},page_age_ms:Math.round(performance.now()),"
    "selected_mode:document.querySelector('input[name=\"orderMethod\"]:checked')?.value,"
    "y:window.scrollY,"
    "height:window.innerHeight,"
    "total:document.documentElement.scrollHeight,"
    "max_y:(typeof window.scrollMaxY==='number'&&Number.isFinite(window.scrollMaxY))?window.scrollMaxY:null,"
    "body_overflow:getComputedStyle(document.body).overflowY,"
    "dialogs:Array.from(document.querySelectorAll('[role=\"dialog\"],[data-testid=\"modal-backdrop\"]')).filter(n=>n.getClientRects().length).length"
    "}))()"
)


def viewport_from_scroll_state(value: dict[str, Any]) -> Viewport:
    """Build discovery Viewport, honoring Firefox scrollMaxY only when unlocked and dialog-free."""
    y, height, total = value.get('y'), value.get('height'), value.get('total')
    base = Viewport(y, height, total)
    max_y = value.get('max_y')
    body_overflow = value.get('body_overflow')
    dialogs = value.get('dialogs') or 0
    if (
        not isinstance(max_y, bool)
        and isinstance(max_y, (int, float))
        and math.isfinite(max_y)
        and max_y > 0
        and body_overflow != 'hidden'
        and dialogs == 0
        and max_y + base.height < base.total
    ):
        return Viewport(base.y, base.height, max_y + base.height)
    return base

CATEGORY_TABS_JS = r"""
(() => {
  const tabs = Array.from(document.querySelectorAll('li[role="tab"]')).map(el => (el.innerText || '').trim()).filter(Boolean);
  const stores = [];
  for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
    let data;
    try { data = JSON.parse(script.textContent); } catch { continue; }
    for (const obj of [data].flat()) {
      for (const entry of [obj, ...(Array.isArray(obj?.['@graph']) ? obj['@graph'] : [])]) {
        if (entry?.['@type'] === 'Restaurant') stores.push(entry);
      }
    }
  }
  const rated = stores.filter(store => store.aggregateRating);
  const store = stores.length === 1 ? stores[0] : (rated.length === 1 ? rated[0] : null);
  return JSON.stringify({tabs, url:location.href, store_url:store?.url, rating:store?.aggregateRating,
    name:store?.name, address:store?.address, hours:store?.openingHoursSpecification ?? store?.openingHours});
})()
""".strip()

SCHEDULE_MODAL_VISIBLE_JS = r"""
(() => {
  const notice = PREORDER_NOTICE;
  if (notice) return notice;
  const button = document.querySelector('[data-testid="close-cart-edit-modal"]');
  if(!button || !button.getClientRects().length)return false;
  const r=button.getBoundingClientRect();
  const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
  if (!hit || (hit!==button && !button.contains(hit))) return false;
  const modal = button.closest('[data-testid="cart-edit-modal"]');
  if (!modal) return true; // Legacy single-view popup.
  const visible = selector => Boolean(modal.querySelector(selector)?.getClientRects().length);
  // The scheduler's close button moves while the time choices load.
  // Closing it can reveal a settings page with the same close button.
  // The empty selector container appears before the actual time tabs.
  const geometry = [r.x, r.y, r.width, r.height];
  if (visible('[data-testid^="when-for-tab-"]')) return {view:'schedule',geometry};
  if (visible('[data-testid="whenfor-launcher"]')) return {view:'settings',geometry};
  if (visible('[data-testid="apply-when-for"]') && /not taking preorders|ok,\s*got it/i.test(modal.innerText || '')) return {view:'notice',geometry};
  return 'loading';
})()
""".strip().replace('PREORDER_NOTICE', PREORDER_NOTICE_JS)


class CamoufoxRestClient(BaseCamoufoxRestClient):
    """Shared browser transport plus Grubhub's scheduling-modal handling."""

    def wait(self, tab, timeout_ms=15000):
        # Reserve timing entries as soon as each document opens, including
        # pin changes and isolated visits. A cold load can already exceed
        # Firefox's 250 entries by the time pickup selection starts.
        try:
            self.evaluate(tab, "performance.setResourceTimingBufferSize("
                               "Math.max(5000, performance.getEntriesByType('resource').length + 2000))")
        except requests.RequestException:
            print("Could not expand Grubhub request history before pickup verification.", file=sys.stderr)
        super().wait(tab, timeout_ms=timeout_ms)

    def verify_proxy_egress(self, tab, direct):
        observed = super().verify_proxy_egress(tab, direct)
        expected = getattr(self, "_branch_egress", None)
        if expected and self.egress_evidence.get("browser_sha256") != expected:
            raise BrowserProfileError("Grubhub branch retry egress changed before navigation")
        return observed

    def isolate_branch_visit(self, tab):
        """Release the first browser before opening an isolated profile on the same proxy."""
        evidence = self.egress_evidence or {}
        if (not self.proxy or not self.route_verified or not evidence.get("verified")
                or not evidence.get("browser_sha256") or getattr(self, "_branch_egress", None)):
            raise BrowserProfileError("Cannot isolate an unverified or repeated Grubhub branch visit")
        self.close_tab(tab, strict=True)
        self.close_session(strict=True)
        self._branch_egress = evidence["browser_sha256"]
        self.session_key = "grubhub-branch-" + uuid.uuid4().hex
        if self.watch:
            self.watch.context["fresh_branch_attempted"] = True
        self._grubhub_restaurant_api_url = None
        self._grubhub_api_templates = {}
        self._grubhub_order_mode = self._grubhub_request_since = None

    def type_address(self, tab, selector, text):
        self._post(f'/tabs/{tab}/type', {'selector': selector, 'text': text})

    def reopen_branch(self, tab, url):
        """Keep the verified session and rearm the optional pickup observer."""
        store = restaurant_identity(url)
        if not self.route_verified or not self.proxy or not store:
            raise ValueError("Cannot reopen an unverified Grubhub branch")
        data = {"url": url}
        observed = getattr(self, "pickup_observer_tab", None) == tab
        if observed:
            data["observeGrubhubPickup"] = store
        response = self._post(f'/tabs/{tab}/navigate', data)
        if observed and response.get("observingPickup") is not True:
            raise RuntimeError("Grubhub pickup observation unavailable after branch recovery")
        self.wait(tab, timeout_ms=15000)

    def dismiss_modal(self, tab_id: str, *, preorder_notice_only=False) -> bool:
        """Dismiss closed-store scheduling/settings overlays and verify closure.

        This selector belongs to the order-settings dialog, not an item-options
        dialog. Recheck after a transition because the closed-store prompt can
        lead to another scheduling overlay.
        """
        expression = PREORDER_NOTICE_JS if preorder_notice_only else SCHEDULE_MODAL_VISIBLE_JS

        def probe():
            previous = None
            def settled(state):
                nonlocal previous
                if not isinstance(state, dict):
                    previous = None
                    return state != 'loading'
                stable = state == previous
                previous = state
                return stable

            result = poll_until(lambda: self.evaluate(tab_id, expression),
                                ready=settled, timeout_s=10, poll_s=.25)
            if not result.ready:
                raise InteractionError('Grubhub scheduling controls did not finish loading')
            view = result.value.get('view') if isinstance(result.value, dict) else result.value
            if view is False:
                return None
            if view == 'no_preorders':
                return {'kind': 'No preorders notice', 'selector': PREORDER_OK, 'no_conflict_retry': True}
            if preorder_notice_only or (view is not True and view not in ('schedule', 'settings', 'notice')):
                raise InteractionError('Cannot inspect Grubhub scheduling popup')
            kind = 'Order settings' if view in ('settings', 'notice') else 'Scheduling popup'
            return {'kind':kind, 'selector':'[data-testid="close-cart-edit-modal"]'}
        return bool(dismiss_blockers(self, tab_id, probe, max_actions=2, timeout_s=3, poll_s=.15))


def resolve_url(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    if args.url:
        return args.url, {}

    sources_path = args.sources_file or (menu_dir(args.restaurant_slug) / "sources.json")
    if sources_path.exists():
        sources = json.loads(sources_path.read_text(encoding="utf-8"))
        grubhub = (sources.get("platforms") or {}).get("grubhub") or {}
        if grubhub.get("url"):
            return grubhub["url"], sources

    print(
        f"No --url given and no platforms.grubhub.url in {sources_path}.\n"
        "Pass --url explicitly, or run restaurant source discovery first.",
        file=sys.stderr,
    )
    sys.exit(2)


def menu_dir(slug: str) -> Path:
    return ROOT / "external-data" / "menu-scraping" / slug


def artifact_name(path):
    try:return str(Path(path).relative_to(ROOT))
    except ValueError:return str(path)


def clean(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def dedupe_key(item: dict[str, Any]) -> tuple[str, str, str, str]:
    category_key = item.get("category_id") or item.get("category_name") or ""
    return (category_key, item.get("id", ""), item.get("name", ""), item.get("price", ""))


def read_store_header(client, tab_id, restaurant_id):
    """Keep the rating tied to the visited branch. A missing rating never blocks a menu."""
    header = client.evaluate(tab_id, CATEGORY_TABS_JS)
    if isinstance(header, list):  # legacy tabs-only browser response
        return header, {}, None
    if not isinstance(header, dict):
        return None, {}, None
    tabs = header.get('tabs')
    visited = restaurant_identity(header.get('url') or '')
    if not restaurant_id or visited != restaurant_id:
        return tabs, {}, visited
    store_url = header.get('store_url')
    linked = restaurant_identity(store_url) if isinstance(store_url, str) else None
    if linked and linked != restaurant_id:
        return tabs, {}, visited
    metadata = grubhub_restaurant_rating(header.get('rating'), datetime.now(timezone.utc).isoformat())
    for field in ('name', 'address', 'hours'):
        if header.get(field):
            metadata['listed_' + field] = header[field]
    return tabs, metadata, visited


def item_badges(items, observed_at):
    """Carry a badge across pinned and regular placements only for the same native ID."""
    by_id = {}
    for item in items:
        if not item.get("id"):
            continue
        labels = {s.strip().casefold() for s in (item.get("button_text") or "").splitlines()}
        best = item.get("is_best_seller") or item.get("category_id") == "popularItems" or "best seller" in labels
        popular = item.get("is_popular") or "popular" in labels
        if best or popular:
            fields = by_id.setdefault(str(item["id"]), {})
            if best:
                fields["is_best_seller"] = True
            if popular:
                fields["is_popular"] = True
    for fields in by_id.values():
        stamp_feedback(fields, "grubhub.menu", observed_at)
    return by_id


def scrape(args: argparse.Namespace) -> None:
    client = CamoufoxRestClient(args.server, args.user or f"grubhub-{args.restaurant_slug}")
    require_capture_proxy(getattr(client, "proxy", None), "Grubhub full capture")
    url, sources = resolve_url(args)
    lat = args.latitude if args.latitude is not None else ((sources.get("restaurant") or {}).get("latitude"))
    lon = args.longitude if args.longitude is not None else ((sources.get("restaurant") or {}).get("longitude"))
    if lat is None or lon is None:
        print("Missing --latitude/--longitude and none found in sources.json.", file=sys.stderr)
        sys.exit(2)

    expected_mode=getattr(args,"order_mode",None)
    out_dir = output_directory(getattr(args,"output_dir",None) or menu_dir(args.restaurant_slug),expected_mode)
    with capture_lock(out_dir / 'menus' / 'raw' / 'grubhub-capture.lock'):
        return _scrape_locked(args, client, url, out_dir, lat, lon)


def _scrape_locked(args, client, url, out_dir, lat, lon):
    expected_mode = getattr(args, 'order_mode', None)
    raw_dir = out_dir / "menus" / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    collect_options = not getattr(args,'no_options',False)
    checkpoint_path = raw_dir / 'grubhub-options-checkpoint.json'
    stored_entries = read_checkpoint(checkpoint_path,url) if collect_options else {}
    option_entries = {} if getattr(args,'no_resume',False) else stored_entries
    expected_mode=getattr(args,'order_mode',None)
    for entry in option_entries.values():
        if expected_mode and complete_capture(entry) and (entry.get('request_context') or {}).get('locationMode','').casefold()!=expected_mode:
            entry.update(status='failed',option_tree_complete=False,error='Cached request mode does not match '+expected_mode)
    mean=getattr(args,'incremental_mean_per_section',None)
    target_fraction=getattr(args,'incremental_target_fraction',None)
    max_per_section=getattr(args,'incremental_max_per_section',None)
    overlap_rate=getattr(args,'incremental_overlap_rate',0.0) or 0.0
    batch_mode=mean is not None or target_fraction is not None
    batch_path=raw_dir/'grubhub-harvest-state.json'
    batch_state=read_batch(batch_path,url,expected_mode or 'unspecified') if batch_mode else None
    run_id=getattr(args,'run_id',None) or uuid.uuid4().hex
    ZoneInfo(args.timezone)
    prepare_history(raw_dir,url,expected_mode)
    observation_state=batch_state if batch_mode else {'source_url':url,'order_mode':expected_mode}
    discovery_evidence=None
    mode_context=None
    if batch_mode:
        # Historical accepted evidence remains available, but cannot make a
        # newly interrupted/failed attempt appear complete.
        batch_state['complete']=False
        batch_state['last_run']={'run_id':run_id,'menu_complete':False,'new_successful':0,
                                 'option_items_attempted':0,'status':'starting'}
        atomic_json(batch_path,batch_state)
    attempted_keys = set()
    option_attempts = 0
    option_limit = getattr(args,'max_option_items',0)
    initial_successful={key for key,entry in option_entries.items() if complete_capture(entry)}
    pacing=Pacing({'item':(.4,1.1) if getattr(args,'pacing','human')=='human' else 0,
                   'retry':(1.,2.),'render':2.,'recovery_render':2.,'scroll':(.65,1.3),
                   'overlap_recovery':(1.6,2.6)})
    if not client.health():
        print(f"Camoufox REST service not reachable at {args.server}. Start camoufox-rest --headful (or camoufox-rest for headless); backend must be official-camoufox.", file=sys.stderr)
        sys.exit(2)

    lookahead = getattr(args, "lookahead", False)
    if lookahead and (collect_options or expected_mode != "pickup"):
        raise ValueError("Lookahead requires a pickup inventory without item details")
    observation = None
    watch = {"observe_grubhub_pickup": restaurant_identity(url)} if lookahead else {}
    tab_id = client.open_tab(url, lat, lon, args.timezone, **watch)
    verified_route = getattr(client, 'route_verified', False) is True
    rest_id_for_catalog = restaurant_identity(url)
    control_reload = None
    delivery_catalog = False
    pickup_reset = None
    fresh_branch = None

    def keep_failure(reason, state):
        if not collect_options and expected_mode == "pickup" and verified_route:
            try:
                save_failure(raw_dir, client, tab_id, run_id, rest_id_for_catalog, reason,
                             dict(state, control_reload=control_reload, pickup_reset_attempted=bool(pickup_reset),
                                  fresh_branch_attempted=bool(fresh_branch)))
            except OSError:
                print("Unable to persist Grubhub control diagnostics", file=sys.stderr)

    try:
        client.wait(tab_id, timeout_ms=15000)
        pacing.pause('render')

        allow_closed_preorder = bool(getattr(args, 'allow_closed_preorder', False))
        def select_mode():
            if allow_closed_preorder or (verified_route and expected_mode == "pickup"):
                return select_order_mode(client, tab_id, expected_mode, allow_closed_preorder=allow_closed_preorder,
                                         expected_restaurant_id=rest_id_for_catalog)
            return select_order_mode(client, tab_id, expected_mode)

        def recover_pickup(recover, original):
            nonlocal tab_id, fresh_branch
            try:
                return recover(client, tab_id, url, getattr(args, "address", ""), (lat, lon), select_mode, original)
            except ControlFailure as exc:
                if (fresh_branch or collect_options or batch_mode or expected_mode != "pickup"
                        or not fresh_branch_candidate(client, tab_id, url, exc)):
                    raise
                fresh_branch = exc.diagnostics["restaurant_id"]
                atomic_json(raw_dir / "grubhub-branch-retry.json", dict(
                    run_id=run_id, store_id=rest_id_for_catalog, previous=exc.diagnostics))
                print("  Grubhub redirected after setting the pin. Retrying once in a fresh session.", flush=True)
                client.isolate_branch_visit(tab_id)
                tab_id = None
                tab_id = client.open_tab(url, lat, lon, args.timezone, **watch)
                if client.route_verified is not True:
                    raise BrowserProfileError("Grubhub branch retry egress verification missing")
                client.wait(tab_id, timeout_ms=15000)
                pacing.pause("render")
                # Use the first navigation. Reopening a matched store once a
                # pin exists can itself cause another redirect (Cold Stone).
                since = client.evaluate(tab_id, "performance.timeOrigin")
                return select_after_redirect(client, tab_id, rest_id_for_catalog, since, select_mode)

        def select_initial_branch():
            # A recovered branch may itself be delivery-only. Handle its
            # refusal in the same place as a direct visit, before traversal.
            try:
                return select_mode()
            except ControlFailure as exc:
                if (exc.reason != "grubhub_branch_mismatch" or expected_mode != "pickup"
                        or not verified_route or not rest_id_for_catalog):
                    raise
                return recover_pickup(recover_pickup_branch, exc)

        if expected_mode:
            try:
                mode_context = select_initial_branch()
            except PickupUnavailable as exc:
                # A pickup failure alone never authorizes reading delivery prices.
                proof = exc.diagnostics
                if (not getattr(args, 'allow_delivery_catalog', False) or collect_options or batch_mode
                        or not verified_route or expected_mode != 'pickup' or exc.reason != 'delivery_only'
                        or not rest_id_for_catalog or proof.get('restaurant_id') != rest_id_for_catalog
                        or not delivery_only(proof)
                        or (proof.get('delivery_only') and not proof.get('delivery_prompt_dismissed'))):
                    raise
                try:
                    verified = select_order_mode(client, tab_id, 'delivery', expected_restaurant_id=rest_id_for_catalog)
                except OrderControlsTimeout as timeout:
                    # The pickup refusal remains valid even if the delivery page is empty.
                    raise exc from timeout
                if (verified.get('selected_mode') != 'delivery' or verified.get('ui_verified') is not True
                        or verified.get('delivery_request_matches_branch') is not True
                        or verified.get('last_restaurant_request_mode') != 'DELIVERY'):
                    raise
                # Keep the original pickup directory and its observation history
                # isolated even if the tab changes mode again during traversal.
                delivery_catalog = True
                if proof.get('branch_recovery'):
                    verified = dict(verified, branch_recovery=proof['branch_recovery'],
                                    redirected_from=proof['redirected_from'],
                                    public_pin_applied=bool(proof.get('public_pin_applied')))
                expected_mode, mode_context = 'delivery', verified
                lookahead = allow_closed_preorder = False
                out_dir = out_dir / 'delivery-catalog'
                raw_dir = out_dir / 'menus' / 'raw'
                raw_dir.mkdir(parents=True, exist_ok=False)
                prepare_history(raw_dir, url, expected_mode)
                observation_state = {'source_url': url, 'order_mode': expected_mode}
            except OrderControlsTimeout as exc:
                # The normal readiness wait has already elapsed. Start from
                # scratch on this same verified tab before reading any prices.
                if (collect_options or expected_mode != 'pickup' or not verified_route
                        or not transient_controls(exc.reason, exc.diagnostics, rest_id_for_catalog)):
                    raise

                def restore_controls():
                    nonlocal mode_context, control_reload
                    control_reload = exc.reason
                    client.wait(tab_id, timeout_ms=15000)
                    pacing.pause('recovery_render')
                    observed = restaurant_identity(client.evaluate(tab_id, 'location.href'))
                    if observed != rest_id_for_catalog:
                        raise ControlFailure('Grubhub restaurant identity mismatch', 'grubhub_branch_mismatch',
                                             {'restaurant_id': observed})
                    mode_context = select_mode()
                    mode_context['control_reload'] = control_reload

                if not reload_stalled_menu(client, tab_id, restore=restore_controls,
                                           matches_url=lambda u: restaurant_identity(u) == rest_id_for_catalog,
                                           reason='Grubhub order controls did not load'):
                    raise
        client.dismiss_modal(tab_id)
        catalog_diagnostics = []
        delivery_prices = {}
        pending_prices = {}

        def check_card_price(card):
            if matches_delivery_price(card, delivery_prices, after_reset=bool(pickup_reset)):
                raise ControlFailure('Grubhub pickup mode mismatch, saw a distinct delivery price',
                                     'pickup_mode_mismatch', dict(restaurant_id=rest_id_for_catalog,
                                                                  delivery_price_match=True,
                                                                  price_item_id=card.get('id')))

        def read_catalog(phase):
            nonlocal delivery_prices
            result = fetch_full_catalog(client, tab_id, rest_id_for_catalog, expected_mode)
            if not collect_options and expected_mode == 'pickup':
                delivery_prices = (delivery_price_index(result, rest_id_for_catalog)
                                   if result.get('available') and result.get('items') else None)
                # The catalog may first become available after scrolling.
                for card in pending_prices.values():
                    check_card_price(card)
                pending_prices.clear()
            # Save reason codes only. Never log request templates or response bodies.
            reason = str(result.get('reason') or 'empty_catalog').partition(':')[0]
            if result.get('available') and result.get('items'):
                reason = 'loaded'
            elif not re.fullmatch(r'http_[0-9]{3}|no_restaurant_api_template|browser_transport_error|timeout|'
                                  r'fetch_error|invalid_response|malformed_full_catalog|empty_catalog', reason):
                reason = 'unknown'
            catalog_diagnostics.append({'phase': phase, 'result': reason})
            return result

        def prefetch_catalog(phase):
            if not getattr(args, 'include_unavailable_dayparts', False) or not rest_id_for_catalog:
                return None
            catalog = read_catalog(phase)
            if catalog.get('available') and catalog.get('url'):
                client._grubhub_restaurant_api_url = catalog['url']
            return catalog

        prefetched_full_catalog = prefetch_catalog('initial')
        shot = client.screenshot(tab_id)
        if shot:
            (raw_dir / f"grubhub-{args.restaurant_slug}-evidence.png").write_bytes(shot)

        tabs_read=poll_until(lambda:read_store_header(client, tab_id, rest_id_for_catalog),
            ready=lambda value:isinstance(value[0],list) and all(isinstance(tab,str) for tab in value[0]),
            timeout_s=2,poll_s=.3,max_attempts=3)
        if not tabs_read.ready:raise RuntimeError('Cannot inspect Grubhub category tabs')
        category_tabs, store_rating, header_id=tabs_read.value

        last_scroll_state: dict[str, Any] = {}
        address_changes = []

        def check_branch(observed):
            # A chain may redirect to a different location on mode selection.
            # Keep the final inventory check too, including for missing IDs.
            if (not collect_options and (expected_mode == 'pickup' or delivery_catalog) and rest_id_for_catalog
                    and observed and observed != rest_id_for_catalog):
                if expected_mode == 'pickup' and last_scroll_state:
                    raise ControlFailure("Grubhub restaurant identity mismatch during traversal",
                                         "grubhub_branch_mismatch", {"restaurant_id": observed})
                keep_failure("grubhub_branch_mismatch", {"restaurant_id": observed})
                raise ValueError(f"Grubhub restaurant identity mismatch "
                                 f"(requested={rest_id_for_catalog}, observed={observed})")

        check_branch(header_id)

        def capture_item(key,item):
            pacing.pause('item')
            def checkpoint_attempt(outcome,attempts):
                outcome={**outcome,'capture_diagnostic':attempts[-1],'capture_attempts':attempts,
                         'item_evidence':{k:item.get(k) for k in ('id','name','price')}}
                option_entries[key]=outcome
                write_checkpoint(checkpoint_path,url,option_entries)
                if batch_mode:
                    batch_state['last_run']['new_successful']=sum(
                        key not in initial_successful and complete_capture(entry) for key,entry in option_entries.items())
                    batch_state['last_run']['option_items_attempted']=option_attempts
                    batch_state['harvest']={'selection':batch_progress(batch_state,url,discovered,option_entries)}
                    atomic_json(batch_path,batch_state)
            def restore(diagnostic):
                nonlocal tab_id
                if allow_closed_preorder:
                    try:
                        restored=recover_detail_context(client,tab_id,url,expected_mode,lat,lon,args.timezone,pacing,allow_closed_preorder=True)
                    except TypeError:
                        restored=recover_detail_context(client,tab_id,url,expected_mode,lat,lon,args.timezone,pacing)
                else:
                    restored=recover_detail_context(client,tab_id,url,expected_mode,lat,lon,args.timezone,pacing)
                if not restored:return False
                tab_id=restored
                return True
            result=run_capture(
                lambda: capture_attempt(lambda: capture_options(client,tab_id,item,raw_dir=raw_dir,expected_mode=expected_mode)),
                describe_attempt,checkpoint_attempt,pacing=pacing,max_attempts=2,recover=restore,
            )
            if result.stop_reason=='recovery_failed':
                raise RuntimeError('Grubhub context recovery failed; checkpoint saved, rerun to resume')
            if result.stop_reason!='success' and result.attempts[-1].get('recovery_required'):
                kind=result.attempts[-1].get('kind','unknown')
                raise RuntimeError(f"Grubhub item {item['id']} failed after {len(result.attempts)} attempts "
                                   f"({kind}). Checkpoint saved, rerun to resume")
            outcome=option_entries[key]
            if outcome['status']=='failed' and client.evaluate(tab_id,'!!document.querySelector(\'[data-testid="emi-container"]\')'):
                raise RuntimeError('Option capture left an item dialog open; checkpoint saved')
            return outcome

        def check_mode(state, phase):
            # Radios may unmount on scroll or be absent at pickup-only stores.
            # A visible change of method invalidates the whole price inventory.
            if expected_mode == 'pickup':
                check_pickup_prompt(state, header_id, phase)
            selected = state.get('selected_mode') or state.get('selected')
            if expected_mode and selected and str(selected).lower() != expected_mode:
                if expected_mode == 'pickup' and last_scroll_state and selected == 'DELIVERY':
                    raise ControlFailure(f"Grubhub pickup mode mismatch during {phase}",
                                         "pickup_mode_mismatch", {"restaurant_id": header_id, "selected": selected})
                keep_failure("pickup_mode_mismatch", {"restaurant_id": header_id, "selected": selected})
                raise ValueError(f"Grubhub {expected_mode} mode mismatch during {phase} "
                                 f"(selected={selected!r})")

        price_reads = {}
        read_number = 0

        def read_items():
            nonlocal read_number
            result=poll_until(lambda:client.evaluate(tab_id,EXTRACT_JS),
                ready=lambda value:isinstance(value,list) and all(isinstance(item,dict) and item.get('id') for item in value),
                timeout_s=2,poll_s=.3,max_attempts=3)
            if not result.ready:raise StopDiscovery('item_extraction_invalid')
            # Read mode in the same DOM snapshot as the cards, before they
            # can enter a checkpoint or trigger a detail capture.
            read_number += 1
            for item in result.value:
                if item.get('page_url'):
                    check_branch(restaurant_identity(item['page_url']))
                check_mode(item, 'item extraction')
                if not collect_options and expected_mode == 'pickup' and item.get('price') and item.get('category_name'):
                    key = label(item['category_name']), item['id']
                    if delivery_prices is None and not item.get('selected_mode'):
                        pending_prices[key, item.get('name'), item['price']] = item
                    else:
                        check_card_price(item)
                    price_reads.setdefault(key, {}).setdefault(item['price'], dict(
                        read=read_number, selected=item.get('selected_mode'), visible=item.get('in_viewport')))
            visible={str(item['id']) for item in result.value if item.get('in_viewport',True)}
            items=[{k:v for k,v in item.items() if k not in (
                'in_viewport','selected_mode','delivery_address_prompt','page_url')} for item in result.value]
            return Observation(items,{'mounted_items':len(items),'scroll_input':scroll.last_input},visible)

        scroll = MenuScroll(client, tab_id)

        def valid_position(value):
            if not isinstance(value,dict):return False
            try:viewport_from_scroll_state(value)
            except ValueError:return False
            return True

        def read_position():
            nonlocal last_scroll_state
            result=poll_until(lambda:client.evaluate(tab_id,SCROLL_STATE_JS),ready=valid_position,
                              timeout_s=2,poll_s=.3,max_attempts=3)
            if not result.ready:raise StopDiscovery('scroll_state_invalid')
            value=result.value
            branch_id = restaurant_identity(value.get('page_url') or '')
            present = value.get('address_present')
            if type(present) is bool and (not address_changes or address_changes[-1]['address_present'] != present):
                address_changes.append(diagnostics(dict(address_present=present, page_age_ms=value.get('page_age_ms'))))
            check_branch(branch_id)
            check_mode(value, 'scroll check')
            vp=viewport_from_scroll_state(value)
            at_bottom=vp.y + vp.height >= vp.total - 8
            scroll.observe(vp.y, allow_page_down=not at_bottom
                           and value.get('body_overflow') not in ('hidden', 'clip')
                           and value.get('dialogs') == 0)
            last_scroll_state = {
                'restaurant_id': branch_id,
                'selected_mode': value.get('selected_mode'),
                'address_present': value.get('address_present'),
                'page_age_ms': value.get('page_age_ms'),
                'max_y': value.get('max_y'),
                'body_overflow': value.get('body_overflow'),
                'dialogs': value.get('dialogs'),
                'doc_scroll_height': value.get('total'),
                'effective_total': vp.total,
            }
            return vp

        def capture_mounted(items):
            nonlocal option_attempts
            for item in items:
                option_key=capture_key(url,item)
                if complete_capture(option_entries.get(option_key,{})) or option_key in attempted_keys:continue
                if option_limit and option_attempts>=option_limit:continue
                attempted_keys.add(option_key)
                option_attempts+=1
                outcome=capture_item(option_key,item)
                print(f"    options {item['id']}: {outcome['status']}")

        def save_dom(items, progress):
            atomic_json(raw_dir/'grubhub-discovery-progress.json',{
                'schema_version':1,'source_url':url,'order_mode':expected_mode,'run_id':run_id,
                'complete':False,'items':items,'category_tabs':category_tabs,
                'scroll_diagnostics':last_scroll_state,'traversal':progress})

        def checkpoint_discovery(items,progress):
            nonlocal discovery_evidence
            save_dom(items, progress)
            if progress['phase']=='frame':
                row=progress['scroll_trace'][-1]
                print(f"  stop {progress['frames']}: new={row['new_items']} total_unique={len(items)} "
                      f"stalls={progress['stalled_frames']} bottom_stable={progress['stable_bottom_frames']}")

            if progress['phase']=='finished':
                missing=missing_category_tabs(category_tabs, items)
                inventory_complete=bool(items) and progress['stop_reason']=='bottom_stable' and not missing
                discovery_evidence=record_discovery(observation_state,raw_dir,items,category_tabs,inventory_complete,
                    traversal=progress,started_at=discovery_started_at,timezone=args.timezone,
                    mode_context=mode_context,run_id=run_id + (':pickup_reset' if pickup_reset else ''))
                if batch_mode:
                    batch_state['last_run'].update(menu_complete=inventory_complete,status=progress['stop_reason'])
                    atomic_json(batch_path,batch_state)

        def reload_menu():
            if (fresh_branch or control_reload or not verified_route or not expected_mode or not header_id or header_id != rest_id_for_catalog
                    or not (mode_context or {}).get('ui_verified') or mode_context.get('closed_store_preorder')
                    or attempted_keys):
                return False

            def restore():
                nonlocal mode_context, prefetched_full_catalog, category_tabs, store_rating
                client.wait(tab_id, timeout_ms=15000)
                pacing.pause('recovery_render')
                if restaurant_identity(client.evaluate(tab_id, 'location.href')) != header_id:
                    raise StopDiscovery('restaurant_changed_after_reload')
                client._grubhub_restaurant_api_url = None
                mode_context = select_order_mode(client, tab_id, expected_mode, expected_restaurant_id=header_id)
                if (mode_context.get('selected_mode') != expected_mode or not mode_context.get('ui_verified')
                        or (delivery_catalog and (not mode_context.get('delivery_request_matches_branch')
                            or mode_context.get('last_restaurant_request_mode') != 'DELIVERY'))
                        or mode_context.get('closed_store_preorder')):
                    raise StopDiscovery('order_mode_changed_after_reload')
                client.dismiss_modal(tab_id)
                tabs, rating, identity = read_store_header(client, tab_id, header_id)
                if identity != header_id or not tabs or tabs != category_tabs:
                    raise StopDiscovery('menu_changed_after_reload')
                category_tabs, store_rating = tabs, rating
                pending_prices.clear()
                prefetched_full_catalog = prefetch_catalog('after_reload')
                price_reads.clear()
                scroll.reset()

            return reload_stalled_menu(client, tab_id, matches_url=lambda u: restaurant_identity(u) == header_id,
                                       restore=restore)

        adaptive = bool(getattr(args, 'adaptive_inventory', False) and not collect_options
                        and (expected_mode == 'pickup' or delivery_catalog) and verified_route)
        for pass_number in range(2):
            discovery_started_at=datetime.now(timezone.utc).isoformat()
            large_retail = retail_counts((prefetched_full_catalog or {}).get('items') or [])
            budget = ScrollBudget(args.max_scrolls, args.max_stalls, adaptive and not large_retail)
            try:
                traversal=discover(read_items,read_position,scroll.forward,dedupe_key,
                    max_scrolls=budget.ceiling, scroll_limit_reached=budget.reached, stable_bottom_frames=args.max_stalls,
                    overlap_policy=(OverlapPolicy(max_backtracks=4, allow_connected_overshoot=True)
                                    if adaptive and not large_retail else OverlapPolicy()),
                    before_read=lambda:client.dismiss_modal(tab_id),on_progress=checkpoint_discovery,
                    on_items=capture_mounted if collect_options and not batch_mode else None,
                    scroll_back=scroll.back, reload_on_stall=reload_menu,
                    recovery_settle=lambda:pacing.pause('overlap_recovery'),
                    settle=lambda:pacing.pause('scroll'),browser_errors=(requests.RequestException,))
                break
            except ControlFailure as exc:
                if (pass_number or fresh_branch or not verified_route or expected_mode != 'pickup' or collect_options or batch_mode
                        or not getattr(args, 'include_unavailable_dayparts', False) or not pickup_reset_signal(exc)
                        or not header_id or header_id != rest_id_for_catalog or not last_scroll_state
                        or not (mode_context or {}).get('ui_verified') or mode_context.get('selected_mode') != 'pickup'):
                    raise
                # The interrupted pass already has its own incomplete observation.
                # Stop before accepting another card and preserve the reset evidence.
                pickup_reset = exc.reason
                reset_path = raw_dir / 'grubhub-pickup-reset.json'
                evidence = dict(run_id=run_id, store_id=header_id, trigger=pickup_reset,
                                address_changes=list(address_changes), previous=last_scroll_state,
                                detected=exc.diagnostics, before=diagnostics(client.evaluate(tab_id, ORDER_MODE_STATE_JS)))
                atomic_json(reset_path, evidence)
                mode_context = recover_pickup(recover_pickup_reset, exc)
                category_tabs, store_rating, observed = read_store_header(client, tab_id, header_id)
                if observed != header_id or not isinstance(category_tabs, list):
                    raise ControlFailure("Grubhub branch unverified after pickup reset",
                                         "grubhub_branch_mismatch", dict(restaurant_id=observed))
                pending_prices.clear()
                price_reads.clear()
                read_number = 0
                last_scroll_state = {}
                scroll = MenuScroll(client, tab_id)
                prefetched_full_catalog = prefetch_catalog('after_pickup_reset')
                if (not prefetched_full_catalog or not prefetched_full_catalog.get('available')
                        or prefetched_full_catalog.get('restaurant_id') != header_id
                        or not prefetched_full_catalog.get('items')):
                    raise ControlFailure("Grubhub pickup catalog unverified after reset",
                                         "pickup_selection_unverified", dict(restaurant_id=header_id))
                after = client.evaluate(tab_id, ORDER_MODE_STATE_JS)
                atomic_json(reset_path, dict(evidence, after=diagnostics(after)))
                if not pickup_matches_branch(after, header_id):
                    reason = ('grubhub_branch_mismatch' if after.get('restaurant_id') != header_id
                              else 'pickup_selection_unverified')
                    raise ControlFailure("Grubhub pickup changed during catalog refresh", reason, after)
                print("  Grubhub pickup and branch restored. Restarting menu from the top.", flush=True)
        if traversal.error is not None:raise traversal.error
        discovered_items=list(traversal.items)
        stop=traversal.progress['frames']
        bottom_stable=traversal.progress['stop_reason']=='bottom_stable'
        missing_tabs=missing_category_tabs(category_tabs, discovered_items)
        if missing_tabs:
            print(f"  warning: category tabs with no extracted items: {missing_tabs}",file=sys.stderr)

        # Supplement live DOM scroll with Grubhub's hideUnavailableMenuItems=false
        # full catalog so hidden dayparts (Lunch Specials, Breakfast, Tuesday Special,
        # Dinner Schedule) and closed-store / skipped-category menus are captured cleanly.
        full_catalog_verified = False
        full_catalog_closed_fallback = False
        full_catalog_added_items: list[dict[str, Any]] = []
        closed_empty_dom = not discovered_items and not category_tabs
        if (getattr(args, 'include_unavailable_dayparts', False) and rest_id_for_catalog
                and (bottom_stable or 'scroll_reload' not in traversal.progress)):
            fc = prefetched_full_catalog
            if not fc or not fc.get('available') or not fc.get('items'):
                fc = read_catalog('after_scroll')
            if not fc.get('available') or not fc.get('items'):
                print('  Grubhub full catalog missing: '+', '.join(
                    d['phase']+'='+d['result'] for d in catalog_diagnostics), flush=True)
            if fc.get('available') and fc.get('items'):
                full_catalog_verified = True
                if fc.get('url'):
                    client._grubhub_restaurant_api_url = fc['url']
                atomic_json(raw_dir / 'grubhub-full-catalog.json', {
                    'schema_version': 2,
                    'run_id': run_id,
                    'source_url': url,
                    'restaurant_id': fc['restaurant_id'],
                    'order_mode': expected_mode or 'delivery',
                    'observed_at': datetime.now(timezone.utc).isoformat(),
                    'categories': fc['categories'],
                    # Preserve the provider's placements before merging with
                    # scroll results. Equal section counts can hide substitutions.
                    'placements': [[item['category_name'], item['id']] for item in fc['items']],
                    'item_count': len(fc['items']),
                    'closed_store_fallback': bool(closed_empty_dom and allow_closed_preorder),
                })
                def _norm_cat(name: Any) -> str:
                    return " ".join(str(name or "").lower().split())

                if (getattr(args, 'revisit_categories', False) and not collect_options and not batch_mode
                        and verified_route and expected_mode == 'pickup' and bottom_stable and discovered_items
                        and header_id == rest_id_for_catalog == fc['restaurant_id']
                        and (mode_context or {}).get('ui_verified') is True
                        and (mode_context or {}).get('selected_mode') == 'pickup'):
                    def recovery_checkpoint(reports):
                        traversal.progress.update(category_recovery=reports, observed_item_count=len(discovered_items))
                        save_dom(discovered_items, traversal.progress)

                    allowance = category_budget(fc, discovered_items, budget.limit - traversal.progress['scrolls'],
                                                adaptive)
                    recovery = revisit(
                        client, tab_id, header_id, fc, discovered_items, read_items=read_items,
                        read_position=read_position, settle=lambda: pacing.pause('overlap_recovery'),
                        budget=allowance, checkpoint=recovery_checkpoint)
                    if recovery:
                        missing_tabs = missing_category_tabs(category_tabs, discovered_items)
                        discovery_evidence = record_discovery(
                            observation_state, raw_dir, discovered_items, category_tabs, not missing_tabs,
                            traversal=traversal.progress, started_at=discovery_started_at, timezone=args.timezone,
                            mode_context=mode_context, run_id=run_id + ':revisit')

                existing_pairs = {dedupe_key(it) for it in discovered_items}
                existing_ids = {str(it.get('id')) for it in discovered_items if it.get('id') is not None}
                popular_ids = {str(it['id']) for it in fc['items'] if it.get('id') and it.get('is_popular')}
                for it in discovered_items:
                    if str(it.get('id')) in popular_ids:
                        it['is_popular'] = True
                existing_cat_item_pairs = {
                    (_norm_cat(it.get('category_name') or it.get('category_id')), str(it.get('id')))
                    for it in discovered_items
                    if it.get('id') is not None
                }
                existing_cat_id_by_name: dict[str, str] = {}
                for it in discovered_items:
                    cname = _norm_cat(it.get('category_name'))
                    if cname and it.get('category_id') and cname not in existing_cat_id_by_name:
                        existing_cat_id_by_name[cname] = str(it['category_id'])
                for fc_item in fc['items']:
                    item_id = str(fc_item.get('id')) if fc_item.get('id') is not None else ''
                    cat_norm = _norm_cat(fc_item.get('category_name') or fc_item.get('category_id'))
                    pair = dedupe_key(fc_item)
                    if pair in existing_pairs or (item_id and (cat_norm, item_id) in existing_cat_item_pairs):
                        continue
                    item_copy = dict(fc_item)
                    item_copy.pop('distinct_delivery_cents', None)
                    if cat_norm in existing_cat_id_by_name:
                        item_copy['category_id'] = existing_cat_id_by_name[cat_norm]
                    if (closed_empty_dom
                            or item_id not in existing_ids
                            or fc_item.get('category_available') is False
                            or fc_item.get('available') is False):
                        item_copy['daypart_unavailable_now'] = True
                    discovered_items.append(item_copy)
                    full_catalog_added_items.append(item_copy)
                    existing_pairs.add(dedupe_key(item_copy))
                    if item_id:
                        existing_cat_item_pairs.add((cat_norm, item_id))
                if closed_empty_dom and allow_closed_preorder and discovered_items:
                    full_catalog_closed_fallback = True
                    bottom_stable = True
                    missing_tabs = []
                    print(f"  closed-store full-catalog fallback: recovered {len(discovered_items)} items across {len(fc['categories'])} categories")
                    fallback_mode_ctx = {**(mode_context or {}), 'full_catalog_closed_fallback': True} if isinstance(mode_context, dict) else mode_context
                    discovery_evidence = record_discovery(
                        observation_state, raw_dir, discovered_items, category_tabs, True,
                        traversal={**traversal.progress, 'stop_reason': 'closed_store_full_catalog'},
                        started_at=discovery_started_at, timezone=args.timezone,
                        mode_context=fallback_mode_ctx, run_id=f"{run_id}:full_catalog",
                    )
                    if batch_mode:
                        batch_state['last_run'].update(menu_complete=True, status='closed_store_full_catalog')
                        atomic_json(batch_path, batch_state)
                    if collect_options and not batch_mode:
                        capture_mounted(full_catalog_added_items)
                elif full_catalog_added_items:
                    missing_tabs = missing_category_tabs(category_tabs, discovered_items)
                    print(f"  full-catalog (hideUnavailableMenuItems=false): +{len(full_catalog_added_items)} items (missing_tabs now {len(missing_tabs)})")
                    if bottom_stable and not missing_tabs:
                        discovery_evidence = record_discovery(
                            observation_state, raw_dir, discovered_items, category_tabs, True,
                            traversal=traversal.progress, started_at=discovery_started_at,
                            timezone=args.timezone, mode_context=mode_context, run_id=f"{run_id}:full_catalog",
                        )
                        if batch_mode:
                            batch_state['last_run'].update(menu_complete=True, status=traversal.progress['stop_reason'])
                            atomic_json(batch_path, batch_state)
                    if collect_options and not batch_mode:
                        capture_mounted(full_catalog_added_items)

        if (not discovered_items and not category_tabs and bottom_stable and not collect_options
                and expected_mode == 'pickup' and verified_route and header_id
                and rest_id_for_catalog == header_id == last_scroll_state.get('restaurant_id')
                and (mode_context or {}).get('ui_verified') is True
                and mode_context.get('selected_mode') == 'pickup'):
            state = diagnostics(client.evaluate(tab_id, ORDER_MODE_STATE_JS))
            check_branch(state.get('restaurant_id'))
            check_mode(state, 'empty menu check')
            state['empty_after_scroll'] = True
            reason = empty_menu_reason(state)
            if reason:
                raise ControlFailure('Grubhub has no current pickup menu', reason, state)

        if (lookahead and verified_route and bottom_stable and discovered_items and not missing_tabs
                and rest_id_for_catalog and header_id == rest_id_for_catalog == last_scroll_state.get('restaurant_id')
                and (mode_context or {}).get('ui_verified') and mode_context.get('selected_mode') == 'pickup'
                and (last_scroll_state.get('selected_mode') or 'pickup').lower() == 'pickup'):
            from grubhub_pickup_lookahead import capture_open_pickup
            observation = capture_open_pickup(client, tab_id, rest_id_for_catalog)

        if batch_mode:
            discovered=list(discovered_items)
            discovery_complete=bool(discovered) and bottom_stable and not missing_tabs
            batch_state['complete']=False
            batch_state['last_run']={'run_id':run_id,'menu_complete':discovery_complete,
                'new_successful':0,'option_items_attempted':0}
            atomic_json(batch_path,batch_state)
            if discovery_complete:
                batch_rng=random.Random(getattr(args,'random_seed',None))
                active=select_batch(batch_state,url,discovered,option_entries,mean,batch_rng,
                    target_fraction=target_fraction,max_per_section=max_per_section,overlap_rate=overlap_rate)
                revisits=active.pop('revisit_selected',[])
                batch_state['harvest']={'selection':batch_progress(batch_state,url,discovered,option_entries)}
                atomic_json(batch_path,batch_state)  # immutable queue exists before the first request
                work_queue=[(selected, False) for selected in active['selected']] + [(selected, True) for selected in revisits]
                if revisits:
                    batch_rng.shuffle(work_queue)
                # Ensure a currently visible DOM card runs first to seed the native
                # menu_items request template before any daypart-hidden item fetches.
                work_queue.sort(key=lambda pair: bool(pair[0]['item'].get('daypart_unavailable_now')))
                for selected, is_revisit in work_queue:
                    key,item=selected['key'],selected['item']
                    if key in active['deferred_keys'] or (not is_revisit and complete_capture(option_entries.get(key,{}))):
                        continue
                    if option_limit and option_attempts>=option_limit:break
                    option_attempts+=1
                    prior_entry=dict(option_entries[key]) if (is_revisit and key in option_entries) else None
                    outcome=capture_item(key,item)
                    if is_revisit and prior_entry is not None and not complete_capture(outcome):
                        option_entries[key]=prior_entry
                        write_checkpoint(checkpoint_path,url,option_entries)
                    print(f"    batch {active['batch_id']} options {item['id']}{' [revisit]' if is_revisit else ''}: {outcome['status']}")
            summary=batch_progress(batch_state,url,discovered,option_entries)
            batch_state['harvest']={'selection':summary}
            batch_state['complete']=discovery_complete and summary['options_complete']
            atomic_json(batch_path,batch_state)

    except ControlFailure as exc:
        keep_failure(exc.reason, exc.diagnostics)
        if batch_mode:
            status = 'order_controls_timeout' if isinstance(exc, OrderControlsTimeout) else exc.reason
            if isinstance(exc, PickupUnavailable) and (
                    expected_mode != 'pickup' or not restaurant_identity(url)
                    or restaurant_identity(client.evaluate(tab_id, 'location.href')) != restaurant_identity(url)):
                status = 'grubhub_branch_mismatch'
            batch_state['last_run'].update(status=status, diagnostics=exc.diagnostics)
            atomic_json(batch_path,batch_state)
        raise
    except requests.HTTPError as exc:
        if (exc.response is not None and exc.response.status_code == 502
                and (exc.response.url or '').endswith('/scroll')):
            keep_failure("browser_scroll_bad_gateway", {})
        raise
    except RuntimeError as exc:
        if str(exc).startswith('Scheduling popup did not close'):
            keep_failure("grubhub_schedule_blocked", {})
        raise
    finally:
        if tab_id is not None:
            client.close_tab(tab_id)
        client.close_session()

    raw_items = list(discovered_items)
    raw_path = raw_dir / "grubhub-scroll-extracted-menu-raw.json"
    menu_complete = bool(raw_items) and bottom_stable and not missing_tabs
    if not menu_complete:
        raw_path=raw_dir/f"grubhub-candidate-{run_id}-raw.json"
    unique_option_keys = {capture_key(url,item) for item in raw_items}
    option_successes = sum(complete_capture(option_entries.get(key,{})) for key in unique_option_keys)
    options_complete = collect_options and bool(unique_option_keys) and option_successes == len(unique_option_keys)
    option_methods = sorted({option_entries.get(key,{}).get("method","unknown") for key in unique_option_keys}) if collect_options else []
    option_scope = "all_returned_configurations" if options_complete else "mixed_or_partial" if collect_options else None
    complete = menu_complete and (options_complete or not collect_options)
    for item in raw_items:
        if collect_options:
            item['option_capture'] = option_entries.get(capture_key(url,item),{'status':'pending'})
    capture = {"complete":complete,"stop_reason":"closed_store_full_catalog" if full_catalog_closed_fallback else ("max_scrolls" if traversal.progress["stop_reason"]=="scroll_limit_reached" else traversal.progress["stop_reason"]),"traversal":traversal.progress, "missing_categories":missing_tabs,"item_count":len(raw_items),"scroll_stops":stop,"menu_complete":menu_complete,"options_captured":collect_options,"options_complete":options_complete,"options_scope":option_scope,"option_capture_methods":option_methods,"conditional_options_captured":bool(options_complete),"conditional_choices_explored":False,"option_items_attempted_this_run":option_attempts,"option_items_pending":len(unique_option_keys)-option_successes if collect_options else None,"backend":"official-camoufox","run_id":run_id,"order_mode":expected_mode,"order_mode_verified":bool(expected_mode and options_complete),"incremental_batch":batch_mode,"closed_store_preorder":bool((mode_context or {}).get("closed_store_preorder")),"full_catalog_closed_fallback":full_catalog_closed_fallback}
    if observation is not None:
        capture["pickup_observation"] = observation
    if delivery_catalog:
        capture['delivery_only_evidence'] = proof
    capture['overlap_review_required']=traversal.progress['overlap_review_required']
    if adaptive:
        capture['scroll_budget'] = dict(initial=args.max_scrolls, limit=budget.limit,
                                        ceiling=budget.ceiling, retail=bool(large_retail))
    conflicts = [dict(section=section, item_id=item_id, observations=prices)
                 for (section, item_id), prices in price_reads.items() if len(prices) > 1]
    if conflicts:
        if full_catalog_verified and fc.get('restaurant_id') == header_id:
            for conflict in conflicts:
                conflict['catalog_pickup_prices'] = sorted({
                    i['price'] for i in fc['items'] if i.get('explicit_pickup_price')
                    and i['id'] == conflict['item_id'] and label(i.get('category_name')) == conflict['section']})
        capture['price_observations'] = conflicts
    if catalog_diagnostics:
        capture['catalog_reads'] = catalog_diagnostics
    if not collect_options:
        # order_mode_verified is reserved for item API evidence. A card-only
        # visit can still prove the branch and the selected native pickup mode.
        capture['inventory_context'] = {
            **(mode_context if isinstance(mode_context, dict) else {}),
            **({'pickup_reset': pickup_reset} if pickup_reset else {}),
            **(dict(branch_recovery="fresh_session", redirected_from=fresh_branch,
                    public_pin_applied=True) if fresh_branch else {}),
            'proxy_egress_verified': verified_route,
            'header_restaurant_id': header_id,
            'final_restaurant_id': last_scroll_state.get('restaurant_id'),
            'final_selected_mode': last_scroll_state.get('selected_mode'),
        }
    capture['observation']=discovery_evidence['observation']
    badges = item_badges(raw_items, discovery_started_at)
    atomic_json(raw_path,{"items":raw_items,"category_tabs":category_tabs,"capture":capture,
                          "restaurant":store_rating})

    sections: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        section_key = item.get("category_id") or item.get("category_name") or "unknown"
        section = sections.setdefault(
            section_key,
            {"name": item.get("category_name") or section_key, "platform_section_id": item.get("category_id") or section_key, "items": []},
        )
        output_item = {
                "platform_item_id": clean(item.get("id")),
                "name": clean(item.get("name")),
                "description": clean(item.get("description")),
                "price_text": clean(item.get("price")),
                "raw_text": clean(item.get("button_text")),
                "source_category_id": clean(item.get("category_id") or item.get("category_name")),
                **{k: item[k] for k in ('daypart_unavailable_now', 'category_available', 'available') if k in item},
                **badges.get(str(item.get('id')), {}),
            }
        outcome = item.get('option_capture')
        if outcome:
            output_item['options_capture_status'] = outcome['status']
            if outcome['status'] in ('captured','confirmed_optionless'):
                output_item['options'] = outcome['option_groups']
                output_item['options_scope'] = outcome['scope']
                output_item['options_tree_complete'] = outcome.get('option_tree_complete',False)
                output_item['options_capture_method'] = outcome.get('method','unknown')
                if outcome.get('request_context'):
                    output_item['options_request_context'] = outcome['request_context']
                if outcome.get('item_pricing') is not None:
                    output_item['options_item_pricing'] = outcome['item_pricing']
                if outcome.get('fallback_reason'):
                    output_item['options_fallback_reason'] = outcome['fallback_reason']
                if outcome.get('capture_limitations'):
                    output_item['options_capture_limitations'] = outcome['capture_limitations']
            elif outcome.get('error'):
                output_item['options_capture_error'] = outcome['error']
        section['items'].append(output_item)

    raw_artifacts = [artifact_name(raw_path), artifact_name(history_path(raw_dir)),
                     artifact_name(Path(discovery_evidence['path']))]
    if collect_options and checkpoint_path.exists():
        raw_artifacts.append(artifact_name(checkpoint_path))
    for key in unique_option_keys:
        artifact = option_entries.get(key,{}).get('raw_artifact')
        if artifact:
            path = Path(artifact['path'])
            try:
                name = str(path.relative_to(ROOT))
            except ValueError:
                name = str(path)
            if name not in raw_artifacts:
                raw_artifacts.append(name)

    if batch_mode:
        raw_artifacts.append(artifact_name(batch_path))
        capture["active_batch_id"]=(batch_state.get("active_batch") or {}).get("batch_id")

    output = {
        "source": "grubhub",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "restaurant": {
            "name": args.restaurant_name,
            "slug": args.restaurant_slug,
            "platform_name": args.restaurant_name,
            "url": url,
            "address": args.address or "",
            "platform_restaurant_id": rest_id_for_catalog,
            **store_rating,
        },
        "menu": {"sections": list(sections.values())},
        "raw_artifacts": raw_artifacts,
        "extraction_notes": {"method": "Grubhub scroll extraction (scripted, no LLM)", "canonicalized": False, **capture},
    }

    out_path = out_dir / "menus" / f"grubhub-menu-{args.restaurant_slug}.json"
    if not menu_complete:
        out_path=raw_dir/f"grubhub-candidate-{run_id}-menu.json"
        atomic_json(out_path,output)
    elif complete:
        explicit_sid = getattr(args, "daypart_slice_id", None)
        explicit_kind = getattr(args, "daypart_slice_kind", None)
        explicit_label = getattr(args, "daypart_slice_label", None)
        if explicit_sid:
            slice_id = explicit_sid
            slice_kind = explicit_kind or "window"
            slice_label = explicit_label or explicit_sid
        elif full_catalog_verified:
            slice_id = "full_catalog"
            slice_kind = "full_catalog"
            slice_label = explicit_label or "Full Catalog (All Dayparts)"
        else:
            slice_id, slice_kind, slice_label = infer_live_window_slice(
                output["captured_at"], timezone_name=getattr(args, "timezone", "America/Detroit")
            )
            if explicit_label:
                slice_label = explicit_label
        rest_id = restaurant_identity(url) or args.restaurant_slug
        publish_merged_slice(
            out_path,
            scope={"provider": "grubhub", "restaurant_id": str(rest_id), "order_mode": expected_mode or "delivery"},
            slice_id=slice_id,
            kind=slice_kind,
            label=slice_label,
            document=output,
            observed_at=output["captured_at"],
            complete=True,
            slices_dir=raw_dir / "daypart-slices",
            writer=atomic_json,
        )
    else:
        atomic_json(out_path,output)

    item_count = sum(len(s["items"]) for s in output["menu"]["sections"])
    print(f"Wrote {artifact_name(out_path)} — {len(output['menu']['sections'])} sections, {item_count} items")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--restaurant-slug", required=True)
    parser.add_argument("--restaurant-name", required=True)
    parser.add_argument("--address", default="")
    parser.add_argument('--output-dir',type=Path,help='Restaurant base directory; pickup captures use its pickup/ subdirectory')
    parser.add_argument('--order-mode',choices=('delivery','pickup'),default='delivery',help='Select and verify the actual page and API order mode')
    parser.add_argument('--incremental-mean-per-section',type=float,help='Persist a Poisson-sampled detail queue after full discovery')
    parser.add_argument('--incremental-target-fraction',type=float,default=None,help='Persist a proportional fractional detail queue in (0, 1] after full discovery')
    parser.add_argument('--incremental-max-per-section',type=int,default=None,help='Optional per-section cap on sampled items in incremental batches')
    parser.add_argument('--incremental-overlap-rate',type=float,default=0.0,help='Optional fraction in [0, 1] of batch size to revisit from already-captured items on run 2+')
    parser.add_argument('--random-seed',type=int)
    parser.add_argument('--pacing',choices=('human','fast'),default='human')
    parser.add_argument('--daypart-slice-id',default=None,help='Optional explicit daypart slice ID')
    parser.add_argument('--daypart-slice-kind',choices=('menu','window','full_catalog','live'),default=None)
    parser.add_argument('--daypart-slice-label',default=None,help='Optional human label for this daypart slice')
    parser.add_argument('--include-unavailable-dayparts',action=argparse.BooleanOptionalAction,default=True,
                        help='Supplement live scroll with hideUnavailableMenuItems=false full-catalog items (default: on)')
    parser.add_argument('--allow-closed-preorder',action=argparse.BooleanOptionalAction,default=True,
                        help='Apply Grubhub preorder scheduling and allow full-catalog fallback when the store is closed (default: on)')
    parser.add_argument('--run-id',help=argparse.SUPPRESS)
    parser.add_argument('--revisit-categories', action='store_true',
                        help='Revisit categories with missing available pickup cards after a shallow scroll')
    parser.add_argument("--url", default="", help="Grubhub restaurant URL. Falls back to sources.json if omitted.")
    parser.add_argument("--sources-file", type=Path, default=None)
    parser.add_argument("--latitude", type=float, default=None)
    parser.add_argument("--longitude", type=float, default=None)
    parser.add_argument("--timezone", default="America/Detroit")
    parser.add_argument("--server", default="http://localhost:9377")
    parser.add_argument("--user", default="", help="Camoufox REST profile id (default: grubhub-<slug>)")
    parser.add_argument("--max-stalls", type=int, default=3, help="Consecutive unchanged bottom confirmations with stable page geometry")
    limits = parser.add_mutually_exclusive_group()
    limits.add_argument("--max-scrolls", type=int, default=60, help="Native wheel action budget; includes a final observation afterward")
    limits.add_argument("--adaptive-inventory", action="store_true",
                        help="Extend long pickup traversals and budget expanded categories separately")
    parser.add_argument('--no-options',action='store_true',help='Inventory cards only; mark options as not captured')
    parser.add_argument('--allow-delivery-catalog', action='store_true',
                        help='Keep a separate verified delivery catalog for delivery-only locations')
    parser.add_argument('--lookahead', action='store_true',
                        help='Read future pickup dates in the existing verified inventory tab')
    parser.add_argument('--max-option-items',type=int,default=0,help='Capture options for at most this many items this run (0 = unlimited)')
    parser.add_argument('--no-resume',action='store_true',help='Ignore prior successful option checkpoints')
    args = parser.parse_args()
    if args.incremental_mean_per_section is not None and args.incremental_target_fraction is not None:
        parser.error('Choose either --incremental-mean-per-section or --incremental-target-fraction')
    if args.incremental_mean_per_section is not None and (not math.isfinite(args.incremental_mean_per_section) or args.incremental_mean_per_section<=0 or args.no_options or args.no_resume):
        parser.error('Incremental batches require a positive finite mean, options enabled, and resumption enabled')
    if args.incremental_target_fraction is not None and (not math.isfinite(args.incremental_target_fraction) or not (0<args.incremental_target_fraction<=1.0) or args.no_options or args.no_resume):
        parser.error('Incremental target fraction must be in (0, 1] with options and resumption enabled')
    if args.incremental_max_per_section is not None and args.incremental_max_per_section<1:
        parser.error('--incremental-max-per-section must be a positive integer')
    if not math.isfinite(args.incremental_overlap_rate) or not (0.0<=args.incremental_overlap_rate<=1.0):
        parser.error('--incremental-overlap-rate must be in [0, 1]')
    if args.max_option_items<0:
        parser.error("--max-option-items cannot be negative")
    if args.max_stalls<1 or args.max_scrolls<1:
        parser.error("scroll and stall limits must be positive")
    try:
        scrape(args)
    except (CheckpointError, CaptureLockedError, PickupUnavailable) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    run_capture_cli(main)
