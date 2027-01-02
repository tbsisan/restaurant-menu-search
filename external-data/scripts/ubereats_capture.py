"""Verified Uber Eats request contexts, ID-based inventory, and modifier trees."""
from __future__ import annotations

import base64
import copy
import html
import json
import math
import re
import time
import uuid
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests

from parse_ubereats_jsonld import merge_id_ratings
from menu_capture_storage import atomic_json as save_json
from menu_browser_interactions import InteractionError, poll_until
from menu_daypart_policy import (
    build_ubereats_scheduled_url,
    is_ubereats_within_hours,
    ubereats_next_open_window,
)
from restaurant_ordering_availability import hours_observation, mark_temporary_closure

MODE_STATE_JS = r'''(() => {
 const buttons = [...document.querySelectorAll('[data-testid^="modality-option-"]')];
 const mode = e => e.dataset.testid.replace('modality-option-', '');
 const visible = e => !e.closest('[data-testid^="store-item-"],[role="dialog"],footer,nav,[aria-hidden="true"]')
   && e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
 const disabled = e => {
   if (e.closest(':disabled,[disabled],[aria-disabled="true"]')) return 'disabled_attribute';
   const r=e.getBoundingClientRect(), hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
   if (getComputedStyle(e).cursor==='not-allowed' ||
       (hit && e.contains(hit) && getComputedStyle(hit).cursor==='not-allowed')) return 'not_allowed_cursor';
   return null;
 };
 const pickup = buttons.filter(e=>mode(e)==='PICKUP' && visible(e));
 const labels = [...document.querySelectorAll('p > span[data-testid="rich-text"]')];
 const notice = labels.find(e =>
   /^(?:not accepting (?:online )?orders(?: right now)?|currently unavailable)[.!]?$/i.test(e.textContent.trim())
   && visible(e));
 // Some layouts replace both radios with a read-only estimate. Never treat
 // a footer link, a bare "Pickup", or a requested URL as a selected mode.
 let summary = null;
 if (!buttons.length && !notice) {
   const candidates = labels.filter(e => /^(pickup|delivery|scheduled time)$/i.test(e.textContent.trim())
     && visible(e));
   if (candidates.length === 1) {
     const text = candidates[0].parentElement.parentElement.innerText.trim().replace(/\s+/g, ' ');
     if (/^\d+(?:\s*[-–]\s*\d+)?\s*min(?:ute)?s? pickup$/i.test(text)) summary = 'estimate';
     const q = new URL(location.href).searchParams;
     if (q.get('diningMode') === 'PICKUP' && q.has('d') && q.has('st') && q.has('et') &&
         /\d:\d\d\s*(?:AM|PM) scheduled time$/i.test(text)) summary = 'scheduled';
   }
 }
 return {url:location.href, ordering_banner:notice?.innerText.trim() || null,
   pickup_summary:summary, pickup_disabled:pickup.length===1 ? disabled(pickup[0]) : null,
   selected:summary ? ['PICKUP'] : buttons.filter(e=>e.getAttribute('aria-checked')==='true').map(mode),
   offered:buttons.filter(e=>!disabled(e)).map(mode)};
})()'''
BOOTSTRAP_JS = r'''(() => {const e=document.getElementById('__REACT_QUERY_STATE__');if(!e)return null;const d=JSON.parse(decodeURIComponent(e.textContent.trim()).replace(/\\u0022/g,'"'));return d.queries.filter(q=>Array.isArray(q.queryKey)&&q.queryKey[0]==='getStoreV1').map(q=>({queryKey:q.queryKey,data:q.state.data}));})()'''

PICKUP_READY_S = 60
MODE_TARGET_JS = r'''(() => {
 const e=document.querySelector(SELECTOR);
 if(!e)return {found:false};
 const style=getComputedStyle(e), r=e.getBoundingClientRect();
 if(e.closest(':disabled,[disabled],[aria-disabled="true"],[inert]') || style.pointerEvents==='none'
    || style.cursor==='not-allowed')
   return {found:true,blocked:'disabled'};
 if(!r.width || !r.height || style.visibility!=='visible')
   return {found:true,blocked:'hidden'};
 const x=r.left+r.width/2,y=r.top+r.height/2;
 if(y<0 || y>=innerHeight)
   return {found:true,visible:false,direction:y<0?'up':'down',
           amount:Math.max(80,Math.min(innerHeight*.7,Math.abs(y-innerHeight*.3)))};
 const hit=document.elementFromPoint(x,y);
 if(!hit || !e.contains(hit))return {found:true,blocked:'obstructed'};
 return {found:true,visible:true};
})()'''


class ModeSelectionFailed(InteractionError):
    """The requested mode never settled after the normal readiness checks."""


class ScheduledPickupTimeMismatch(ModeSelectionFailed):
    """A scheduled read could not be tied to the requested local pickup window."""
    def __init__(self, source, requested, observed):
        super().__init__(f'Uber Eats pickup summary time mismatch ({source})')
        # Preserve enough evidence to diagnose the next failure without storing
        # the entire bootstrap or unrelated URL parameters in a diagnostic.
        self.detail = {'source': source, 'requested': _time_evidence(requested),
                       'observed': _time_evidence(observed)}


class ScheduledOrderingUnavailable(InteractionError):
    """Even a scheduled open slot confirmed ordering is unavailable for this mode."""
    def __init__(self, message, notice):
        super().__init__(message)
        self.notice = notice


class CaptureReadError(RuntimeError):
    """Uber Eats read failure with an explicit adapter-owned retry policy."""
    def __init__(self,message,*,kind,retryable=False,recovery_required=False,http_status=None):
        super().__init__(message)
        self.kind=kind
        self.retryable=retryable
        self.recovery_required=recovery_required
        self.http_status=http_status


def store_id_from_url(url):
    parsed = urlsplit(url)
    if parsed.hostname not in ('www.ubereats.com', 'ubereats.com'):
        raise ValueError('Expected an Uber Eats store URL')
    parts = parsed.path.strip('/').split('/')
    try:
        token = parts[parts.index('store') + 2]
        try:
            return str(uuid.UUID(token))
        except ValueError:
            return str(uuid.UUID(bytes=base64.urlsafe_b64decode(token + '=' * (-len(token) % 4))))
    except (ValueError, IndexError) as exc:
        raise ValueError('Cannot determine restaurant identity from store URL') from exc


def mode_path(path, mode):
    if mode not in ('pickup', 'delivery'):
        raise ValueError('An explicit pickup or delivery mode is required')
    path = Path(path)
    return path.parent / mode / path.name


def select_mode(client, tab, mode, dismiss):
    if mode not in ('pickup', 'delivery'):
        raise ValueError('An explicit pickup or delivery mode is required')
    wanted = mode.upper()
    opposite = 'DELIVERY' if wanted == 'PICKUP' else 'PICKUP'
    selector = '[data-testid="modality-option-' + wanted + '"]'

    def inspect():
        dismiss(client, tab)
        state = client.evaluate(tab, MODE_STATE_JS)
        if not isinstance(state, dict) or not all(
                isinstance(state.get(key), list) for key in ('selected', 'offered')):
            raise RuntimeError('Cannot inspect Uber Eats order mode')
        return state

    def can_switch(state, *, retry=False):
        return (wanted in state['offered'] and
                (state['selected'] == [opposite] or (not retry and not state['selected'])))

    target_js = MODE_TARGET_JS.replace('SELECTOR', json.dumps(selector))
    readiness_s = PICKUP_READY_S if mode == 'pickup' else 16
    deadline = time.monotonic() + readiness_s
    last_blocker = None

    def inspect_target():
        nonlocal last_blocker
        target = client.evaluate(tab, target_js)
        if not isinstance(target, dict) or not isinstance(target.get('found'), bool):
            raise InteractionError('Cannot inspect Uber Eats mode target')
        last_blocker = target.get('blocked') if target['found'] else 'not mounted'
        return None if last_blocker else target

    def wait_for_mode(*, allow_switch, retry=False):
        settled = 0
        scrolls = 0
        interval = .25

        def ready(state):
            nonlocal settled, scrolls, interval, last_blocker
            interval = .25
            settled = settled + 1 if state['selected'] == [wanted] else 0
            if not allow_switch or not can_switch(state, retry=retry):
                if allow_switch:
                    last_blocker = 'not offered' if wanted not in state['offered'] else 'selection unstable'
                return settled >= 5

            # A disabled or covered control can already be in the viewport.
            # Recheck mode and hit target together after every wait or wheel.
            target = inspect_target()
            if target is None:
                return False
            if target.get('visible') is True:
                # Dismissing a modal can change the target's parent or hit area
                # while the radio itself still reports the mode as offered.
                if not can_switch(inspect(), retry=retry):
                    return False
                fresh = inspect_target()
                return fresh is not None and fresh.get('visible') is True
            direction, amount = target.get('direction'), target.get('amount')
            if (target.get('visible') is not False or direction not in ('up', 'down') or
                    not isinstance(amount, (int, float)) or not math.isfinite(amount) or amount <= 0):
                raise InteractionError('Invalid Uber Eats mode target geometry')
            if scrolls >= 24:
                raise InteractionError('Uber Eats mode control stayed offscreen after 24 scrolls')
            last_blocker = 'offscreen'
            if time.monotonic() < deadline:
                client.scroll(tab, max(1, round(amount)), direction=direction)
                scrolls += 1
                interval = .3
            return False

        if not allow_switch:
            return poll_until(inspect, ready=ready, timeout_s=16, poll_s=.25, max_attempts=64)
        remaining = max(0, deadline - time.monotonic())
        return poll_until(inspect, ready=ready, timeout_s=remaining, poll_s=lambda: interval,
                          max_attempts=math.ceil(remaining / .25) + 1)

    # A slow native click can consume the entire readiness window. Always
    # start a separate verification window after the action returns.
    clicks = timeouts = 0
    for attempt in range(2):
        result = wait_for_mode(allow_switch=True, retry=attempt > 0)
        if not result.ready or result.value['selected'] == [wanted]:
            break
        clicks += 1
        try:
            client.click(tab, selector)
        except (requests.Timeout, requests.HTTPError) as exc:
            if isinstance(exc, requests.HTTPError) and getattr(exc.response, 'status_code', None) != 504:
                raise
            # The browser may already have acted. Only retry a timeout when
            # verification still shows the opposite mode and a fresh target.
            timeouts += 1
            result = wait_for_mode(allow_switch=False)
            if not can_switch(result.value, retry=True):
                break
        else:
            result = wait_for_mode(allow_switch=False)
            break
    if result.ready and result.value['selected'] == [wanted]:
        return result.value

    def summary(field):
        return ','.join(v if v in (wanted, opposite) else 'other' for v in result.value[field][:3]) or 'none'

    raise ModeSelectionFailed(
        f'Uber Eats order mode did not settle to {mode} '
        f'(selected={summary("selected")}, offered={summary("offered")}, '
        f'blocker={last_blocker or "none"}, clicks={clicks}, click_timeouts={timeouts})')


def _scheduled_window(when):
    """Recognize only an explicit day and minute interval, never infer a missing bound."""
    if (not isinstance(when, dict) or when.get('scheduled') is not True
            or when.get('asap', False) is not False
            or when.keys() - {'scheduled', 'date', 'startTime', 'endTime', 'asap'}):
        return None
    day = when.get('date')
    try:
        if date.fromisoformat(day).isoformat() != day:
            return None
    except (TypeError, ValueError):
        return None
    minutes = []
    for bound in ('startTime', 'endTime'):
        value = when.get(bound)
        if isinstance(value, str) and re.fullmatch(r'[0-9]{1,4}', value):
            value = int(value)
        if type(value) is not int:
            return None
        minutes.append(value)
    start, end = minutes
    if 0 <= start < end <= 1440:
        return (day, start, end)
    return None


def _time_evidence(when):
    if isinstance(when, dict) and when.get('asap') is True:
        return 'asap'
    return _scheduled_window(when) or 'unrecognized'


def same_order_time(left, right):
    """Allow equivalent integer and decimal string minutes for scheduled orders only."""
    if any(isinstance(t, dict) and t.get('scheduled') is True for t in (left, right)):
        slot = _scheduled_window(left)
        return slot is not None and slot == _scheduled_window(right)
    return left == right


def _verify_pickup_window(url, requested, loaded):
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    if (query.get('diningMode') != ['PICKUP']
            or any(len(query.get(key, ())) != 1 for key in ('d', 'st', 'et'))):
        raise ScheduledPickupTimeMismatch('page parameters', requested, None)
    page = dict(scheduled=True, date=query['d'][0], startTime=query['st'][0], endTime=query['et'][0])
    if not same_order_time(requested, page):
        raise ScheduledPickupTimeMismatch('page window', requested, page)
    if not same_order_time(requested, loaded):
        raise ScheduledPickupTimeMismatch('store query', requested, loaded)


def bootstrap_context(queries, expected_id, mode):
    if not isinstance(queries, list):
        raise RuntimeError('Uber Eats store bootstrap is unavailable')
    candidates = [q for q in queries if q.get('data', {}).get('uuid') == expected_id
                  and len(q.get('queryKey', [])) >= 3
                  and isinstance(q['queryKey'][1], dict)
                  and q['queryKey'][1].get('storeUuid') == expected_id
                  and q['queryKey'][1].get('diningMode') == mode.upper()]
    if len(candidates) != 1:
        raise RuntimeError('Store bootstrap identity/mode mismatch or ambiguity')
    query = candidates[0]['queryKey']
    global_context = query[2]
    if not isinstance(global_context, dict) or global_context.get('diningMode') != mode.upper():
        raise RuntimeError('Store request and page dining modes disagree')
    body = copy.deepcopy(query[1])
    if not isinstance(body.get('time'), dict) or not body['time']:
        raise RuntimeError('Store request has no explicit order-time context')
    page_time = global_context.get('deliveryTime')
    if not same_order_time(page_time, body['time']):
        if mode == 'pickup' and any(isinstance(t, dict) and t.get('scheduled') is True
                                    for t in (page_time, body['time'])):
            raise ScheduledPickupTimeMismatch('page/store order time', body['time'], page_time)
        raise RuntimeError('Store request and page order times disagree')
    return {'order_mode': mode, 'store_uuid': expected_id, 'request_body': body,
            'query_key': query, 'verification_basis': 'selected_ui_and_reloaded_bootstrap_and_fresh_request'}


def post_read(client, tab, endpoint, body):
    if endpoint not in ('getStoreV1', 'getMenuItemV1'):
        raise ValueError('Unsupported read endpoint')
    expression = r'''(async()=>{
      let r;
      try{r=await fetch('/_p/api/ENDPOINT',{method:'POST',headers:{'content-type':'application/json','x-csrf-token':'x'},credentials:'include',body:JSON.stringify(BODY),signal:AbortSignal.timeout(25000)});}
      catch(e){return {read_error:e.name==='AbortError'||e.name==='TimeoutError'?'request_timeout':'network_fetch_error'};}
      try{return {http_status:r.status,body:await r.json()};}
      catch(e){return {http_status:r.status,read_error:e.name==='AbortError'||e.name==='TimeoutError'?'request_timeout':'response_not_json'};}
    })()'''
    try:
        result = client.evaluate(tab, expression.replace('ENDPOINT', endpoint).replace('BODY', json.dumps(body)))
    except requests.RequestException as error:
        raise CaptureReadError(endpoint+' browser transport failure',kind='browser_transport_error',
                               retryable=True,recovery_required=True) from error
    if not isinstance(result,dict):
        raise CaptureReadError(endpoint+' invalid browser result',kind='invalid_browser_response',
                               retryable=True,recovery_required=True)
    status=result.get('http_status')
    if result.get('read_error') in ('network_fetch_error','request_timeout') and status in (None,200):
        raise CaptureReadError(endpoint+' '+result['read_error'],kind=result['read_error'],retryable=True,http_status=status)
    if type(status) is not int or status!=200:
        raise CaptureReadError(endpoint+' HTTP failure',kind='http_error',http_status=status,
                               retryable=type(status) is int and (status in (408,429) or status>=500))
    if result.get('read_error'):
        raise CaptureReadError(endpoint+' response was not JSON',kind='response_not_json',http_status=status)
    payload = result.get('body')
    if not isinstance(payload, dict) or payload.get('status') != 'success' or not isinstance(payload.get('data'), dict):
        raise CaptureReadError(endpoint+' returned an unsuccessful/missing data payload',
                               kind='unsuccessful_payload',http_status=status)
    return {'endpoint': endpoint, 'request_body': copy.deepcopy(body), 'response': result}


def _confirmed_pickup(store):
    modes = store.get('supportedDiningModes')
    return (isinstance(modes, list) and all(isinstance(m, dict) for m in modes)
            and [m.get('mode') for m in modes if m.get('isSelected') is True] == ['PICKUP']
            and [m.get('isAvailable') for m in modes if m.get('mode') == 'PICKUP'] == [True])


def read_store(client, tab, context):
    if context['request_body'].get('diningMode') != context['order_mode'].upper():
        raise RuntimeError('Store request mode mismatch')
    state = client.evaluate(tab, MODE_STATE_JS)
    if not isinstance(state, dict) or state.get('selected') != [context['order_mode'].upper()]:
        raise RuntimeError('UI order mode changed during capture')
    summary = state.get('pickup_summary')
    scheduled_pickup = (context['order_mode'] == 'pickup'
                        and context.get('verification_basis') == 'closed_store_scheduled_fallback')
    if summary or scheduled_pickup:
        # The scheduled fallback constructs a request, and a summary has no
        # native checked state. Both need an independent check of the page's
        # actual order time before any request is sent.
        if (context['order_mode'] != 'pickup' or store_id_from_url(state['url']) != context['store_uuid']
                or state.get('ordering_banner')):
            raise ModeSelectionFailed('Uber Eats pickup summary context mismatch')
        queries = client.evaluate(tab, BOOTSTRAP_JS)
        loaded = bootstrap_context(queries, context['store_uuid'], 'pickup')
        when = context['request_body']['time']
        if summary == 'estimate' and scheduled_pickup:
            raise ScheduledPickupTimeMismatch('live estimate', when, None)
        if summary == 'scheduled' or scheduled_pickup:
            _verify_pickup_window(state['url'], when, loaded['request_body']['time'])
        elif loaded['request_body']['time'] != when:
            raise ModeSelectionFailed('Uber Eats pickup summary time mismatch')
        store = next(q['data'] for q in queries if q['queryKey'] == loaded['query_key']
                     and q['data'].get('uuid') == context['store_uuid'])
        if (summary or 'supportedDiningModes' in store) and not _confirmed_pickup(store):
            raise ModeSelectionFailed('Uber Eats pickup summary lacks matching selection')
    result = post_read(client, tab, 'getStoreV1', context['request_body'])
    store = result['response']['body']['data']
    if store.get('uuid') != context['store_uuid']:
        raise RuntimeError('Store response identity mismatch')
    if (summary or (scheduled_pickup and 'supportedDiningModes' in store)) and not _confirmed_pickup(store):
        raise ModeSelectionFailed('Uber Eats pickup summary changed during capture')
    if summary:
        result['pickup_summary'] = summary
    if state.get('ordering_banner') and store_id_from_url(state['url']) == context['store_uuid']:
        result['ordering_banner'] = state['ordering_banner']
    return result


def ordering_notice(store, mode, observed_at, *, banner=None):
    """Report the storefront at observation time, independently of menu readability."""
    message = ' '.join(str(store.get('closedMessage') or '').split())
    general = r'(?:not accepting (?:online )?orders(?: right now)?|currently unavailable)[.!]?'
    if banner and re.fullmatch(general, banner, re.I):
        message = banner
    if re.fullmatch(general, message, re.I):
        reason = 'not_accepting_orders'
    elif re.fullmatch(mode + r' (?:not available|unavailable)[.!]?', message, re.I):
        reason = mode + '_unavailable'
    else:
        return None
    result = {'availability': reason, 'banner': message, 'order_mode': mode,
              'observed_at': observed_at.isoformat()}
    try:
        specs = json.loads(store.get('metaJson') or '{}').get('openingHoursSpecification')
    except (ValueError, TypeError, AttributeError):
        specs = None
    if isinstance(specs, dict):
        specs = [specs]
    hours = hours_observation(specs if isinstance(specs, list) else [], observed_at, 'restaurant_json_ld')
    tagline = str(store.get('workingHoursTagline') or '').strip()
    if hours['status'] == 'unknown' and re.fullmatch(r'Open (?:24 hours|until .+)', tagline, re.I):
        hours.update(source='workingHoursTagline', tagline=tagline, status='within_listed_hours')
    mark_temporary_closure(result, hours)
    return result


def failed_mode_notice(client, tab, url, mode, observed_at):
    """One status-only read after a stuck switch. Never certify its prices."""
    if client.route_verified is not True:
        return None
    expected = store_id_from_url(url)
    state = client.evaluate(tab, MODE_STATE_JS)
    if store_id_from_url(state.get('url', '')) != expected:
        return None
    if (mode == 'pickup' and state.get('pickup_disabled') in ('disabled_attribute', 'not_allowed_cursor')
            and 'PICKUP' not in state['offered'] and 'PICKUP' not in state['selected']
            and not state.get('ordering_banner')):
        # A disabled switch is time-specific. Leave the scheduled check
        # eligible if the store is outside its listed hours.
        return {'availability': 'pickup_disabled', 'order_mode': mode,
                'banner': 'Pickup control disabled', 'evidence': state['pickup_disabled'],
                'observed_at': observed_at.isoformat()}
    if state.get('selected') == [] and state.get('offered') == []:
        # Disabled stores can remove both controls. Only the visible, store-wide
        # notice is evidence. Without hours we cannot infer a temporary closure.
        return ordering_notice({}, mode, observed_at, banner=state.get('ordering_banner'))
    other = 'delivery' if mode == 'pickup' else 'pickup'
    if state.get('selected') != [other.upper()]:
        return None
    context = bootstrap_context(client.evaluate(tab, BOOTSTRAP_JS), expected, other)
    body = dict(context['request_body'], diningMode=mode.upper())
    response = post_read(client, tab, 'getStoreV1', body)
    store = response['response']['body']['data']
    if store.get('uuid') == expected:
        return ordering_notice(store, mode, observed_at, banner=state.get('ordering_banner'))
    return None


DELIVERY_RANGE_JS = r'''(() => {
 const card = document.querySelector('[data-testid^="store-item-"]');
 if (!card) return false;
 const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
 while (texts.nextNode()) {
   const e = texts.currentNode.parentElement;
   if (e === card || card.contains(e)) break;
   if (/^too far to deliver[.!]?$/i.test(texts.currentNode.textContent.trim()) &&
       !e.closest('[data-testid^="store-item-"],[role="dialog"],footer,nav,[aria-hidden="true"]') &&
       e.getClientRects().length && getComputedStyle(e).visibility === 'visible') return true;
 }
 return false;
})()'''


def delivery_catalog_source(client, tab, url):
    """Identify a delivery menu at an out-of-range pin, without claiming orderability."""
    if client.route_verified is not True:
        return None
    expected = store_id_from_url(url)
    state = client.evaluate(tab, MODE_STATE_JS)
    if (state.get('ordering_banner') or state.get('pickup_summary')
            or state.get('offered') not in ([], ['DELIVERY'])
            or state.get('selected') not in ([], ['DELIVERY'])
            or store_id_from_url(state['url']) != expected
            or client.evaluate(tab, DELIVERY_RANGE_JS) is not True):
        return None
    queries = client.evaluate(tab, BOOTSTRAP_JS)
    context = bootstrap_context(queries, expected, 'delivery')
    context['verification_basis'] = 'delivery_catalog_at_out_of_range_pin'
    store = next(q['data'] for q in queries if q['queryKey'] == context['query_key']
                 and q['data'].get('uuid') == expected)
    if any(m.get('mode') == 'PICKUP' and (m.get('isAvailable') or m.get('isSelected'))
           for m in store.get('supportedDiningModes') or []):
        return None
    return context, store


def verified_context(client, tab, url, mode, dismiss):
    expected = store_id_from_url(url)
    select_mode(client, tab, mode, dismiss)
    # Embedded scripts are snapshots of the original navigation. Reload the
    # selected UI URL to get an acknowledged current mode/time, not stale state.
    client.refresh(tab)
    client.wait(tab, 1000)
    select_mode(client, tab, mode, dismiss)
    queries = client.evaluate(tab, BOOTSTRAP_JS)
    context = bootstrap_context(queries, expected, mode)
    result = read_store(client, tab, context)
    return context, result


def read_bootstrap_store(queries, expected_id, *, preferred_mode=None):
    """Find a getStoreV1 bootstrap entry for expected_id without certifying its mode."""
    if not isinstance(queries, list):
        return None, None
    matches = [
        q for q in queries
        if isinstance(q, dict)
        and isinstance(q.get('data'), dict)
        and q['data'].get('uuid') == expected_id
        and isinstance(q.get('queryKey'), list)
        and len(q['queryKey']) >= 3
        and isinstance(q['queryKey'][1], dict)
        and q['queryKey'][1].get('storeUuid') == expected_id
    ]
    if not matches:
        return None, None
    if preferred_mode:
        for q in matches:
            if q['queryKey'][1].get('diningMode') == preferred_mode.upper():
                return q, q['data']
    return matches[0], matches[0]['data']


def is_closed_outside_hours(store, mode, observed_at, *, timezone_name='America/Detroit', banner=None):
    """Return (True, reason) only when the storefront is closed outside posted hours.

    Explicitly returns False for pickup_unavailable/delivery_unavailable and for
    temporarily_closed pauses during listed open hours.
    """
    if not isinstance(store, dict):
        return False, 'missing_store'
    notice = ordering_notice(store, mode, observed_at, banner=banner)
    if notice:
        if notice.get('availability') == mode + '_unavailable':
            return False, mode + '_unavailable'
        if notice.get('operating_status') == 'temporarily_closed':
            return False, 'temporarily_closed'
    hours_within = is_ubereats_within_hours(
        store.get('hours'), reference_now=observed_at, timezone_name=timezone_name
    )
    if hours_within is True:
        return False, 'within_listed_hours'
    if hours_within is False:
        return True, 'outside_store_hours'
    if notice and (notice.get('hours_observation') or {}).get('status') == 'outside_listed_hours':
        return True, 'outside_jsonld_hours'
    closed_msg = ' '.join(str(store.get('closedMessage') or '').split())
    if (store.get('isOpen') is False and closed_msg
            and not re.fullmatch(mode + r' (?:not available|unavailable)[.!]?', closed_msg, re.I)
            and re.search(r'\b(?:opens?|closed|available)\b', closed_msg, re.I)):
        return True, 'closed_message_outside_hours'
    return False, 'not_confirmed_closed'


def scheduled_closed_fallback(client, tab, url, mode, dismiss, *, observed_at, timezone_name='America/Detroit'):
    """Switch a closed storefront to its next open scheduled slot and verify mode + inventory.

    Never overrides delivery-only / pickup_unavailable storefronts or temporary
    pauses within posted open hours. Requires verified proxy egress.
    """
    if client.route_verified is not True:
        return None
    expected = store_id_from_url(url)
    state = client.evaluate(tab, MODE_STATE_JS)
    if not isinstance(state, dict) or store_id_from_url(state.get('url', '')) != expected:
        return None
    boot_query, boot_store = read_bootstrap_store(client.evaluate(tab, BOOTSTRAP_JS), expected, preferred_mode=mode)
    if boot_store is None:
        return None
    closed_ok, closed_reason = is_closed_outside_hours(
        boot_store, mode, observed_at, timezone_name=timezone_name, banner=state.get('ordering_banner')
    )
    if not closed_ok:
        return None
    slot = ubereats_next_open_window(
        boot_store.get('hours'), reference_now=observed_at, timezone_name=timezone_name
    )
    if slot is None:
        return None
    sched_url = build_ubereats_scheduled_url(url, slot['date'], slot['start_min'], slot['end_min'], mode=mode)
    client._post(f'/tabs/{tab}/navigate', {'url': sched_url})
    client.wait(tab, 1500)
    dismiss(client, tab)
    try:
        select_mode(client, tab, mode, dismiss)
    except ModeSelectionFailed as exc:
        # An after-hours page can first show only the next opening time,
        # then show a store-wide refusal on the scheduled page.
        notice = failed_mode_notice(client, tab, url, mode, observed_at)
        if notice:
            raise ScheduledOrderingUnavailable(f"Uber Eats {mode}: {notice['banner']}", notice) from exc
        raise
    sched_time = {
        'scheduled': True,
        'date': slot['date'],
        'startTime': int(slot['start_min']),
        'endTime': int(slot['end_min']),
    }
    fresh_query, _ = read_bootstrap_store(client.evaluate(tab, BOOTSTRAP_JS), expected, preferred_mode=mode)
    base_query = fresh_query or boot_query
    base_body = copy.deepcopy(base_query['queryKey'][1]) if isinstance(base_query, dict) else {}
    base_global = copy.deepcopy(base_query['queryKey'][2]) if (isinstance(base_query, dict) and isinstance(base_query['queryKey'][2], dict)) else {}
    request_body = {
        **base_body,
        'storeUuid': expected,
        'diningMode': mode.upper(),
        'time': sched_time,
    }
    global_ctx = {
        **base_global,
        'diningMode': mode.upper(),
        'deliveryTime': copy.deepcopy(sched_time),
    }
    context = {
        'order_mode': mode,
        'store_uuid': expected,
        'request_body': request_body,
        'query_key': ['getStoreV1', copy.deepcopy(request_body), global_ctx],
        'verification_basis': 'closed_store_scheduled_fallback',
        'scheduled_fallback': dict(slot),
        'scheduled_url': sched_url,
        'closed_fallback_reason': closed_reason,
    }
    result = read_store(client, tab, context)
    sched_store = result['response']['body']['data']
    sched_notice = ordering_notice(sched_store, mode, observed_at, banner=result.get('ordering_banner'))
    if sched_notice:
        raise ScheduledOrderingUnavailable(f"Uber Eats {mode}: {sched_notice['banner']}", sched_notice)
    sections, _ = inventory(sched_store, mode)
    if not sections:
        return None
    return context, result


def finite_price(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _matches_top_menu(store, sections, missing):
    """JSON-LD describes the default menu only. Use its names and counts, never prices."""
    top = [m['uuid'] for m in store['sections'] if m.get('isTop') is True]
    if len(top) != 1 or any(menu != top[0] for menu, _ in missing):
        return False
    expected = Counter((s['name'], tuple(sorted(i['name'] for i in s['items'])))
                       for s in sections if s['menu_uuid'] == top[0])
    try:
        metadata = json.loads(store['metaJson'])['hasMenu']['hasMenuSection']
        observed = Counter((html.unescape(s['name']).strip(),
                            tuple(sorted(html.unescape(i['name']).strip() for i in s['hasMenuItem'])))
                           for s in metadata if s['name'].strip().casefold() != 'featured items')
    except (TypeError, ValueError, AttributeError, KeyError):
        return False
    return bool(expected) and expected == observed


def _message_only(section):
    payload = section.get('payload')
    return (section.get('type') == 'EATER_MESSAGE' and isinstance(payload, dict)
            and set(payload) == {'type', 'eaterMessagingPayload'}
            and payload['type'] == 'eaterMessagingPayload'
            and isinstance(payload['eaterMessagingPayload'], dict)
            and isinstance(payload['eaterMessagingPayload'].get('eaterMessage'), dict)
            and '"catalogItems"' not in json.dumps(payload))


def _duplicate_offer_cards(section, store_id, menu_id, items):
    """A storefront offer is an extra placement only when every action links back to this menu."""
    if section.get('type') != 'AD_CANVAS' or not store_id or not menu_id:
        return False
    try:
        payload = section['payload']
        if (set(payload) != {'type', 'adCanvasPayload'} or payload['type'] != 'adCanvasPayload'
                or set(payload['adCanvasPayload']) != {'adsExperimentalStorePayload'}
                or '"catalogItems"' in json.dumps(payload)):
            return False
        ad = payload['adCanvasPayload']['adsExperimentalStorePayload']
        header, cards = ad['parent'], ad['children']
        if (set(ad) != {'parent', 'children'} or header['template'] != 'STOREFRONT_SECTION_HEADER'
                or header['additionalTrackingData']['catalogSectionUUID'] != section['catalogSectionUUID']
                or not isinstance(cards, list) or not cards):
            return False
        offers = {}
        declared = {i['platform_item_id'] for i in items}
        for card in cards:
            action = urlsplit(card['actionUrl'])
            ids = parse_qs(action.query, keep_blank_values=True)
            item_id, = ids['itemUUID']
            if (card['template'] != 'STOREFRONT_OFFERS_CARD'
                    or (action.scheme, action.netloc, action.path) != ('ubereats', 'store', '/browse')
                    or ids['storeUUID'] != [store_id] or ids['sectionUUID'] != [menu_id]
                    or item_id not in declared):
                return False
            for tag in card.get('tags') or []:
                if tag.get('state') == 'ACTIVE' and isinstance(tag.get('text'), str):
                    offers.setdefault(item_id, set()).add(tag['text'])
    except (KeyError, TypeError, AttributeError, ValueError):
        return False
    # Preserve promotion labels separately from the regular card's base price.
    for item in items:
        if labels := offers.get(item['platform_item_id']):
            item['offer_labels'] = sorted(labels.union(item.get('offer_labels', [])))
    return True


def inventory(store, mode):
    """Only declared menu sections; ignore recommendation catalogs outside them."""
    errors = []
    result = []
    expected = set()
    seen_sections = set()
    if store.get('shouldRenderAllItems') is not True:
        errors.append('server_does_not_confirm_all_items_loaded')
    paging = store.get('catalogSectionPagingInfo')
    if not isinstance(paging, dict) or any(v for k, v in paging.items() if k != 'isFirstPage'):
        errors.append('unknown_or_pending_store_pagination')
    menus = store.get('sections')
    catalogs = store.get('catalogSectionsMap')
    if not isinstance(menus, list) or not menus or not isinstance(catalogs, dict):
        raise RuntimeError('Store inventory is missing declared menus/catalogs')
    submap = store.get('subsectionsMap') if isinstance(store.get('subsectionsMap'), dict) else {}
    omitted_empty_menus = []
    for menu in menus:
        menu_id = menu.get('uuid')
        declared = menu.get('subsectionUuids')
        sections = catalogs.get(menu_id)
        if not isinstance(declared, list) or not isinstance(sections, list):
            if (isinstance(declared, list) and sections is None
                    and menu.get('isTop') is not True
                    and all(sid not in submap for sid in declared)):
                omitted_empty_menus.append({
                    'menu_uuid': str(menu_id),
                    'title': menu.get('title'),
                    'subtitle': menu.get('subtitle'),
                    'subsection_uuids': [str(sid) for sid in declared],
                })
            errors.append('missing_declared_menu:' + str(menu_id));continue
        mapped = {s.get('catalogSectionUUID'): s for s in sections if isinstance(s, dict)}
        if len(mapped) != len(sections):errors.append('duplicate_catalog_section_ids')
        for sid in declared:
            expected.add((menu_id, sid))
            section = mapped.get(sid)
            if not section:
                errors.append('missing_category:' + str(sid));continue
            seen_sections.add((menu_id, sid))
            payload = section.get('payload', {})
            if payload.get('type') != 'standardItemsPayload':
                errors.append('unsupported_category_payload:' + str(sid));continue
            data = payload.get('standardItemsPayload')
            if not isinstance(data, dict) or data.get('sectionUUID') != menu_id:
                errors.append('category_identity_mismatch:' + str(sid));continue
            title = data.get('title', {}).get('text')
            if not isinstance(title, str) or not title.strip():
                errors.append('missing_category_title:' + str(sid));continue
            if data.get('paginationEnabled') is not False:
                errors.append('category_paginated_or_unknown:' + str(sid))
            entries = data.get('catalogItems')
            if not isinstance(entries, list):
                errors.append('missing_category_items:' + str(sid));continue
            if title.strip().casefold() == 'featured items':
                continue
            parsed = []
            seen_ids = set()
            for item in entries:
                identity = item.get('uuid')
                if (not isinstance(identity, str) or not identity or identity in seen_ids
                        or item.get('sectionUuid') != menu_id or item.get('subsectionUuid') != sid
                        or not isinstance(item.get('title'), str) or not item['title'].strip()
                        or not finite_price(item.get('price'))):
                    errors.append('invalid_or_duplicate_item:' + str(identity));continue
                seen_ids.add(identity)
                parsed.append({'platform_item_id': identity, 'name': item['title'],
                               'description': item.get('itemDescription') or '',
                               'price_minor_units': item['price'],
                               'price': str(Decimal(str(item['price'])) / 100),
                               'price_text': item.get('priceTagline', {}).get('text'),
                               'currency': store.get('currencyCode'), 'order_mode': mode,
                               'section_uuid': menu_id, 'subsection_uuid': sid,
                               'has_customizations': item.get('hasCustomizations'),
                               'is_available': item.get('isAvailable'), 'is_sold_out': item.get('isSoldOut')})
            result.append({'name': title.strip(), 'platform_section_id': sid, 'menu_uuid': menu_id, 'items': parsed})
        extra = {sid for sid in set(mapped) - set(declared) if not _message_only(mapped[sid])}
        if extra:
            items = [i for s in result if s['menu_uuid'] == menu_id for i in s['items']]
            extra = {sid for sid in extra if not _duplicate_offer_cards(mapped[sid], store.get('uuid'), menu_id, items)}
        if extra:errors.append('undeclared_catalog_sections:' + ','.join(sorted(extra)))
    count = sum(len(s['items']) for s in result)
    if not count:errors.append('empty_inventory')
    if not store.get('currencyCode'):errors.append('missing_currency')
    checks = {'complete': not errors, 'errors': sorted(set(errors)), 'item_occurrences': count,
                    'unique_item_ids': len({i['platform_item_id'] for s in result for i in s['items']}),
                    'declared_categories': len(expected), 'loaded_categories': len(seen_sections)}
    # Dangling/stripped category or secondary-menu UUIDs (e.g. alcohol categories
    # omitted from catalogSectionsMap and subsectionsMap) stay incomplete until
    # all loaded menus have been independently traversed with exact DOM coverage.
    missing = expected - seen_sections
    missing_menu_ids = sorted(m['menu_uuid'] for m in omitted_empty_menus)
    only_reconcilable_missing = (
        bool(errors)
        and all(
            e.startswith('missing_category:')
            or (e.startswith('missing_declared_menu:') and e.split(':', 1)[1] in missing_menu_ids)
            for e in errors
        )
    )
    top_ids = [m.get('uuid') for m in menus if m.get('isTop') is True]
    top_id = top_ids[0] if len(top_ids) == 1 else None
    missing_top = {(m, s) for m, s in missing if m == top_id}
    missing_secondary = {(m, s) for m, s in missing if m != top_id}
    secondary_absent_from_submap = all(s not in submap for _, s in missing_secondary)
    if (only_reconcilable_missing
            and top_id is not None
            and (not missing_secondary or secondary_absent_from_submap)
            and _matches_top_menu(store, result, missing_top)):
        if missing:
            checks['declaration_only_candidates'] = sorted(sid for _, sid in missing)
        if omitted_empty_menus:
            checks['declaration_only_menu_candidates'] = missing_menu_ids
            checks['omitted_empty_menus'] = omitted_empty_menus
    return result, checks


def signature(sections):
    return sorted((s['menu_uuid'], s['platform_section_id'], i['platform_item_id'], i['name'],
                   str(i['price_minor_units']), i['description'], i['currency'],
                   i['is_available'], i['is_sold_out'], i['has_customizations'])
                  for s in sections for i in s['items'])


def check_coverage(sections, cards):
    expected = {(s['name'], i['platform_item_id']) for s in sections for i in s['items']}
    observed = {(c.get('section_name'), c.get('item_id')) for c in cards}
    missing = sorted(expected - observed)
    known = {i['platform_item_id'] for s in sections for i in s['items']}
    unexpected = sorted({c['item_id'] for c in cards if c.get('item_id')} - known)
    return {'complete': not missing and not unexpected,
            'missing_occurrences': [{'category': s, 'item_id': i} for s, i in missing],
            'unexpected_item_ids': unexpected}


def attach_ratings(sections, cards):
    by_id = {}
    for card in cards:
        if card.get('item_id'):by_id.setdefault(card['item_id'], []).append(card)
    for section in sections:
        for item in section['items']:
            copies = by_id.get(item['platform_item_id'])
            if not copies:continue
            rating = merge_id_ratings(copies)
            for key in ('like_percent', 'like_review_count', 'like_review_count_text',
                        'like_review_count_kind', 'featured_rank', 'feedback_source', 'feedback_observed_at'):
                if rating.get(key) is not None:item[key] = rating[key]
            item['is_popular'] = bool(rating.get('is_popular'))
            item['in_featured_carousel'] = bool(rating.get('in_featured_carousel'))
            item['ratings_link_method'] = 'item_id'


def normalize_options(data, currency):
    """Validate every returned child branch; retain all raw group/option fields."""
    if not isinstance(data.get('customizationsList'), list):
        raise RuntimeError('Missing modifier tree; not an optionless result')
    if data.get('customizationDetailsItems'):
        raise RuntimeError('Unsupported alternate customization details')
    if not finite_price(data.get('price')):
        raise RuntimeError('Missing/nonfinite item base price')
    groups = []
    def walk(raw_groups, parent_key=None, parent_option=None, path=()):
        if not isinstance(raw_groups, list):raise RuntimeError('Malformed child modifier list')
        seen = set()
        for index, raw in enumerate(raw_groups):
            if not isinstance(raw, dict) or not raw.get('uuid') or not isinstance(raw.get('options'), list):
                raise RuntimeError('Malformed modifier group')
            if not isinstance(raw.get('title'), str) or not raw['title'].strip():
                raise RuntimeError('Missing modifier group title')
            if raw['uuid'] in seen:raise RuntimeError('Duplicate sibling modifier group')
            seen.add(raw['uuid'])
            for bound in ('minPermitted', 'maxPermitted'):
                if not isinstance(raw.get(bound), int) or isinstance(raw[bound], bool) or raw[bound] < 0:
                    raise RuntimeError('Missing/invalid modifier selection bounds')
            # Uber can display "Choose between 1 and 0" with all choices
            # disabled. Preserve that source defect for review without
            # inferring a purchase price or replacing zero with unlimited.
            zero_max_required = raw['minPermitted'] == 1 and raw['maxPermitted'] == 0
            if raw['minPermitted'] > raw['maxPermitted'] and not zero_max_required:
                raise RuntimeError('Inconsistent selection bounds')
            if raw['minPermitted'] and not raw['options']:raise RuntimeError('Required group has no options')
            key = '/'.join((*path, str(index) + ':' + raw['uuid']))
            group = {**copy.deepcopy(raw), 'group_key': key, 'group': raw.get('title'),
                     'platform_group_id': raw['uuid'],
                     'parent_group_key': parent_key, 'parent_option_id': parent_option,
                     'required': raw['minPermitted'] > 0, 'min_select': raw['minPermitted'],
                     'max_select': raw['maxPermitted'], 'options': []}
            if zero_max_required:
                group['selection_bounds_valid'] = False
            groups.append(group)
            option_ids = set()
            for option in raw['options']:
                if (not isinstance(option, dict) or not option.get('uuid') or option['uuid'] in option_ids
                        or not finite_price(option.get('price')) or not isinstance(option.get('childCustomizationList'), list)):
                    raise RuntimeError('Malformed modifier option or unresolved child branch')
                option_ids.add(option['uuid'])
                if (not isinstance(option.get('title'), str) or not option['title'].strip()
                        or not finite_price(option.get('defaultQuantity')) or option['defaultQuantity'] < 0):
                    raise RuntimeError('Missing option title/default quantity')
                parsed = {**copy.deepcopy(option), 'id': option['uuid'], 'platform_option_id': option['uuid'],
                          'name': option.get('title'), 'currency': currency,
                          'price_minor_units': option['price'], 'price_cents': option['price'],
                          'price_unit': 'minor_units', 'price_basis': 'api_price_component'}
                parsed.pop('childCustomizationList')
                before = len(groups)
                walk(option['childCustomizationList'], key, option['uuid'], (*path, key.split('/')[-1], option['uuid']))
                parsed['child_group_keys'] = [g['group_key'] for g in groups[before:] if g['parent_group_key'] == key and g['parent_option_id'] == option['uuid']]
                group['options'].append(parsed)
    walk(data['customizationsList'])
    return groups


def capture_options(client, tab, context, item, allowed_contexts=None):
    body = {'storeUuid': context['store_uuid'], 'sectionUuid': item['section_uuid'],
            'subsectionUuid': item['subsection_uuid'], 'menuItemUuid': item['platform_item_id'],
            'diningMode': context['order_mode'].upper(), 'time': context['request_body']['time'],
            'cbType': 'EATER_ENDORSED', 'isEditFlow': False}
    result = post_read(client, tab, 'getMenuItemV1', body)
    return result, validate_item_response(result, context, item, allowed_contexts)


def validate_item_response(result, context, item, allowed_contexts=None):
    if not isinstance(result, dict):
        raise RuntimeError('Malformed item response receipt')
    body = result.get('request_body') or {}
    if not isinstance(body, dict):
        raise RuntimeError('Malformed item request receipt')
    if (result.get('endpoint') != 'getMenuItemV1' or body.get('storeUuid') != context['store_uuid']
            or body.get('diningMode') != context['order_mode'].upper()
            or body.get('time') != context['request_body']['time']
            or body.get('menuItemUuid') != item['platform_item_id']
            or body.get('sectionUuid') != item['section_uuid'] or body.get('subsectionUuid') != item['subsection_uuid']):
        raise RuntimeError('Item request identity/mode/time mismatch')
    response = result.get('response') or {}
    if not isinstance(response, dict):
        raise RuntimeError('Malformed item response envelope')
    payload = response.get('body') or {}
    if not isinstance(payload, dict):
        raise RuntimeError('Malformed item response body')
    if response.get('http_status') != 200 or payload.get('status') != 'success' or not isinstance(payload.get('data'), dict):
        raise RuntimeError('Unsuccessful cached item response')
    data = payload['data']
    allowed = allowed_contexts or {(item['section_uuid'], item['subsection_uuid'])}
    if (data.get('uuid') != item['platform_item_id']
            or (data.get('sectionUuid'), data.get('subsectionUuid')) not in allowed):
        raise RuntimeError('Item response identity/context mismatch')
    # The store can advertise customizations even for a plain bottled drink.
    # Only an explicit false on the identified detail can override that hint.
    # normalize_options still rejects absent or alternate modifier trees.
    if data.get('customizationsList') == []:
        flag = data.get('hasCustomizations')
        if flag is not False and (flag is not None or item.get('has_customizations')):
            raise RuntimeError('Customization indicator conflicts with empty modifier tree')
    return normalize_options(data, item['currency'])
