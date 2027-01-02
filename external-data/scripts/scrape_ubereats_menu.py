#!/usr/bin/env python3
"""Capture Uber Eats menu JSON-LD and DOM ratings through official Camoufox REST.

Start `camoufox-rest --headful` for a visible browser, or `camoufox-rest`
for headless. The backend must identify itself as `official-camoufox`.
The service supplies native humanized clicks and paced wheel scrolling.

The two raw outputs retain the {"result": [...]} format consumed by
parse_ubereats_jsonld.py. Legacy JSON-LD remains a reference; mode-verified structured inventory
and complete returned modifier trees are written to a separate menu file.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import math
import copy
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from camoufox_rest_client import BrowserProfileError, CamoufoxRestClient, run_capture_cli
from menu_capture_storage import atomic_write
from menu_options_storage import compact_ubereats_menu
from menu_ratings import stamp_feedback, uber_restaurant_rating
from menu_daypart_merge import infer_live_window_slice, ledger_path, publish_merged_slice, read_ledger
from menu_daypart_policy import assess_ubereats_dayparting, ubereats_missing_menu_windows
from urllib.parse import parse_qs, urlsplit
from menu_browser_interactions import BlockerStillPresent, dismiss_blockers, poll_until, InteractionError, MenuScroll
from menu_capture_control import Pacing, run_capture
from ubereats_capture_control import capture_attempt, describe_attempt, recover_detail_context
from menu_virtualized_discovery import discover, Observation, Viewport, StopDiscovery
import ubereats_capture as capture
import ubereats_harvest_state as checkpoints
import ubereats_observation_history as observations
from ubereats_menu_navigation import menu_coverage, reconcile_inventory, traverse_menus
from scrape_network_policy import require_capture_proxy

JSONLD_JS = r"""
JSON.stringify(Array.from(document.querySelectorAll('script[type="application/ld+json"]')).map(s => s.textContent))
""".strip()

EXTRACT_RATINGS_JS = r"""
(function() {
  // A featured item's card shows up twice in the page - once inside the
  // carousel, once again in its real category section further down - and
  // both physical cards share the same "store-item-<uuid>" testid, since
  // it's the same underlying item. This deliberately emits one entry per
  // physical card, duplicates included. Preserve IDs so parser joins and
  // carousel merges do not collapse different items with the same name.
  const cards = Array.from(document.querySelectorAll('[data-testid^="store-item-"]'));
  return JSON.stringify(cards.map(function(card) {
    // Featured-carousel cards (vertical, image on top) and regular list
    // cards (horizontal, image on the right) use different DOM structure
    // entirely - only the "rich-text" testid is common to both, so scan
    // all of them in DOM order rather than relying on a shared container.
    const richTextSpans = Array.from(card.querySelectorAll('[data-testid="rich-text"]'));
    const name = richTextSpans.length ? richTextSpans[0].textContent.trim() : null;
    const testid = card.getAttribute('data-testid');
    const section = card.closest('[data-testid="store-catalog-section-vertical-grid"],li[data-testid="store-desktop-catalog-section-carousel"]');
    const sectionName = section?.querySelector('h2,h3,h4')?.textContent.trim() || null;

    let price = null;
    let likePercent = null;
    let likeReviewCount = null;
    let likeCountText = null;
    for (const span of richTextSpans.slice(1)) {
      const text = span.textContent.trim();
      const priceMatch = text.match(/^\$([\d.,]+)/);
      if (priceMatch) price = priceMatch[1];
      const ratingMatch = text.match(/\b(100|[1-9]?\d)%\s*\((\d{1,3}(?:,\d{3})+|\d+)(\+?)\)/);
      if (ratingMatch) {
        likePercent = parseInt(ratingMatch[1], 10);
        likeCountText = ratingMatch[2] + ratingMatch[3];
        likeReviewCount = Number(ratingMatch[2].replace(/,/g, ''));
      }
    }

    let featuredRank = null;
    let isPopular = false;
    const leafDivs = Array.from(card.querySelectorAll('div')).filter(function(d) { return d.children.length === 0; });
    for (const div of leafDivs) {
      const text = div.textContent.trim();
      const rankMatch = text.match(/^#(\d+)\s+most liked$/i);
      if (rankMatch) featuredRank = parseInt(rankMatch[1], 10);
      if (text === 'Popular') isPopular = true;
    }
    const r=card.getBoundingClientRect();
    return {
      in_viewport:r.width>0&&r.height>0&&r.bottom>0&&r.top<innerHeight&&r.right>0&&r.left<innerWidth&&getComputedStyle(card).visibility!=='hidden',
      item_id: testid.slice('store-item-'.length),
      card_testid: testid,
      section_name: sectionName,
      name: name,
      in_featured_carousel: !!card.closest('li[data-testid="store-desktop-catalog-section-carousel"]'),
      price: price,
      featured_rank: featuredRank,
      like_percent: likePercent,
      like_review_count: likeReviewCount,
      like_review_count_text: likeCountText,
      is_popular: isPopular,
    };
  }).filter(function(entry) { return entry.name; }));
})()
""".strip()


SCROLL_STATE_JS = """({y:window.scrollY,height:window.innerHeight,
 total:Math.max(document.documentElement.scrollHeight,document.body?.scrollHeight||0),
 page_down_safe:!!document.body &&
   [document.body,document.documentElement].every(e=>!['hidden','clip'].includes(getComputedStyle(e).overflowY)) &&
   !document.activeElement?.closest('input,textarea,select,[contenteditable],[role="textbox"],iframe') &&
   ![...document.querySelectorAll('dialog[open],[role="dialog"],[aria-modal="true"]')].some(e=>e.getClientRects().length),
 count:document.querySelectorAll('[data-testid^="store-item-"]').length})"""

# Item reads use the API, so an existing item quick-view belongs to someone
# else. Recognize it before considering any Close control as a blocker.
MODAL_STATE_JS = r'''(() => {
 const mod=new URL(location.href).searchParams.get('mod');
 const quickView=mod==='quickView';
 const itemOpen=[...document.querySelectorAll('[data-testid="add-to-cart-button"]')].some(e=>e.getClientRects().length);
 if(quickView||itemOpen)return {item_dialog:true};
 const buttons=[...document.querySelectorAll('button,[role="button"]')];
 for(let index=0;index<buttons.length;index++){
   const e=buttons[index];
   if(!/^close$/i.test((e.getAttribute('aria-label')||e.innerText||'').trim()))continue;
   const root=e.closest('[role="dialog"],[aria-modal="true"],[data-baseweb="modal"]');
   if(!root&&e.getAttribute('data-testid')!=='baseui-modal-close')continue;
   const r=e.getBoundingClientRect();
   if(!r.width||!r.height)continue;
   const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
   if(hit!==e&&!e.contains(hit))continue;
   const heading=root?.querySelector('h1,h2,h3')?.textContent.trim();
   return {kind:'Uber Eats Close dialog'+(heading?': '+heading.slice(0,120):''),
     selector:':is(button,[role="button"]) >> nth='+index};
 }
 if(mod==='merchantUnavailable'){
   for(let index=0;index<buttons.length;index++){
     const e=buttons[index];
     if(!/^(?:view|browse)\s+menu$/i.test((e.innerText||'').trim()))continue;
     const root=e.closest('[role="dialog"],[aria-modal="true"],[data-baseweb="modal"]');
     if(!root)continue;
     const r=e.getBoundingClientRect();
     if(!r.width||!r.height)continue;
     const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
     if(hit!==e&&!e.contains(hit))continue;
     return {kind:'Uber Eats merchantUnavailable view menu',
       selector:':is(button,[role="button"]) >> nth='+index};
   }
 }
 return null;
})()'''


COOKIE_ACK_SELECTOR = 'button[data-tracking-name="cookie-preferences-sloo-opt-in"]'
COOKIE_OPT_OUT_SELECTOR = 'button[data-tracking-name="cookie-preferences-sloo-opt-out"]'
COOKIE_NOTICE_STATE_JS = r'''(() => {
 const optOut=document.querySelector('button[data-tracking-name="cookie-preferences-sloo-opt-out"]');
 const ack=document.querySelector('button[data-tracking-name="cookie-preferences-sloo-opt-in"]');
 const visible=el=>!!el?.getClientRects().length;
 if(!visible(optOut)&&!visible(ack))return {present:false};
 // Prefer declining optional cookies. Never switch to opt-in if Opt out is obscured.
 const button=optOut||ack;
 if(!visible(button)||(!optOut && !/^got it$/i.test(button.innerText.trim())))
   return {present:true,actionable:false};
 const r=button.getBoundingClientRect();
 const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
 const state={present:true,opt_out:!!optOut,actionable:!button.disabled&&!!hit&&(hit===button||button.contains(hit))};
 // Geometry is diagnostic only. Dismiss the panel even if Pickup is unobstructed.
 const panel=button.closest('#privacy-cookie-banners-root');
 if(!panel || !panel.querySelector('button[data-tracking-name="cookie-preferences-sloo-opt-out"]') ||
    panel.closest('[aria-modal="true"],dialog[open]') || getComputedStyle(panel).position!=='fixed')
   return state;
 const controls=document.querySelectorAll('[data-testid^="modality-option-"],button#menu-switcher,'+
   '#store-desktop-vertical-menu-nav :is(button,[role="button"])');
 for(const target of controls){
   if(target.getAttribute('aria-checked')==='true' || target.closest(':disabled,[disabled],[aria-disabled="true"],[inert]'))continue;
   const box=target.getBoundingClientRect();
   const x=box.left+box.width/2,y=box.top+box.height/2;
   if(!box.width||!box.height||x<0||x>=innerWidth||y<0||y>=innerHeight)continue;
   const top=document.elementFromPoint(x,y);
   if(!top)return {present:true,actionable:false};
   if(panel.contains(top))return state;
 }
 return {...state,passive:true};
})()'''


def dismiss_cookie_notice(client: CamoufoxRestClient, tab_id: str) -> bool:
    """Acknowledge the observed cookie notice once, using native humanized input."""
    return bool(dismiss_blockers(client,tab_id,lambda: _cookie_blocker(client,tab_id),
        max_actions=1,timeout_s=5,poll_s=.25,before_click=_require_actionable_blocker))


def _cookie_blocker(client,tab_id):
    state=client.evaluate(tab_id,COOKIE_NOTICE_STATE_JS)
    if not isinstance(state,dict) or not isinstance(state.get('present'),bool):
        raise InteractionError('Cannot inspect Uber Eats cookie notice')
    if state['present'] and not isinstance(state.get('actionable'),bool):
        raise InteractionError('Cannot inspect Uber Eats cookie control')
    watch=getattr(client,'watch',None)
    if watch is not None:
        if not state['present']:
            notice='absent'
        elif not state['actionable']:
            notice='obscured'
        else:
            notice='passive' if state.get('passive') is True else 'blocking'
        watch.observe_cookie_notice(notice)
    if not state['present']:
        return None
    selector=COOKIE_OPT_OUT_SELECTOR if state.get('opt_out') else COOKIE_ACK_SELECTOR
    passive = state.get('passive') is True and state['actionable'] and selector == COOKIE_OPT_OUT_SELECTOR
    return {'kind':'Uber Eats cookie acknowledgement','selector':selector,
            'actionable':state['actionable'],'no_conflict_retry':True,
            'passive_opt_out':passive, 'click_timeout_ms':12000 if passive else 6000}


def _require_actionable_blocker(state):
    if state.get('actionable') is False:
        raise InteractionError('Uber Eats cookie notice is obscured; refusing to click behind another surface')


def close_known_modals(client: CamoufoxRestClient, tab_id: str) -> None:
    """Dismiss recognized non-item modals and any visible known cookie notice."""
    cookie_clicked=False
    passive_attempt=False

    def before_click(state):
        nonlocal cookie_clicked, passive_attempt
        passive_attempt = state.get("passive_opt_out") is True
        _require_actionable_blocker(state)
        if state['selector'] in (COOKIE_ACK_SELECTOR,COOKIE_OPT_OUT_SELECTOR):
            if cookie_clicked:
                raise InteractionError('Uber Eats cookie notice reappeared after acknowledgement')
            cookie_clicked=True

    def probe():
        modal=client.evaluate(tab_id,MODAL_STATE_JS)
        if isinstance(modal,dict) and modal.get('item_dialog'):
            raise InteractionError('Uber Eats item dialog already open; refusing to close an unowned dialog')
        if modal is not None:
            if not isinstance(modal,dict):raise InteractionError('Cannot inspect Uber Eats modal')
            return modal
        cookie = _cookie_blocker(client, tab_id)
        if getattr(client, "_deferred_cookie_tab", None) == tab_id:
            if cookie is None:
                client._deferred_cookie_tab = None
            elif cookie["passive_opt_out"]:
                return None
            else:
                raise InteractionError("Uber Eats cookie notice became blocking after opt-out timeout")
        return cookie

    try:
        dismiss_blockers(client,tab_id,probe,max_actions=3,timeout_s=5,poll_s=.2,
                         before_click=before_click)
    except (requests.HTTPError, requests.Timeout, BlockerStillPresent) as exc:
        if not passive_attempt:
            raise
        if isinstance(exc, BlockerStillPresent):
            reason = "notice_persisted"
        else:
            if (not exc.request or not urlsplit(exc.request.url).path.endswith(f"/tabs/{tab_id}/click")
                    or isinstance(exc, requests.HTTPError) and getattr(exc.response, "status_code", None) != 504):
                raise
            reason = "click_504" if isinstance(exc, requests.HTTPError) else "click_timeout"
        # An indeterminate outcome never authorizes a second consent click.
        # Check again on every read in case the panel starts covering pickup.
        remaining = probe()
        if remaining is not None:
            if not remaining.get("passive_opt_out"):
                raise
            client._deferred_cookie_tab = tab_id
        outcome = "deferred" if remaining else "absent"
        client._cookie_recovery = {"reason": reason, "notice": outcome}
        print(f"Uber Eats cookie opt-out: {reason}, notice {outcome}.", flush=True)


def card_discovery_key(card):
    return card['item_id'],card.get('section_name'),bool(card.get('in_featured_carousel'))


def merge_card_observation(previous,current):
    """Retain available ratings across sparse rerenders; preserve zero/false."""
    merged = {**previous, **{key:value for key,value in current.items() if value is not None}}
    if previous.get('is_popular') and not merged.get('is_popular'):
        # Keep the latest DOM state and the positive sighting during this visit.
        merged['popular_seen'] = True
    return merged


def scroll_until_stable(client: CamoufoxRestClient, tab_id: str, max_passes: int = 80,
                        on_frame=None, *, on_progress=None, reload_on_stall=None) -> dict:
    """Adapt shared traversal to Uber Eats cards, retaining the legacy summary.

    Returned items include every observed category/carousel occurrence. The
    caller still checks coverage against the verified structured inventory.
    ``on_frame`` remains an optional compatibility hook, not an accumulator.
    """
    last_position={}
    scroll = MenuScroll(client, tab_id)

    def restart():
        if not reload_on_stall():
            return False
        scroll.reset()
        return True

    def read_items():
        result=poll_until(lambda:client.evaluate(tab_id,EXTRACT_RATINGS_JS),
            ready=lambda value:isinstance(value,list) and all(isinstance(card,dict) and card.get('item_id') for card in value),
            timeout_s=2,poll_s=.3,max_attempts=3)
        if not result.ready:raise StopDiscovery('item_extraction_invalid')
        visible={str(card['item_id']) for card in result.value if card.get('in_viewport',True)}
        items=[{k:v for k,v in card.items() if k!='in_viewport'} for card in result.value]
        return Observation(items,{'mounted_items':len(items),'scroll_input':scroll.last_input},visible)

    def valid_position(value):
        if not isinstance(value,dict):return False
        try:Viewport(value.get('y'),value.get('height'),value.get('total'))
        except ValueError:return False
        return True

    def read_position():
        nonlocal last_position
        result=poll_until(lambda:client.evaluate(tab_id,SCROLL_STATE_JS),ready=valid_position,
                          timeout_s=2,poll_s=.3,max_attempts=3)
        if not result.ready:raise StopDiscovery('scroll_state_invalid')
        last_position=result.value
        vp = Viewport(last_position['y'],last_position['height'],last_position['total'])
        scroll.observe(vp.y, allow_page_down=last_position.get('page_down_safe') is True
                       and vp.y + vp.height < vp.total - 5)
        return vp

    pacing=Pacing({'discovery_scroll':(.6,1.15),'overlap_recovery':(1.6,2.6)})
    result=discover(read_items,read_position,scroll.forward,card_discovery_key,
        merge=merge_card_observation,max_scrolls=max_passes,stable_bottom_frames=2,stationary_frames=3,
        bottom_tolerance=5,before_read=lambda:close_known_modals(client,tab_id),
        on_items=(lambda items:on_frame()) if on_frame else None,on_progress=on_progress,
        scroll_back=scroll.back, reload_on_stall=restart if reload_on_stall else None,
        recovery_settle=lambda:pacing.pause('overlap_recovery'),
        settle=lambda:pacing.pause('discovery_scroll'),browser_errors=(requests.RequestException,))
    if result.error is not None:raise result.error
    reason=result.progress['stop_reason']
    if reason!='bottom_stable':
        messages={'scroll_stalled':'Native wheel did not move the document; a dialog or carousel may be consuming input',
                  'scroll_limit_reached':'Uber Eats scroll limit reached before a stable bottom',
                  'item_extraction_invalid':'Cannot extract Uber Eats item cards with stable IDs',
                  'scroll_state_invalid':'Cannot inspect Uber Eats scroll position'}
        raise RuntimeError(messages.get(reason,'Uber Eats discovery stopped: '+reason))
    return {**last_position,'scrolls':result.progress['scrolls'],'stop_reason':'stable_bottom',
            'items':result.items,'progress':result.progress,
            'overlap_gaps':result.progress['overlap_gaps'],
            'overlap_review_required':result.progress['overlap_review_required']}


def save_evidence(client, tab_id, directory, notes):
    failures = []
    try:
        notes['page'] = client.evaluate(tab_id, '({url:location.href,title:document.title})')
        text = client.evaluate(tab_id, 'document.body.innerText')
        atomic_write(directory / 'page.txt', (text or '').encode('utf-8'))
    except Exception as exc:
        failures.append(type(exc).__name__ + ': page text')
    try:
        atomic_write(directory / 'page.png', client.screenshot(tab_id))
    except Exception as exc:
        failures.append(type(exc).__name__ + ': screenshot')
    notes['evidence_errors'] = failures
    capture.save_json(directory / 'notes.json', notes)


def scrape(args: argparse.Namespace) -> None:
    mode = getattr(args, 'order_mode', None)
    if mode not in ('pickup', 'delivery'):
        raise ValueError('--order-mode pickup or delivery is required')
    if getattr(args, 'allow_delivery_catalog', False) and (mode != 'pickup' or not args.no_options):
        raise ValueError('Delivery catalog fallback requires a shallow pickup visit')
    if args.max_scrolls < 1 or getattr(args, 'max_option_items', 0) < 0:
        raise ValueError('Invalid scroll or option-item limit')
    mean = getattr(args, 'incremental_mean_per_section', None)
    target_fraction = getattr(args, 'incremental_target_fraction', None)
    max_per_section = getattr(args, 'incremental_max_per_section', None)
    overlap_rate = getattr(args, 'incremental_overlap_rate', 0.0) or 0.0
    if mean is not None and target_fraction is not None:
        raise ValueError('Choose either --incremental-mean-per-section or --incremental-target-fraction')
    if mean is not None and (not math.isfinite(mean) or mean <= 0):
        raise ValueError('--incremental-mean-per-section must be positive and finite')
    if target_fraction is not None and (not math.isfinite(target_fraction) or not (0 < target_fraction <= 1.0)):
        raise ValueError('--incremental-target-fraction must be in (0, 1]')
    if max_per_section is not None and max_per_section < 1:
        raise ValueError('--incremental-max-per-section must be a positive integer')
    if not math.isfinite(overlap_rate) or not (0.0 <= overlap_rate <= 1.0):
        raise ValueError('--incremental-overlap-rate must be in [0, 1]')
    if (mean is not None or target_fraction is not None) and (getattr(args, 'no_options', False) or getattr(args, 'no_resume', False)):
        raise ValueError('Incremental capture requires options and checkpoint resumption')
    client = CamoufoxRestClient(args.server, args.user)
    require_capture_proxy(client.proxy, "Uber Eats full capture")
    lock_path = capture.mode_path(args.jsonld_output, mode).parent / 'ubereats-capture.lock'
    with checkpoints.capture_lock(lock_path):
        return _scrape_locked(args, client)


def _delivery_catalog(args, client, tab, evidence, notes):
    """Read the delivery catalog in the same tab. Never publish a pickup menu here."""
    source = capture.delivery_catalog_source(client, tab, args.url)
    if not source:
        return False
    context, store = source
    sections, checks = capture.inventory(store, 'delivery')
    traversal = traverse_menus(client, tab, store, context, scroll_menu=scroll_until_stable,
                               dismiss=close_known_modals, max_scrolls=args.max_scrolls,
                               on_progress=lambda *_: None,
                               skip_menu_uuids=checks.get('declaration_only_menu_candidates'))
    cards = traversal['items']
    checks = reconcile_inventory(checks, sections, cards, traversal['progress'])
    if (not checks['complete'] or traversal['progress']['stop_reason'] != 'bottom_stable'
            or not menu_coverage(sections, cards)['complete']):
        raise RuntimeError('Incomplete Uber Eats delivery catalog coverage')
    final = capture.delivery_catalog_source(client, tab, args.url)
    if (not final or final[0]['request_body'] != context['request_body']
            or capture.signature(capture.inventory(final[1], 'delivery')[0]) != capture.signature(sections)):
        raise RuntimeError('Uber Eats delivery catalog changed during capture')
    for card in cards:
        if card.pop('popular_seen', False):
            card['is_popular'] = True
        stamp_feedback(card, 'ubereats.menu_card', notes['captured_at'])
    capture.attach_ratings(sections, cards)
    restaurant = dict(name=store['title'], platform_restaurant_id=store['uuid'], url=args.url,
                      location=store.get('location'), currency=store['currencyCode'],
                      **uber_restaurant_rating(store, notes['captured_at']))
    capture.save_json(evidence / 'delivery-catalog.json', dict(
        capture_id=notes['capture_id'], restaurant=restaurant, sections=sections,
        dining_mode=context['request_body']['diningMode'], inventory_checks=checks,
        cards=cards, notice='Too far to deliver'))
    notes.update(status='catalog_only', delivery_catalog=True)
    return True


def _scrape_locked(args, client):
    mode = args.order_mode
    jsonld_path = capture.mode_path(args.jsonld_output, mode)
    ratings_path = capture.mode_path(args.ratings_output, mode)
    base_menu = getattr(args, 'menu_output', None) or args.jsonld_output.with_name(args.jsonld_output.stem + '-menu.json')
    menu_path = capture.mode_path(base_menu, mode)
    candidate = menu_path.with_name(menu_path.stem + '-candidate.json')
    evidence_base = args.evidence_dir or args.jsonld_output.parent / (args.jsonld_output.stem + '-evidence')
    evidence = evidence_base / mode
    capture_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    raw_dir = jsonld_path.parent / 'raw' / capture_id
    notes = {'backend': 'official-camoufox', 'requested_url': args.url,
             'captured_at': datetime.now(timezone.utc).isoformat(), 'capture_id': capture_id,
             'route': 'proxy' if client.proxy else 'direct', 'status': 'failed',
             'order_mode': mode, 'order_mode_verified': False, 'inventory_complete': False,
             'options_complete': False, 'complete': False}
    state_path = jsonld_path.parent / 'ubereats-harvest-state.json'
    state = checkpoints.read_state(state_path, args.url, mode)
    ZoneInfo(args.timezone)
    observations.prepare_history(jsonld_path.parent,state['source_url'],mode)
    pacing=Pacing({'item':.15 if getattr(args,'pacing','human')=='fast' else (.8,1.4), 'retry':(1.,2.)})
    run_id = getattr(args, 'run_id', None) or uuid.uuid4().hex
    state['complete'] = False
    state['last_run'] = {'run_id': run_id, 'started_at': checkpoints.now(), 'menu_complete': False,
                         'new_successful': 0, 'attempted': 0, 'request_attempts':0, 'reused': 0, 'status': 'started'}
    capture.save_json(state_path, state)
    if not client.health():
        raise RuntimeError(f'Official Camoufox REST unavailable at {args.server}; start camoufox-rest --headful')
    tab_id = None
    try:
        try:
            tab_id = client.open_tab(args.url, args.latitude, args.longitude, args.timezone)
        except requests.HTTPError as error:
            # POST /tabs initially visits the IP echo service. The REST client
            # closes retained tabs on navigation failure. Don't replay target
            # navigation, failed verification or an operation on a live tab.
            response = error.response
            if (response is None or response.status_code != 504
                    or response.url != client.server + '/tabs' or not client.proxy
                    or client.route_verified or client.current_tab() is not None):
                raise
            notes['initial_tab_retry'] = state['last_run']['initial_tab_retry'] = 'egress_page_504'
            capture.save_json(state_path, state)
            pacing.pause('retry')
            tab_id = client.open_tab(args.url, args.latitude, args.longitude, args.timezone)
        if not client.route_verified:
            raise RuntimeError('Proxy browser egress was not verified; capture refused')
        client.wait(tab_id, timeout_ms=3000)
        discovery_started_at=checkpoints.now()
        allow_closed_scheduled = bool(getattr(args, 'allow_closed_scheduled', False))
        observed_local_now = datetime.now(ZoneInfo(args.timezone))
        try:
            context, store_raw = capture.verified_context(client, tab_id, args.url, mode, close_known_modals)
        except capture.ScheduledPickupTimeMismatch:
            raise
        except capture.ModeSelectionFailed as error:
            try:
                notice = capture.failed_mode_notice(client, tab_id, args.url, mode, observed_local_now)
            except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as probe_error:
                notes['availability_probe_error'] = type(probe_error).__name__
                notice = None
            hard_unavailable = bool(
                notice and (
                    notice.get('availability') == mode + '_unavailable'
                    or notice.get('operating_status') == 'temporarily_closed'
                )
            )
            fallback = None
            if allow_closed_scheduled and not hard_unavailable:
                try:
                    fallback = capture.scheduled_closed_fallback(
                        client, tab_id, args.url, mode, close_known_modals,
                        observed_at=observed_local_now, timezone_name=args.timezone,
                    )
                except capture.ScheduledOrderingUnavailable as unavail_err:
                    notes['ordering_availability'] = state['last_run']['ordering_availability'] = unavail_err.notice
                    notes['status'] = 'ordering_unavailable'
                    raise
                except capture.ScheduledPickupTimeMismatch as mismatch:
                    # A missing ASAP control can be normal after closing. Keep
                    # that original observation, but report the later conflict.
                    notes['initial_mode_error'] = str(error)
                    notes['closed_fallback_error'] = f'{type(mismatch).__name__}: {mismatch}'
                    raise
                except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as fb_error:
                    notes['closed_fallback_error'] = f'{type(fb_error).__name__}: {fb_error}'
                    fallback = None
            if fallback is not None:
                context, store_raw = fallback
                notes['closed_store_scheduled_fallback'] = context.get('scheduled_fallback')
                print(
                    f"Uber Eats {mode}: closed outside hours; switched to scheduled open slot "
                    f"{context['scheduled_fallback']['date']} min {context['scheduled_fallback']['start_min']}",
                    flush=True,
                )
            elif (getattr(args, 'allow_delivery_catalog', False)
                  and (not notice or notice.get('availability') == 'pickup_disabled')
                  and _delivery_catalog(args, client, tab_id, evidence, notes)):
                state['last_run'].update(status='catalog_only', finished_at=checkpoints.now())
                capture.save_json(state_path, state)
                return
            elif notice:
                notes['ordering_availability'] = state['last_run']['ordering_availability'] = notice
                notes['status'] = 'ordering_unavailable'
                raise InteractionError(f"Uber Eats {mode}: {notice['banner']}") from error
            else:
                raise
        notes.update(order_mode_verified=True, request_context=context)
        store_artifact = capture.save_json(raw_dir / 'store-start.json', store_raw)
        store = store_raw['response']['body']['data']
        # If ASAP verified while closed outside hours returned empty or missing menus,
        # retry once on the next open scheduled slot from store.hours.
        try:
            sections, inventory_checks = capture.inventory(store, mode)
            inventory_error = None
        except RuntimeError as inv_exc:
            sections, inventory_checks = [], {'complete': False, 'errors': ['missing_declared_menus']}
            inventory_error = inv_exc
        if (allow_closed_scheduled
                and context.get('verification_basis') != 'closed_store_scheduled_fallback'
                and (inventory_error is not None or 'empty_inventory' in (inventory_checks.get('errors') or []))):
            closed_ok, _ = capture.is_closed_outside_hours(
                store, mode, observed_local_now, timezone_name=args.timezone,
                banner=store_raw.get('ordering_banner'),
            )
            if closed_ok:
                try:
                    fallback = capture.scheduled_closed_fallback(
                        client, tab_id, args.url, mode, close_known_modals,
                        observed_at=observed_local_now, timezone_name=args.timezone,
                    )
                except capture.ScheduledOrderingUnavailable as unavail_err:
                    notes['ordering_availability'] = state['last_run']['ordering_availability'] = unavail_err.notice
                    notes['status'] = 'ordering_unavailable'
                    raise
                if fallback is not None:
                    context, store_raw = fallback
                    notes.update(request_context=context, closed_store_scheduled_fallback=context.get('scheduled_fallback'))
                    store_artifact = capture.save_json(raw_dir / 'store-start.json', store_raw)
                    store = store_raw['response']['body']['data']
                    sections, inventory_checks = capture.inventory(store, mode)
                    inventory_error = None
                    print(
                        f"Uber Eats {mode}: empty closed-store ASAP menu; switched to scheduled open slot "
                        f"{context['scheduled_fallback']['date']} min {context['scheduled_fallback']['start_min']}",
                        flush=True,
                    )
        if inventory_error is not None:
            raise inventory_error
        # Record authoritative Tier-A daypart assessment from weekly store.hours
        # so paired DoorDash captures can short-circuit canonical probes when no dayparting exists.
        store_rating = uber_restaurant_rating(store, checkpoints.now())
        ue_assessment = assess_ubereats_dayparting(store_data=store, observed_at=notes['captured_at'])
        notes['daypart_assessment'] = ue_assessment.to_dict()
        capture.save_json(menu_path.parent / 'ubereats-daypart-assessment.json', notes['daypart_assessment'])
        notice = capture.ordering_notice(store, mode, datetime.now(ZoneInfo(args.timezone)),
                                         banner=store_raw.get('ordering_banner'))
        if notice:
            # Ordering can be paused while a verified pickup menu remains readable.
            notes['ordering_availability'] = state['last_run']['ordering_availability'] = notice
            capture.save_json(state_path, state)
            print(f"Uber Eats {mode}: {notice['banner']} ({notice.get('operating_status', notice['availability'])})")
        notes['inventory_checks'] = inventory_checks
        discovery_document=None

        def record_inventory(source_ref,observed_sections,checks,*,started_at,phase,progress=None,cards=(),reason=None):
            nonlocal discovery_document
            progress=progress or {}
            dom=menu_coverage(observed_sections,cards)
            complete=bool(checks['complete'] and dom['complete'] and progress.get('stop_reason')=='bottom_stable')
            warnings=[]
            if not checks['complete']:warnings.append('inventory_incomplete')
            if checks.get('declaration_only_category_ids'):warnings.append('declaration_only_category_ids')
            if not dom['complete']:warnings.append('dom_coverage_incomplete')
            if progress.get('overlap_review_required'):warnings.append('overlap_review_required')
            if phase=='final-inventory':warnings.append('inventory_changed_after_discovery')
            finished=checkpoints.now()
            pointer=observations.record_discovery(jsonld_path.parent,state['source_url'],context,observed_sections,
                started_at=started_at,finished_at=finished,timezone=args.timezone,complete=complete,
                stop_reason=reason or progress.get('stop_reason') or 'inventory_unverified',warnings=warnings,
                diagnostics={'source_artifact':source_ref,'inventory_errors':checks.get('errors',[]),
                    **({'ordering_availability':notice} if notice else {}),
                    'missing_dom_occurrences':len(dom['missing_occurrences']),
                    'unexpected_dom_item_ids':dom['unexpected_item_ids'],'overlap_gaps':progress.get('overlap_gaps',[])},
                observation_id=run_id+':'+phase)
            discovery_document={'schema_version':2,'source_url':state['source_url'],'complete':complete,
                'context':copy.deepcopy(context),'observation':pointer,'observed_at':finished.replace('+00:00','Z'),
                'store_start':source_ref,'inventory_checks':checks,'dom_coverage':dom,'traversal':progress}
            state['latest_discovery']=capture.save_json(raw_dir/(phase+'.json'),discovery_document)
            notes['observation']=pointer
            state['last_run'].update(menu_complete=complete,observation=pointer)
            capture.save_json(state_path,state)

        reconcilable_stubs = bool(
            inventory_checks.get('declaration_only_candidates')
            or inventory_checks.get('declaration_only_menu_candidates')
        )
        if not inventory_checks['complete'] and not reconcilable_stubs:
            record_inventory(store_artifact,sections,inventory_checks,started_at=discovery_started_at,
                             phase='discovery',reason='inventory_incomplete')
            raise RuntimeError('Incomplete Uber Eats inventory: ' + ', '.join(inventory_checks['errors']))
        if reconcilable_stubs:
            print(
                f"warning: Uber Eats omitted declaration-only stubs "
                f"(categories={len(inventory_checks.get('declaration_only_candidates') or [])}, "
                f"menus={len(inventory_checks.get('declaration_only_menu_candidates') or [])}); "
                "accepting only after exact DOM coverage across all loaded menus",
                file=sys.stderr,
                flush=True,
            )
        def checkpoint_discovery(items,progress):
            nonlocal inventory_checks
            notes['traversal']=progress
            notes['overlap_review_required']=progress['overlap_review_required']
            notes['discovery_progress_artifact']=capture.save_json(raw_dir/'discovery-progress.json',{
                'schema_version':1,'source_url':args.url,'order_mode':mode,'run_id':run_id,'capture_id':capture_id,
                'request_context':context,'complete':False,'items':items,'traversal':progress})
            if progress['phase']=='finished':
                inventory_checks = reconcile_inventory(inventory_checks, sections, items, progress)
                notes['inventory_checks'] = inventory_checks
                record_inventory(store_artifact,sections,inventory_checks,started_at=discovery_started_at,
                                 phase='discovery',progress=progress,cards=items)
        traversal=traverse_menus(client, tab_id, store, context, scroll_menu=scroll_until_stable,
                                 dismiss=close_known_modals, max_scrolls=args.max_scrolls,
                                 on_progress=checkpoint_discovery,
                                 skip_menu_uuids=inventory_checks.get('declaration_only_menu_candidates'))
        ratings=traversal.pop('items')
        cards_at = checkpoints.now()
        for card in ratings:
            if card.pop('popular_seen', False):
                card['is_popular'] = True
            stamp_feedback(card, 'ubereats.menu_card', cards_at)
        coverage = menu_coverage(sections, ratings)
        notes.update(traversal=traversal, dom_coverage=coverage)
        if not coverage['complete'] or not inventory_checks['complete']:
            capture.save_json(raw_dir / 'partial-ratings.json', {'result': ratings})
            raise RuntimeError('Incomplete Uber Eats DOM/category coverage')
        capture.attach_ratings(sections, ratings)
        notes['inventory_complete'] = True
        jsonld_scripts = client.evaluate(tab_id, JSONLD_JS) or []
        artifact_context = {'capture_id': capture_id, 'order_mode': mode, 'restaurant': store_rating,
                            'request_context': context, 'order_mode_verified': True}
        capture.save_json(ratings_path, {'result': ratings, 'capture': artifact_context})
        # JSON-LD may be a mode-independent SEO menu. Never certify its prices
        # merely because the page or the separate store request used that mode.
        capture.save_json(jsonld_path, {'result': jsonld_scripts,
                          'capture': {**artifact_context, 'order_mode_verified': False,
                                      'scope': 'seo_reference_not_authoritative_prices'}})
        no_options = getattr(args, 'no_options', False)
        budget = getattr(args, 'max_option_items', 0)
        mean = getattr(args, 'incremental_mean_per_section', None)
        target_fraction = getattr(args, 'incremental_target_fraction', None)
        max_per_section = getattr(args, 'incremental_max_per_section', None)
        overlap_rate = getattr(args, 'incremental_overlap_rate', 0.0) or 0.0
        visible = checkpoints.canonical_items(context, sections)
        if not getattr(args, 'no_resume', False) and not no_options:
            checkpoints.seed_from_menu(state, menu_path, context, sections)
        reusable = {} if getattr(args, 'no_resume', False) or no_options else checkpoints.valid_entries(state, context, sections)
        initially_valid = set(reusable)
        state['complete'] = False
        revisit_keys = set()
        if mean is not None or target_fraction is not None:
            if target_fraction is not None or max_per_section is not None or overlap_rate:
                active = checkpoints.select_batch(
                    state, visible, initially_valid, mean,
                    target_fraction=target_fraction, max_per_section=max_per_section, overlap_rate=overlap_rate,
                )
            else:
                active = checkpoints.select_batch(state, visible, initially_valid, mean)
            revisit_keys = set(active.pop('revisit_keys', []))
            selected = set(active['selected_keys']) - set(active.get('deferred_keys', []))
        else:
            selected = set(visible)
            if not no_options:
                state['active_batch'] = {'batch_id': uuid.uuid4().hex, 'created_at': checkpoints.now(),
                                         'selected_keys': list(visible), 'deferred_keys': []}
        state['selection'] = checkpoints.progress(state, visible, reusable)
        state['last_run']['reused'] = len(reusable)
        capture.save_json(state_path, state)  # Queue is durable before the first item request.
        discovery_sections = copy.deepcopy(sections)
        attempted = successful = 0
        new_successes=set()
        captured_now=set()
        consecutive_failures = 0
        allowed_contexts = {}
        for section in sections:
            for item in section['items']:
                allowed_contexts.setdefault(item['platform_item_id'], set()).add((item['section_uuid'], item['subsection_uuid']))
        for section in sections:
            for item in section['items']:
                item['order_mode_verified'] = True
                key = checkpoints.item_key(context, item)
                is_revisit = key in revisit_keys and key in reusable
                if key in reusable and not is_revisit:
                    item.update(reusable[key]);continue
                if no_options or (key not in selected and not is_revisit) or (budget and attempted >= budget) or consecutive_failures >= 3:
                    if is_revisit:
                        item.update(reusable[key])
                    else:
                        item['options_capture_status'] = 'not_requested' if no_options else 'pending'
                    continue
                attempted += 1
                def perform_capture():
                    state['last_run']['request_attempts']+=1
                    return capture_attempt(lambda: capture.capture_options(
                        client,tab_id,context,item,allowed_contexts[item['platform_item_id']]))

                def checkpoint_attempt(outcome,diagnostics):
                    nonlocal successful
                    diagnostic_fields={'capture_diagnostic':diagnostics[-1],'capture_attempts':diagnostics}
                    if outcome['ok']:
                        raw=outcome['result']
                        artifact=capture.save_json(raw_dir / ('item-' + str(attempted) + '.json'),raw)
                        metadata=checkpoints.metadata(raw,outcome['groups'],artifact)
                        state['entries'][key]={'key':key,'status':'captured','captured_at':checkpoints.now(),
                            'raw_artifact':artifact,'item_id':item['platform_item_id'],**diagnostic_fields}
                        item.update(metadata);item.pop('options_error',None);reusable[key]=metadata
                        captured_now.add(key)
                        if not is_revisit:
                            new_successes.add(key);successful=len(new_successes)
                    elif is_revisit:
                        # Preserve previously validated receipt when an overlap revisit fails.
                        item.update(reusable[key])
                    else:
                        item.update(options_capture_status='failed',option_tree_complete=False,options_error=outcome['error'])
                        state['entries'][key]={'key':key,'status':'failed','attempted_at':checkpoints.now(),
                            'item_id':item['platform_item_id'],'error':outcome['error'],**diagnostic_fields}
                    state['selection']=checkpoints.progress(state,visible,reusable)
                    state['last_run'].update(new_successful=successful,attempted=attempted)
                    capture.save_json(state_path,state)

                def restore(diagnostic):
                    nonlocal tab_id
                    restored=recover_detail_context(client,tab_id,args.url,mode,args.latitude,args.longitude,
                        args.timezone,context,discovery_sections,close_known_modals)
                    if restored is None:return False
                    tab_id,store_receipt=restored
                    artifact=capture.save_json(raw_dir / ('recovery-' + str(attempted) + '-store.json'),store_receipt)
                    state['last_run'].setdefault('recovery_artifacts',[]).append(artifact)
                    notes['recovery_artifacts']=copy.deepcopy(state['last_run']['recovery_artifacts'])
                    return True

                outcome=run_capture(perform_capture,describe_attempt,checkpoint_attempt,
                                    max_attempts=2,pacing=pacing,recover=restore)
                if outcome.stop_reason=='recovery_failed' or (not outcome.value['ok'] and outcome.attempts[-1].get('recovery_required')):
                    raise RuntimeError('Uber Eats browser recovery failed or exhausted; checkpoint saved, rerun to resume')
                consecutive_failures=0 if outcome.value['ok'] else consecutive_failures+1
                if attempted % 10 == 0:
                    print(f'{mode}: {successful}/{attempted} new modifier responses; {len(initially_valid)} reused', flush=True)
                pacing.pause('item')
        # Reject a mode change or a changing catalog instead of publishing a
        # mixture of snapshots. Do not reuse immutable bootstrap as final proof.
        final_started_at=checkpoints.now()
        final_raw = capture.read_store(client, tab_id, context)
        final_artifact = capture.save_json(raw_dir / 'store-end.json', final_raw)
        final_sections, final_checks = capture.inventory(final_raw['response']['body']['data'], mode)
        final_checks = reconcile_inventory(final_checks, final_sections, ratings, traversal['progress'])
        stable = (final_checks['complete'] and capture.signature(sections) == capture.signature(final_sections)
                  and final_checks.get('declaration_only_category_ids') == inventory_checks.get('declaration_only_category_ids')
                  and final_checks.get('declaration_only_menu_ids') == inventory_checks.get('declaration_only_menu_ids'))
        if (not stable and final_checks['complete']
                and not final_checks.get('declaration_only_candidates')
                and not final_checks.get('declaration_only_menu_candidates')
                and not inventory_checks.get('declaration_only_candidates')
                and not inventory_checks.get('declaration_only_menu_candidates')):
            changes = checkpoints.price_refresh_plan(state, context, sections, final_sections, captured_now)
            if changes:
                # A store can switch price lists between initial render and the
                # first item read. Keep both observations and confirm the second
                # price list once, using the same verified mode and order time.
                confirmation = capture.read_store(client, tab_id, context)
                confirmed_artifact = capture.save_json(raw_dir / 'store-price-confirmation.json', confirmation)
                confirmed_sections, confirmed_checks = capture.inventory(confirmation['response']['body']['data'], mode)
                if confirmed_checks['complete'] and confirmed_sections == final_sections:
                    notes['price_refresh'] = {'changed_items': len(changes), 'original_store': store_artifact}
                    store_artifact, final_artifact = final_artifact, confirmed_artifact
                    store = final_raw['response']['body']['data']
                    inventory_checks = notes['inventory_checks'] = final_checks
                    refreshed = checkpoints.canonical_items(context, final_sections)
                    for key, item in visible.items():
                        latest = refreshed[changes.get(key, key)]
                        for field in ('price_minor_units', 'price', 'price_text'):
                            item[field] = latest[field]
                    checkpoints.apply_price_refresh(state, changes, captured_now)
                    visible = checkpoints.canonical_items(context, sections)
                    reusable = {changes.get(key, key): value for key, value in reusable.items()}
                    state['selection'] = checkpoints.progress(state, visible, reusable)
                    record_inventory(store_artifact, final_sections, final_checks, started_at=final_started_at,
                                     phase='price-refresh', progress=traversal['progress'], cards=ratings)
                    stable = True
        notes['inventory_stable'] = stable
        if not stable:
            notes['inventory_complete'] = False
            record_inventory(final_artifact,final_sections,final_checks,started_at=final_started_at,
                             phase='final-inventory',reason='catalog_changed')
            raise RuntimeError('Uber Eats catalog changed or became incomplete during capture')
        all_items = [i for section in sections for i in section['items']]
        options_complete = all(i.get('option_tree_complete') for i in all_items)
        notes.update(options_complete=options_complete, options_attempted=attempted,
                     options_captured=successful, options_reused=len(initially_valid), options_items_pending=sum(i.get('options_capture_status') != 'captured' for i in all_items),
                     complete=bool(options_complete),
                     status='complete' if options_complete else ('inventory_only' if no_options else 'incomplete'),
                     completeness_scope='menu_inventory_and_returned_option_trees' if options_complete else 'menu_inventory_only')
        menu = {'source': 'ubereats', 'capture_id': capture_id, 'captured_at': notes['captured_at'],
                'restaurant': {'name': store['title'], 'platform_restaurant_id': store['uuid'], 'url': args.url,
                               'location': store.get('location'), 'currency': store.get('currencyCode'),
                               **store_rating},
                'order_mode': mode, 'order_mode_verified': True, 'request_context': context,
                'menu': {'sections': sections}, 'extraction_notes': dict(notes),
                'raw_artifacts': [store_artifact, final_artifact]}
        discovery = {**discovery_document,'complete': True, 'context': context,'traversal':traversal,
                     'restaurant': store_rating,
                     'store_start': store_artifact, 'store_end': final_artifact,
                     'inventory_checks': inventory_checks, 'dom_coverage': coverage}
        state['accepted_discovery'] = capture.save_json(raw_dir / 'accepted-discovery.json', discovery)
        state['latest_discovery'] = state['accepted_discovery']
        state['selection'] = checkpoints.progress(state, visible, reusable)
        state['last_run'].update(menu_complete=True, new_successful=successful, attempted=attempted,
                                  reused=len(initially_valid), status=notes['status'], finished_at=checkpoints.now())
        compact_menu = compact_ubereats_menu(menu)
        if options_complete:
            parsed_q = parse_qs(urlsplit(args.url).query)
            sched_d = (parsed_q.get('d') or [None])[-1]
            sched_st = (parsed_q.get('st') or [None])[-1]
            sched_et = (parsed_q.get('et') or [None])[-1]
            ctx_time = (context.get('request_body') or {}).get('time') or {}
            if not (sched_d and sched_st) and isinstance(ctx_time, dict) and ctx_time.get('scheduled') is True:
                if ctx_time.get('date') and ctx_time.get('startTime') is not None:
                    sched_d = str(ctx_time['date'])
                    sched_st = str(ctx_time['startTime'])
                    sched_et = str(ctx_time['endTime']) if ctx_time.get('endTime') is not None else None
            explicit_sid = getattr(args, 'daypart_slice_id', None)
            explicit_kind = getattr(args, 'daypart_slice_kind', None)
            explicit_label = getattr(args, 'daypart_slice_label', None)
            if explicit_sid:
                slice_id = explicit_sid
                slice_kind = explicit_kind or ('window' if sched_d else 'live')
                slice_label = explicit_label or explicit_sid
            elif sched_d and sched_st:
                slice_id = f'window:{sched_d}_{sched_st}'
                slice_kind = 'window'
                slice_label = explicit_label or f'Scheduled ({sched_d} min {sched_st})'
            else:
                slice_id, slice_kind, slice_label = infer_live_window_slice(
                    notes['captured_at'], timezone_name=getattr(args, 'timezone', 'America/Detroit')
                )
                if explicit_label:
                    slice_label = explicit_label
            scheduled_for = (
                {'date': sched_d, 'start_min': int(sched_st), 'end_min': int(sched_et) if sched_et else None}
                if sched_d and sched_st and sched_st.isdigit() else None
            )
            menu_uuids = sorted({str(s.get('menu_uuid')) for s in sections if s.get('menu_uuid')})
            _, merged_receipt, _ = publish_merged_slice(
                menu_path,
                scope={'provider': 'ubereats', 'restaurant_id': store['uuid'], 'order_mode': mode},
                slice_id=slice_id,
                kind=slice_kind,
                label=slice_label,
                document=compact_menu,
                observed_at=notes['captured_at'],
                complete=True,
                slices_dir=menu_path.parent / 'daypart-slices',
                scheduled_for=scheduled_for,
                menu_ids=menu_uuids,
                writer=capture.save_json,
            )
            state['accepted_menu'] = merged_receipt
            state['complete'] = True
            if getattr(args, 'capture_scheduled_dayparts', False):
                sweep_summary = sweep_scheduled_dayparts(
                    client, tab_id, store, context, mode, menu_path, state, raw_dir,
                    pacing, args.timezone, notes, args.url,
                )
                if sweep_summary:
                    notes['scheduled_daypart_sweep'] = sweep_summary
        elif no_options:
            capture.save_json(menu_path.with_name(menu_path.stem + '-inventory.json'), compact_menu)
        else:
            capture.save_json(candidate, compact_menu)
        capture.save_json(state_path, state)
        if not options_complete and not no_options and mean is None and target_fraction is None:
            raise RuntimeError('Modifier capture incomplete; candidate saved and accepted menu retained')
        print(f'{mode}: {len(all_items)} item occurrences; complete={options_complete}; output: {menu_path.parent}', flush=True)
    except KeyboardInterrupt:
        notes.update(status='interrupted', complete=False)
        state['last_run'].update(status='interrupted', finished_at=checkpoints.now())
        capture.save_json(state_path, state)
        raise
    except Exception as exc:
        if notes['status'] == 'complete':
            notes.update(status='failed', complete=False)
        notes['error_type'] = type(exc).__name__
        notes['error'] = str(exc)
        if isinstance(exc, capture.CaptureReadError):
            notes['read_error_kind'] = exc.kind
            if type(exc.http_status) is int and 100 <= exc.http_status <= 599:
                notes['http_status'] = exc.http_status
        if isinstance(exc, capture.ScheduledPickupTimeMismatch):
            notes['scheduled_pickup_time_mismatch'] = exc.detail
        status = 'ordering_unavailable' if notes['status'] == 'ordering_unavailable' else 'failed'
        state['last_run'].update(status=status, error=type(exc).__name__, finished_at=checkpoints.now())
        capture.save_json(state_path, state)
        raise
    finally:
        try:
            notes['proxy_egress_verified'] = client.route_verified
            recovery = getattr(client, '_cookie_recovery', None)
            if isinstance(recovery, dict):
                notes['cookie_recovery'] = recovery
            if tab_id is not None:
                save_evidence(client, tab_id, evidence, notes)
            else:
                capture.save_json(evidence / 'notes.json', notes)
        finally:
            if tab_id is not None:client.close_tab(tab_id)


def sweep_scheduled_dayparts(client, tab_id, store, context, mode, menu_path, state, raw_dir,
                             pacing, timezone_name, notes, source_url):
    """Fetch any menus advertised in store.hours that were inactive during the live pass.

    Uses Uber Eats' verified ``{"scheduled": true, "date": ..., "startTime": ..., "endTime": ...}``
    payload directly on ``getStoreV1`` / ``getMenuItemV1`` inside the same verified tab,
    capturing options ONLY for newly unlocked menus and merging them cleanly via
    ``publish_merged_slice``.
    """
    hours = store.get('hours')
    if not isinstance(hours, list) or not hours:
        return None
    active_sections = store.get('sections') or []
    active_titles = {str(s.get('title')).strip() for s in active_sections if isinstance(s, dict) and s.get('title')}
    captured_menu_uuids = {str(s.get('uuid')) for s in active_sections if isinstance(s, dict) and s.get('uuid')}
    captured_titles_norm = {' '.join(t.lower().split()) for t in active_titles}

    missing = ubereats_missing_menu_windows(
        hours, active_titles, reference_now=datetime.now(timezone.utc), timezone_name=timezone_name,
    )
    if not missing:
        return {'missing_menus_planned': 0, 'captured_slices': []}

    scope = {'provider': 'ubereats', 'restaurant_id': store['uuid'], 'order_mode': mode}
    existing_ledger = read_ledger(ledger_path(menu_path), scope=scope)
    existing_slices = (existing_ledger or {}).get('slices') or {}

    captured_slices = []
    skipped_fresh = []
    errors = []

    for window in missing:
        title_norm = ' '.join(window['menu_title'].lower().split())
        if title_norm in captured_titles_norm:
            continue
        slice_id = f"window:{window['date']}_{window['start_min']}"
        prev = existing_slices.get(slice_id)
        if prev and prev.get('complete') and prev.get('status') == 'active' and not prev.get('needs_recheck'):
            skipped_fresh.append(slice_id)
            captured_titles_norm.add(title_norm)
            continue

        sched_time = {
            'scheduled': True,
            'date': window['date'],
            'startTime': int(window['start_min']),
            'endTime': int(window['end_min']),
        }
        sched_req_body = {**context['request_body'], 'time': sched_time}
        sched_context = {
            **context,
            'request_body': sched_req_body,
            'query_key': [
                context['query_key'][0],
                sched_req_body,
                {**(context['query_key'][2] if isinstance(context['query_key'][2], dict) else {}), 'deliveryTime': sched_time},
            ],
        }
        try:
            pacing.pause('item')
            sched_raw = capture.post_read(client, tab_id, 'getStoreV1', sched_req_body)
            sched_store = sched_raw['response']['body']['data']
            scheduled_rating = uber_restaurant_rating(sched_store, checkpoints.now())
            if sched_store.get('uuid') != store['uuid']:
                raise RuntimeError('Scheduled store response identity mismatch')
            sched_sections, sched_checks = capture.inventory(sched_store, mode)
            new_sections = [s for s in sched_sections if str(s.get('menu_uuid')) not in captured_menu_uuids]
            if not new_sections:
                continue
            capture.save_json(raw_dir / f"store-scheduled-{window['date']}-{window['start_min']}.json", sched_raw)
            allowed = {}
            for sec in new_sections:
                for it in sec['items']:
                    allowed.setdefault(it['platform_item_id'], set()).add((it['section_uuid'], it['subsection_uuid']))
            reusable = checkpoints.valid_entries(state, sched_context, new_sections)
            all_ok = True
            new_captured = 0
            for sec in new_sections:
                for it in sec['items']:
                    key = checkpoints.item_key(sched_context, it)
                    if key in reusable:
                        it.update(reusable[key])
                        continue
                    pacing.pause('item')
                    item_res = run_capture(
                        lambda item=it: capture_attempt(
                            lambda: capture.capture_options(
                                client, tab_id, sched_context, item, allowed[item['platform_item_id']]
                            )
                        ),
                        describe_attempt,
                        lambda outcome, attempts: None,
                        max_attempts=2,
                        pacing=pacing,
                    )
                    outcome = item_res.value
                    if outcome.get('ok'):
                        raw_item = outcome['result']
                        art = capture.save_json(
                            raw_dir / 'items' / f"{it['platform_item_id']}-{key[:12]}.json",
                            raw_item,
                        )
                        meta = checkpoints.metadata(raw_item, outcome['groups'], art)
                        it.update(meta)
                        state['entries'][key] = {
                            'key': key, 'status': 'captured', 'raw_artifact': art,
                            'item_id': it['platform_item_id'], 'captured_at': checkpoints.now(),
                        }
                        new_captured += 1
                    else:
                        it.update(options_capture_status='failed', option_tree_complete=False,
                                  options_error=outcome.get('error'))
                        all_ok = False
            if all_ok:
                sched_menu = {
                    'source': 'ubereats',
                    'capture_id': notes.get('capture_id'),
                    'captured_at': checkpoints.now(),
                    'restaurant': {
                        'name': sched_store.get('title') or store['title'],
                        'platform_restaurant_id': store['uuid'],
                        'url': source_url,
                        'location': sched_store.get('location') or store.get('location'),
                        'currency': sched_store.get('currencyCode') or store.get('currencyCode'),
                        **scheduled_rating,
                    },
                    'order_mode': mode,
                    'order_mode_verified': True,
                    'request_context': sched_context,
                    'menu': {'sections': new_sections},
                    'extraction_notes': {
                        **notes,
                        'complete': True,
                        'options_complete': True,
                        'scheduled_daypart': window,
                    },
                }
                unlocked_uuids = sorted({str(s.get('menu_uuid')) for s in new_sections if s.get('menu_uuid')})
                unlocked_titles = [
                    str(m.get('title')).strip()
                    for m in (sched_store.get('sections') or [])
                    if isinstance(m, dict) and str(m.get('uuid')) in unlocked_uuids and m.get('title')
                ]
                _, merged_receipt, _ = publish_merged_slice(
                    menu_path,
                    scope=scope,
                    slice_id=slice_id,
                    kind='window',
                    label=' + '.join(unlocked_titles) if unlocked_titles else window['menu_title'],
                    document=compact_ubereats_menu(sched_menu),
                    observed_at=checkpoints.now(),
                    complete=True,
                    slices_dir=menu_path.parent / 'daypart-slices',
                    scheduled_for=window,
                    menu_ids=unlocked_uuids,
                    writer=capture.save_json,
                )
                state['accepted_menu'] = merged_receipt
                captured_menu_uuids.update(unlocked_uuids)
                captured_titles_norm.add(title_norm)
                for ut in unlocked_titles:
                    captured_titles_norm.add(' '.join(ut.lower().split()))
                captured_slices.append({
                    'slice_id': slice_id,
                    'menus': unlocked_titles or [window['menu_title']],
                    'new_items_captured': new_captured,
                    'section_count': len(new_sections),
                })
                print(
                    f"  scheduled daypart {slice_id} ({', '.join(unlocked_titles) or window['menu_title']}): "
                    f"{len(new_sections)} sections, {new_captured} new item options captured",
                    flush=True,
                )
            else:
                errors.append({'slice_id': slice_id, 'reason': 'incomplete_scheduled_options'})
        except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError) as exc:
            errors.append({'slice_id': slice_id, 'reason': f'{type(exc).__name__}: {exc}'})

    return {
        'missing_menus_planned': len(missing),
        'captured_slices': captured_slices,
        'skipped_fresh': skipped_fresh,
        'errors': errors,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("url", help="Uber Eats restaurant page, e.g. https://www.ubereats.com/store/<slug>/<uuid>")
    parser.add_argument("jsonld_output", type=Path, help="Where to write the raw JSON-LD scripts dump")
    parser.add_argument("ratings_output", type=Path, help="Where to write the raw DOM ratings dump")
    parser.add_argument("--latitude", type=float, default=42.197513)
    parser.add_argument("--longitude", type=float, default=-83.269677)
    parser.add_argument("--timezone", default="America/Detroit")
    parser.add_argument("--server", default="http://localhost:9377")
    parser.add_argument("--user", default="ubereats-rest", help="Camoufox REST profile id (fresh service-owned profiles only)")
    parser.add_argument("--max-scrolls", type=int, default=300, help="Native wheel action budget; includes a final observation afterward")
    parser.add_argument("--evidence-dir", type=Path, help="Screenshot, page text, and capture notes directory")
    parser.add_argument("--order-mode", choices=("pickup", "delivery"), required=True)
    parser.add_argument("--menu-output", type=Path, help="Accepted structured menu path; a mode subdirectory is inserted")
    parser.add_argument("--no-options", action="store_true", help="Capture an explicitly inventory-only menu")
    parser.add_argument("--allow-delivery-catalog", action="store_true",
                        help="Keep a separate delivery catalog when pickup is absent and the pin is too far away")
    parser.add_argument("--max-option-items", type=int, default=0, help="Bound distinct new item captures (up to two attempts each); retain accepted menus on partial runs")
    parser.add_argument('--no-resume', action='store_true', help='Force item-detail recapture; incompatible with incremental mode')
    parser.add_argument('--incremental-mean-per-section', type=float, help='Save/resume a Poisson-sampled detail batch')
    parser.add_argument('--incremental-target-fraction', type=float, default=None, help='Save/resume a proportional fractional detail batch in (0, 1]')
    parser.add_argument('--incremental-max-per-section', type=int, default=None, help='Optional per-section cap on sampled items in incremental mode')
    parser.add_argument('--incremental-overlap-rate', type=float, default=0.0, help='Optional fraction in [0, 1] of batch size to revisit from already-captured items on run 2+')
    parser.add_argument('--run-id', help=argparse.SUPPRESS)
    parser.add_argument('--pacing', choices=('human','fast'), default='human')
    parser.add_argument('--daypart-slice-id', default=None, help='Optional explicit daypart slice ID')
    parser.add_argument('--daypart-slice-kind', choices=('menu','window','full_catalog','live'), default=None)
    parser.add_argument('--daypart-slice-label', default=None, help='Optional human label for this daypart slice')
    parser.add_argument('--capture-scheduled-dayparts', action=argparse.BooleanOptionalAction, default=True,
                        help='Automatically capture inactive menus advertised in store.hours using scheduled getStoreV1 (default: on)')
    parser.add_argument('--allow-closed-scheduled', action=argparse.BooleanOptionalAction, default=True,
                        help='When closed outside posted hours, fall back to the next open scheduled pickup/delivery slot from store.hours (default: on)')
    args = parser.parse_args()
    checkpoints.install_interrupt_handler()
    try:
        scrape(args)
    except BrowserProfileError:
        raise
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    run_capture_cli(main)
