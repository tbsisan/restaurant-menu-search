"""Native SpotOn pickup controls and same-session context-bound GETs."""
from datetime import datetime, timedelta
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

import requests

from menu_browser_interactions import InteractionError, dismiss_blockers, owned_dialog, close_dialog, poll_until, scroll_into_view
from spoton_contract import (SOURCE_SCHEMA, IDENTITY_KEYS, SpotOnContractError, validate_identity,
                             validate_context, verify_fulfillment, validate_request)
from spoton_data import decode_source, parse_location_settings


class SpotOnBrowserError(SpotOnContractError):
    pass


class SpotOnRequestError(SpotOnBrowserError):
    def __init__(self, status, reference):
        self.status, self.reference = status, reference
        super().__init__('source_request_failed')


# Explicit projection excludes payment keys, cookies, email and signed assets.
SETUP = r'''(() => { /* SPOTON_SETUP_V1 */
 const n=document.getElementById('__NEXT_DATA__');if(!n)return null;
 let p;try{p=JSON.parse(n.textContent).props.pageProps;}catch(_){return null;}
 const pick=(o,keys)=>Object.fromEntries(keys.filter(k=>o&&k in o).map(k=>[k,o[k]]));
 const m=p.merchantData,d=p.dehydratedState?.queries?.find(q=>q.queryKey?.[0]==='location-app-enabled-status')?.state?.data;
 if(!m||!d){
  const queries=p.dehydratedState?.queries||[],business=queries.find(q=>q.queryKey?.[0]==='businessLocation')?.state?.data;
  if(business?.blid)return {surface:'location_menu_v1',url:location.href,observed_at:new Date().toISOString(),
   location:pick(business,['blid','name','address','posKind','isPickupAvailable','isScheduledOrderingAvailable','schedule','timezone'])};
  const merchant=queries.find(q=>q.queryKey?.[0]==='merchant')?.state?.data;
  if(merchant?.isOrderingAvailable===false&&location.pathname.endsWith('/ordering-unavailable')&&document.body.innerText.includes('Online ordering not available.'))
   return {surface:'ordering_unavailable',url:location.href,observed_at:new Date().toISOString(),
    merchant:pick(merchant,['id','merchantId','businessLocation','name','orgName','street1','city','state','isOrderingAvailable'])};
  return null;
 }
 let ld=null;for(const s of document.querySelectorAll('script[type="application/ld+json"]')){
  try{const v=JSON.parse(s.textContent);if(v['@type']==='Restaurant')ld=v;}catch(_){}
 }
 return {url:location.href,observed_at:new Date().toISOString(),
 merchantData:pick(m,['id','merchantId','businessLocation','name','orgName','street1','city','state','zip','locationTimezone',
 'hoursOfOperation','pickupOrderType','orderTypeIds','pickupLeadTimeMinutes','maxOrderDaysOut','asapOnly','isOrderingAvailable']),
 digital_location:pick(d,['blid','name','address','timezone','schedule','firstAvailableReadyAt','isPickupAvailable',
 'pickupMenuId','isOpen','isScheduledOrderingAvailable','maxDaysOut']),
 jsonld:pick(ld,['@type','@id','name','alternateName','address']),
 recommendations:p.dehydratedState?.queries?.find(q=>q.queryKey?.[0]==='item-recommendations-for-you')?.state?.data||[]};
})()'''

STATE = r'''(() => { /* SPOTON_STATE_V1 */
 const visible=e=>!!e&&e.getBoundingClientRect().height>0&&getComputedStyle(e).visibility!=='hidden'&&!e.closest('[aria-hidden="true"],[inert]');
 let p=null;try{p=JSON.parse(document.getElementById('__NEXT_DATA__')?.textContent).props.pageProps;}catch(_){}
 const dialogs=[...document.querySelectorAll('[role="dialog"]')].filter(e=>visible(e)&&e.innerText.trim()&&!e.querySelector('[role="dialog"]'));
 const picker=dialogs.find(e=>e.getAttribute('aria-label')==='Pickup time');
 const select=picker?.querySelector('[data-testid="time-dropdown"]');
 const lead=document.querySelector('[data-testid="lead-time"]');
 return {url:location.href,observed_at:new Date().toISOString(),
 identity:p?.merchantData?{merchant_id:p.merchantData.merchantId,location_id:p.merchantData.id,business_alias:p.merchantData.businessLocation?.alias}:null,
 body_header:document.body.innerText.slice(0,2000),lead_time:lead?{text:lead.innerText.trim(),aria:lead.getAttribute('aria-label')}:null,
 modes:[...document.querySelectorAll('input[type="radio"]')].filter(e=>['pickup','delivery'].includes(e.value)).map(e=>({value:e.value,checked:e.checked,disabled:e.disabled})),
 dialogs:dialogs.map(e=>({label:e.getAttribute('aria-label'),text:e.innerText.slice(0,12000),
 buttons:[...e.querySelectorAll('button')].filter(visible).map(b=>({text:b.innerText.trim(),aria:b.getAttribute('aria-label'),disabled:b.disabled}))})),
 selected_time:select?.value||null,time_options:select?[...select.options].map(o=>({value:o.value,text:o.textContent,disabled:o.disabled})):[],
 pickup_time_modes:picker?[...picker.querySelectorAll('input[type="radio"]')].map(e=>({value:e.value,checked:e.checked,disabled:e.disabled})):[],
 api_urls:performance.getEntriesByType('resource').map(e=>e.name).filter(u=>u.startsWith('https://order.spoton.com/api/merchants/')&&/\/(?:menu-groups|menu-items)\b/.test(u)).slice(-60),
 challenge:/verify you are human|checking your browser|access denied|proxy server is refusing/i.test(document.title+' '+document.body.innerText.slice(0,1600))};
})()'''


def _instant(value):
    try:
        when = datetime.fromisoformat(value)
        if when.utcoffset() is None:
            raise ValueError()
        return when
    except (ValueError, TypeError):
        raise SpotOnBrowserError('unverified_schedule') from None


def _clean(value):
    return ' '.join(value.split()).casefold()


def _lead_resolved(state):
    text = (state.get('lead_time') or {}).get('text', '')
    return bool(re.search(r'\basap\b|as soon as possible|\bat \d{1,2}:\d{2} [AP]M\b', text, re.I))


def native_time_label(when, observed_at, zone):
    target = _instant(when).astimezone(ZoneInfo(zone)); actual = _instant(observed_at).astimezone(ZoneInfo(zone))
    day = 'Today' if target.date() == actual.date() else 'Tomorrow' if target.date() == actual.date() + timedelta(days=1) else target.strftime('%A')
    return f"{day} at {target.strftime('%-I:%M %p')}"


def observation_from_state(state, identity, context):
    validate_identity(identity, state.get('url')); validate_context(context)
    binding = state.get('identity') or {}; lead = state.get('lead_time') or {}
    mode = [row['value'] for row in state.get('modes', []) if row.get('checked') is True]
    if (state.get('challenge') or state.get('dialogs') or mode != ['pickup']
            or any(binding.get(k) != identity[k] for k in ('merchant_id', 'location_id', 'business_alias'))
            or any(_clean(identity[k]) not in _clean(state.get('body_header', '')) for k in ('street_address', 'city'))):
        raise SpotOnBrowserError('fulfillment_context_changed')
    asap = bool(re.search(r'\basap\b|as soon as possible', lead.get('text', ''), re.I))
    if context['schedule']['kind'] == 'asap':
        if not asap or _instant(context['order_at']).date() != _instant(state['observed_at']).astimezone(ZoneInfo(context['timezone'])).date():
            raise SpotOnBrowserError('unsupported_asap_context')
    elif asap or _clean(lead.get('text', '')) != _clean(native_time_label(context['order_at'], state['observed_at'], context['timezone'])):
        raise SpotOnBrowserError('fulfillment_context_changed')
    return {'context': context, 'confirmed': True, 'basis': 'native_and_api', 'fulfillment_blocked': False,
            'selected_mode': 'pickup', 'merchant_id': identity['merchant_id'], 'location_id': identity['location_id'],
            'order_type_id': context['order_type_id'], 'native_schedule_kind': context['schedule']['kind'],
            'accepted_order_at': context['order_at'], 'observed_at': state['observed_at']}


def derive_setup(bootstrap, type_packet, native, *, requested=None, selection=None, expected_identity=None):
    location = parse_location_settings(bootstrap['merchantData'], bootstrap['digital_location'], bootstrap['jsonld'],
                                       source_url=bootstrap['url'], expected_identity=expected_identity)
    identity = location['restaurant']; code = location['pickup_order_type_id']; zone = location['timezone']
    pickup = decode_source(type_packet['body'])
    if not isinstance(pickup, dict) or pickup.get('id') != code or pickup.get('code') != 'pickup':
        raise SpotOnBrowserError('pickup_order_type_mismatch')
    lead = (native.get('lead_time') or {}).get('text', '')
    asap = bool(re.search(r'\basap\b|as soon as possible', lead, re.I))
    candidates = []
    if pickup.get('asapOrderDateTime') is not None:
        candidates.append(_instant(pickup['asapOrderDateTime']))
    for url in native.get('api_urls', []):
        p = urlsplit(url); q = parse_qs(p.query)
        if p.scheme == 'https' and p.netloc == 'order.spoton.com' and p.path == f"/api/merchants/{identity['merchant_id']}/menu-groups" and q.get('orderTypeId') == [code] and len(q.get('orderDateTime', [])) == 1:
            candidates.append(_instant(q['orderDateTime'][0]))
    if selection is not None:
        if (selection.get('input_method') != 'native_click_keyboard' or selection.get('selected_value') not in selection.get('enabled_options', [])
                or selection.get('selected_date') != _instant(selection.get('selected_value')).astimezone(ZoneInfo(zone)).date().isoformat()):
            raise SpotOnBrowserError('unverified_schedule_selection')
        candidates.append(_instant(selection['selected_value']))
    if asap:
        candidates = [_instant(pickup.get('asapOrderDateTime'))]
    else:
        candidates = [t for t in candidates if _clean(native_time_label(t.isoformat(), native['observed_at'], zone)) == _clean(lead)]
    distinct = {t.astimezone(ZoneInfo(zone)).isoformat() for t in candidates}
    if len(distinct) != 1:
        raise SpotOnBrowserError('unverified_schedule')
    when = distinct.pop()
    if requested == 'asap' and not asap:
        raise SpotOnBrowserError('asap_unavailable')
    if requested not in (None, 'asap') and _instant(when) != _instant(requested):
        raise SpotOnBrowserError('schedule_mismatch')
    context = {key: identity[key] for key in IDENTITY_KEYS}
    context.update(source_schema=SOURCE_SCHEMA, order_mode='pickup', order_type_id=code, menu_key='served_pickup_catalog', currency='USD',
                   timezone=zone, capture_date=_instant(type_packet['started_at']).astimezone(ZoneInfo(zone)).date().isoformat(), order_at=when,
                   schedule={'kind': 'asap'} if asap else {'kind': 'scheduled', 'requested_for': when})
    validate_context(context)
    before = observation_from_state(type_packet['native_before'], identity, context)
    after = observation_from_state(type_packet['native_after'], identity, context)
    verify_fulfillment(context, before, after, request_started_at=type_packet['started_at'], request_finished_at=type_packet['finished_at'])
    observation_from_state(native, identity, context)
    return location, context


class SpotOnBrowser:
    def __init__(self, client, tab, save, pacing, *, source_url, expected_identity=None):
        self.client, self.tab, self.save, self.pacing = client, tab, save, pacing
        self.source_url, self.expected_identity = source_url, expected_identity
        self.identity = self.location = self.context = None
        self.actions = []

    def state(self):
        state = self.client.evaluate(self.tab, STATE)
        if state.get('challenge'):
            raise SpotOnBrowserError('browser_access_blocked')
        return state

    def checked_state(self):
        state = self.state()
        if self.context is not None:
            observation_from_state(state, self.identity, self.context)
        return state

    def wait(self, ready, reason):
        result = poll_until(self.state, ready=ready, timeout_s=18, poll_s=.4, max_attempts=46)
        if not result.ready:
            raise SpotOnBrowserError(reason)
        return result.value

    def click(self, selector):
        before = self.save('native-action-start', {'selector': selector, 'native': self.state()})
        try:
            self.client.click(self.tab, selector)
        except requests.RequestException as error:
            status = error.response.status_code if error.response is not None else None
            reference = self.save('native-action-failed', {'selector': selector, 'before': before, 'http_status': status})
            if status in (409, 504):
                failure = InteractionError('Native SpotOn input was not verified'); failure.reference = reference
                raise failure from error
            error.reference = reference
            raise
        self.actions.append({'action': 'native_click', 'selector': selector})

    def blockers(self):
        def probe():
            state = self.state(); rows = state['dialogs']
            if not rows or rows[0]['label'] in ('Confirm pickup time', 'Pickup time'):
                return None
            if rows[0]['label'] == 'Cookie notice' and any(b['text'] == 'Dismiss' for b in rows[0]['buttons']):
                # The SSR cookie surface can be replaced automatically by the
                # scheduling confirmation as fulfillment hydrates. Do not target
                # a transient button while the native time still says Enter address.
                if not _lead_resolved(state):
                    return None
                return {'kind': 'cookie_notice', 'selector': '[role="dialog"] button:visible:has-text("Dismiss")'}
            raise SpotOnBrowserError('unsupported_blocking_dialog')
        try:
            return dismiss_blockers(self.client, self.tab, probe, max_actions=2,
                before_click=lambda action: self.save('blocker-action-start', {'blocker': action, 'native': self.state()}),
                on_dismiss=lambda action: self.actions.append({'action': 'native_blocker_dismissal', **action}))
        except requests.RequestException as error:
            status = error.response.status_code if error.response is not None else None
            reference = self.save('blocker-action-failed', {'http_status': status})
            if status in (409, 504):
                failure = InteractionError('Native SpotOn blocker action was not verified'); failure.reference = reference
                raise failure from error
            error.reference = reference
            raise

    def change_time(self, requested, zone):
        is_open = lambda: any(d['label'] == 'Pickup time' for d in self.state()['dialogs'])
        def open_picker():
            scroll_into_view(self.client, self.tab, lambda: self.client.evaluate(self.tab, '''(() => {
             const r=document.querySelector('[data-testid="lead-time"]')?.getBoundingClientRect();
             return {found:!!r,visible:!!r&&r.top>=0&&r.bottom<innerHeight,direction:'up',amount:Math.max(300,innerHeight*.7)};})()'''), max_scrolls=4)
            self.click('[data-testid="lead-time"]')
            self.wait(lambda s: any(d['label'] == 'Pickup time' for d in s['dialogs']), 'schedule_picker_not_ready')
        selection = None
        with owned_dialog(is_open=is_open, open_dialog=open_picker,
                          cleanup=lambda: close_dialog(self.client, self.tab, is_open, max_presses=1)):
            state = self.state()
            custom = next((r for r in state.get('pickup_time_modes', []) if r['value'] == 'custom_time'), None)
            if custom and not custom['checked']:
                if custom['disabled']: raise SpotOnBrowserError('scheduled_pickup_unavailable')
                self.click('[role="dialog"][aria-label="Pickup time"] label:has(input[value="custom_time"])')
                self.wait(lambda s: any(r['value'] == 'custom_time' and r['checked'] for r in s.get('pickup_time_modes', []))
                          and bool(s['time_options']), 'scheduled_pickup_not_selected')
            target = _instant(requested).astimezone(ZoneInfo(zone))
            label = target.strftime('%A, %B %-d, %Y')
            self.click('[role="dialog"][aria-label="Pickup time"] button[aria-label=' + json.dumps(label) + ']:not([disabled])')
            state = self.wait(lambda s: any(o['value'] == target.isoformat() and not o['disabled'] for o in s['time_options']), 'pickup_time_unavailable')
            enabled = [o['value'] for o in state['time_options'] if not o['disabled']]
            index = enabled.index(target.isoformat())
            self.click('[data-testid="time-dropdown"]')
            self.client.press(self.tab, 'Home')
            for _ in range(index):
                self.client.press(self.tab, 'ArrowDown')
            self.client.press(self.tab, 'Enter')
            state = self.state()
            if state['selected_time'] != target.isoformat():
                raise SpotOnBrowserError('unverified_schedule_selection')
            selection = {'input_method': 'native_click_keyboard', 'selected_value': state['selected_time'],
                         'selected_date': target.date().isoformat(), 'enabled_options': enabled, 'native': state}
            self.save('schedule-selection', selection)
            self.click('[role="dialog"][aria-label="Pickup time"] button:visible:has-text("Update")')
            self.wait(lambda s: not s['dialogs'] and _clean((s['lead_time'] or {}).get('text', '')) == _clean(native_time_label(target.isoformat(), s['observed_at'], zone)), 'schedule_not_accepted')
        return selection

    def _fetch(self, url, label, *, bound=True):
        self.pacing.pause('request')
        before = self.checked_state() if bound else self.state()
        expression = '''(async url=>{const started_at=new Date().toISOString();try{
          const r=await fetch(url,{credentials:'same-origin',signal:AbortSignal.timeout(45000)});
          return {method:'GET',requested_url:url,response_url:r.url,status:r.status,content_type:r.headers.get('content-type'),
          body:await r.text(),started_at,finished_at:new Date().toISOString()};
          }catch(_){return {method:'GET',requested_url:url,response_url:url,status:0,content_type:null,body:'',started_at,
          finished_at:new Date().toISOString(),network_error:true};}})(''' + json.dumps(url) + ')'
        packet = self.client.evaluate(self.tab, expression, timeout=55)
        packet.update(credentials_mode='same-origin', native_before=before)
        try:
            packet['native_after'] = self.state()
        except BaseException as error:
            packet.update(native_after=None, native_after_error_type=type(error).__name__)
            error.reference = self.save(label, packet)
            raise
        reference = self.save(label, packet)
        if packet['status'] != 200:
            raise SpotOnRequestError(packet['status'], reference)
        if bound:
            try:
                verify_fulfillment(self.context, observation_from_state(before, self.identity, self.context),
                    observation_from_state(packet['native_after'], self.identity, self.context),
                    request_started_at=packet['started_at'], request_finished_at=packet['finished_at'])
            except SpotOnContractError as error:
                error.reference = reference
                raise
        return packet, reference

    def prepare_pickup(self, requested=None):
        def read_setup():
            bootstrap = self.client.evaluate(self.tab, SETUP)
            if not isinstance(bootstrap, dict):
                return {'bootstrap': bootstrap, 'location': None}
            if bootstrap.get('surface') in ('location_menu_v1', 'ordering_unavailable'):
                error = SpotOnBrowserError('unsupported_location_menu_storefront' if bootstrap['surface'] == 'location_menu_v1' else 'ordering_unavailable')
                error.reference = self.save('storefront-surface', bootstrap)
                raise error
            if not {'merchantData', 'digital_location', 'jsonld', 'url'} <= bootstrap.keys():
                return {'bootstrap': bootstrap, 'location': None}
            try:
                location = parse_location_settings(bootstrap['merchantData'], bootstrap['digital_location'], bootstrap['jsonld'],
                                                   source_url=bootstrap['url'], expected_identity=self.expected_identity)
            except SpotOnContractError as error:
                if error.code == 'missing_source_fields':
                    return {'bootstrap': bootstrap, 'location': None}
                error.reference = self.save('rejected-bootstrap', bootstrap)
                raise
            return {'bootstrap': bootstrap, 'location': location}
        result = poll_until(read_setup, ready=lambda value: value['location'] is not None, timeout_s=18, poll_s=.4, max_attempts=46)
        if not result.ready:
            error = SpotOnBrowserError('unsupported_storefront_bootstrap')
            error.reference = self.save('incomplete-bootstrap', result.value['bootstrap'])
            raise error
        bootstrap, location = result.value['bootstrap'], result.value['location']
        bootstrap_ref = self.save('bootstrap', bootstrap)
        validate_identity(location['restaurant'], self.source_url)
        self.location, self.identity = location, location['restaurant']
        self.blockers()
        state = self.wait(lambda s: any(r['value'] == 'pickup' for r in s['modes']), 'pickup_controls_not_ready')
        if not any(r['value'] == 'pickup' and r['checked'] for r in state['modes']):
            if not any(r['value'] == 'pickup' and not r['disabled'] for r in state['modes']):
                raise SpotOnBrowserError('pickup_unavailable')
            self.click('label:has(input[type="radio"][value="pickup"])')
            self.wait(lambda s: any(r['value'] == 'pickup' and r['checked'] for r in s['modes']), 'pickup_not_selected')
        earliest = location['declared_ordering']['pickup_type']['asapOrderDateTime']
        observed_date = _instant(bootstrap['observed_at']).astimezone(ZoneInfo(location['timezone'])).date()
        requires_confirmation = earliest is not None and _instant(earliest).astimezone(ZoneInfo(location['timezone'])).date() > observed_date
        def accepted_catalog_loaded(state):
            # Returning profiles need not show the confirmation again. Require a
            # browser-loaded catalog at the native selected slot; an empty dialog
            # frame or the embedded bootstrap alone does not supply this proof.
            for url in state.get('api_urls', []):
                parsed = urlsplit(url); query = parse_qs(parsed.query)
                if (parsed.scheme != 'https' or parsed.netloc != 'order.spoton.com'
                        or parsed.path != f"/api/merchants/{self.identity['merchant_id']}/menu-groups"
                        or query.get('orderTypeId') != [location['pickup_order_type_id']]
                        or len(query.get('orderDateTime', [])) != 1):
                    continue
                candidate = _instant(query['orderDateTime'][0])
                if _clean(native_time_label(candidate.isoformat(), state['observed_at'], location['timezone'])) == _clean((state['lead_time'] or {}).get('text', '')):
                    return True
            return False
        def ready(state):
            self.blockers()
            return any(d['label'] == 'Confirm pickup time' for d in state['dialogs']) or (
                (not requires_confirmation or accepted_catalog_loaded(state)) and not state['dialogs'] and _lead_resolved(state)
                and _clean(self.identity['street_address']) in _clean(state['body_header']))
        state = self.wait(ready, 'pickup_controls_not_ready')
        if any(d['label'] == 'Confirm pickup time' for d in state['dialogs']):
            if [r['value'] for r in state['modes'] if r['checked']] != ['pickup']:
                raise SpotOnBrowserError('pickup_not_selected')
            self.click('[role="dialog"][aria-label="Confirm pickup time"] button:visible:has-text("Yes, schedule pickup")')
        self.wait(lambda s: not s['dialogs'] and _lead_resolved(s) and _clean(self.identity['street_address']) in _clean(s['body_header']), 'pickup_not_accepted')
        selection = None
        if requested not in (None, 'asap'):
            selection = self.change_time(requested, location['timezone'])
        url = f"https://order.spoton.com/api/merchants/{self.identity['merchant_id']}/ordertypes/{location['pickup_order_type_id']}"
        packet, type_ref = self._fetch(url, 'pickup-type', bound=False)
        native = self.state()
        self.location, self.context = derive_setup(bootstrap, packet, native, requested=requested, selection=selection, expected_identity=self.expected_identity)
        return {'bootstrap': bootstrap_ref, 'pickup_type': type_ref, 'identity': self.identity,
                'location': self.location, 'context': self.context, 'native': native, 'requested': requested,
                'requested_url': self.source_url, 'selection': selection, 'actions': self.actions}

    def get(self, task, label):
        context = self.context
        path = f"https://order.spoton.com/api/merchants/{context['merchant_id']}/"
        path += 'menu-groups' if task['kind'] == 'catalog' else 'menu-items/' + task['item_location_id']
        query = {'orderTypeId': context['order_type_id'], 'orderDateTime': context['order_at']}
        if task['kind'] == 'catalog':
            query['includeMenuItems'] = 'true'
        url = path + '?' + urlencode(query)
        validate_request(task, context, url)
        return self._fetch(url, label)
