"""Native fulfillment proof and browser-session read-only bulk requests."""
from dinevate_contract import *
from menu_browser_interactions import dismiss_blockers, poll_until, InteractionError
from menu_capture_control import Pacing
import random
import requests

STATE = r'''(()=>{const w=window.wrappedJSObject,el=w.document.querySelector('button[aria-label="Change pickup or delivery"]'),key=el&&Object.keys(el).find(k=>k.startsWith('__reactFiber$'));let f=key&&el[key],store=null,props=null;
for(let n=0;f&&n<80;n++,f=f.return){let h=f.memoizedState;for(let k=0;h&&k<30;k++,h=h.next){const s=h.memoizedState;if(s&&typeof s==='object'&&'fulfillment'in s&&'restaurantData'in s){store=s;props=f.memoizedProps;break;}}if(store)break;}
const visible=e=>!!e&&e.getBoundingClientRect().height>0,hit=e=>{if(!visible(e)||e.disabled)return false;const r=e.getBoundingClientRect();return [.35,.5,.65].every(x=>[.35,.5,.65].every(y=>{const h=document.elementFromPoint(r.x+r.width*x,r.y+r.height*y);return h===e||e.contains(h)}))},ds=[...document.querySelectorAll('[role="dialog"],dialog[open]')].filter(visible),r=store?.restaurantData,t=document.body?.innerText||'';
return {url:location.href,observed_at:new Date().toISOString(),runtime_verified:!!(store&&r?.id&&props?.restaurant?.id&&store.fulfillment?.type),fulfillment:store?.fulfillment,restaurant_id:r?.id,prop_restaurant_id:props?.restaurant?.id,
restaurant:r?{id:r.id,name:r.name,address:r.address,timezone:r.otherSettings?.timeZone,hours:r.hours,ordering:{status:r.ordering?.status,pickup:r.ordering?.pickup,scheduling:r.ordering?.scheduling}}:null,
mode_label:el?.innerText,cookie:[...document.querySelectorAll('button')].some(e=>visible(e)&&e.innerText==='Necessary only'),closed:/online ordering is currently closed|not accepting orders/i.test(t.slice(0,1800)),
cookie_actionable:[...document.querySelectorAll('button')].some(e=>e.innerText==='Necessary only'&&hit(e)),
dialogs:ds.map(e=>e.innerText),comboboxes:[...document.querySelectorAll('[role="combobox"]')].filter(visible).map(e=>e.innerText),
pickup_pressed:ds.some(d=>[...d.querySelectorAll('button')].some(e=>e.innerText==='PICKUP'&&e.getAttribute('aria-pressed')==='true')),
location_buttons:ds.flatMap(d=>[...d.querySelectorAll('button[aria-label^="Choose location:"]')].map(e=>({label:e.getAttribute('aria-label'),text:e.closest('article')?.innerText,actionable:hit(e)}))),
order_label:document.querySelector('button[aria-label^="View your order,"]')?.getAttribute('aria-label')}})()'''


class DinevateBrowser:
    def __init__(self, client, tab, url, *, restaurant_id=None, pickup_at=None,
                 pacing=None, save=None, max_requests=8):
        require_supported(pickup_at=pickup_at)
        self.client, self.tab, self.url = client, tab, canonical_url(url)
        self.expected_id = restaurant_id
        self.pacing = pacing or Pacing({'request': (1, 2)})
        self.save = save or (lambda *a: None)
        self.max_requests, self.requests, self.context = max_requests, 0, None

    def state(self):
        return self.client.evaluate(self.tab, STATE)

    def click_blocker(self, tab, selector):
        """Try humanized pointer input, then inspect before bounded native keys.

        Fresh-profile overlapping modal focus traps sometimes stall Playwright's
        pointer actionability trial. Keyboard activation is limited to the exact
        recognized button; no DOM focus or synthetic events are used.
        """
        if not hasattr(self.client, '_post'):
            return self.client.click(tab, selector)
        try:
            return self.client._post('/tabs/' + tab + '/click', {'selector': selector, 'timeout': 5000})
        except requests.HTTPError as error:
            self.save('native-action-error', {'selector': selector,
                'status': error.response.status_code if error.response is not None else None,
                'message': error.response.text[:2000] if error.response is not None else None,
                'observed_at': now()})
            if error.response is None or error.response.status_code not in (502, 504):
                raise
            state = self.state()
            is_location = 'Choose location:' in selector
            still_open = any('Select a Location' in d for d in state['dialogs']) if is_location else state['cookie']
            self.save('native-pointer-timeout', {'selector': selector, 'postcondition_still_open': still_open,
                                               'native': state, 'fallback': 'native_keyboard_exact_target'})
            if not still_open:
                return
            # A later overlay can cover the candidate while the service waits
            # for pointer actionability. Return to shared blocker inspection;
            # do not send keys to a now-covered control.
            location_open = any('Select a Location' in d for d in state['dialogs'])
            if (not is_location and location_open and not state.get('cookie_actionable')
                    or is_location and state.get('cookie_actionable') is True
                    and not any(b.get('actionable') for b in state.get('location_buttons', []))):
                return
            if state.get('restaurant_id') != restaurant_id(self.url):
                raise DinevateError('native_location_unverified')
            target_label = json.loads(selector.split('aria-label=', 1)[1].split(']', 1)[0]) if is_location else None
            focused = r'''(()=>{const e=document.activeElement;return {tag:e.tagName,label:e.getAttribute('aria-label'),text:e.innerText?.trim()}})()'''
            trace = []
            for number in range(32):
                f = self.client.evaluate(tab, focused)
                trace.append({k: (v[:160] if isinstance(v, str) else v) for k, v in f.items()})
                matches = f.get('tag') == 'BUTTON' and (f.get('label') == target_label if is_location else f.get('text') == 'Necessary only')
                if matches:
                    self.pacing.sleep(random.uniform(.08, .18))
                    self.client.press(tab, 'Enter')
                    self.save('native-keyboard-activation', {'selector': selector, 'focused': f,
                        'tab_steps': number, 'activation': 'trusted_native_Enter', 'observed_at': now()})
                    return
                self.client.press(tab, 'Tab')
                self.pacing.sleep(random.uniform(.08, .18))
            self.save('native-focus-failure', {'selector': selector, 'trace': trace, 'native': self.state()})
            raise InteractionError('Recognized blocker button not reached within native Tab bound')

    def blockers(self):
        def choice(s):
            if any('Select a Location' in d for d in s['dialogs']):
                r = s.get('restaurant') or {}
                address = r.get('address') or {}
                label = 'Choose location: ' + ', '.join(str(address.get(k, '')) for k in ('street', 'city', 'state', 'zip'))
                controls = [b for b in s['location_buttons'] if b['label'] == label]
                if not controls:
                    raise DinevateError('native_location_unverified')
                if any(b.get('actionable') is True for b in controls):
                    return {'kind': 'location', 'selector': 'button[aria-label=' + json.dumps(label) + ']:visible'}
            if s['cookie'] and s.get('cookie_actionable') is True:
                return {'kind': 'cookie', 'selector': 'button:text-is("Necessary only"):visible'}
            return None
        def probe():
            result = poll_until(self.state,
                ready=lambda s: choice(s) is not None or not s['cookie'] and not any('Select a Location' in d for d in s['dialogs']),
                timeout_s=10, poll_s=.25, max_attempts=41)
            if not result.ready:
                raise InteractionError('No recognized blocker control receives the native pointer')
            return choice(result.value)
        browser = self
        class NativeBlockerInput:
            def click(self, tab, selector):
                browser.click_blocker(tab, selector)
        return dismiss_blockers(NativeBlockerInput(), self.tab, probe, max_actions=3)

    def prepare(self):
        result = poll_until(self.state, ready=lambda s: s.get('runtime_verified') is True,
                            timeout_s=30, poll_s=.5, max_attempts=61)
        if not result.ready:
            raise DinevateError('native_menu_not_ready')
        # Consent can mount immediately after the location modal is dismissed.
        # Require three clear reads, and allow at most three inspection rounds;
        # never repeat an uncertain click or mistake a late overlay for absence.
        s = None
        for _ in range(3):
            self.blockers()
            clean_reads = 0
            def settled(state):
                nonlocal clean_reads
                if state['cookie'] or state['dialogs']:
                    return True
                if state.get('runtime_verified') is not True:
                    clean_reads = 0
                    return False
                clean_reads += 1
                return clean_reads >= 3
            result = poll_until(self.state, ready=settled, timeout_s=10, poll_s=.25, max_attempts=41)
            s = result.value
            if not s['cookie'] and not s['dialogs'] and clean_reads >= 3:
                break
        if s is None or s.get('runtime_verified') is not True:
            raise DinevateError('native_menu_not_ready')
        if (canonical_url(s['url']) != self.url or s['restaurant_id'] != restaurant_id(self.url)
                or self.expected_id and s['restaurant_id'] != self.expected_id):
            raise DinevateError('restaurant_identity_mismatch')
        if s.get('fulfillment') != {'type': 'PICKUP', 'timeType': 'ASAP', 'day': None, 'hour': None}:
            raise DinevateError('unsupported_native_fulfillment_selection')
        # The probe ties these mounted order fields to native Pickup/ASAP
        # controls. Verify their existing accepted value; changing modes/times
        # remains unsupported. Opening/saving a redundant dialog adds no proof.
        if s['dialogs']:
            raise DinevateError('native_blocker_unverified')
        self.save('native-prepared', s)
        return s

    def bind_catalog(self, catalog):
        self.context = {'source_schema': SCHEMA, 'source_url': self.url,
                        'restaurant_id': catalog['restaurant']['id'],
                        'menu_ids': [m['id'] for m in catalog['menus']],
                        'timezone': catalog['restaurant']['timezone'], 'currency': 'USD',
                        'order_mode': 'pickup', 'schedule': {'kind': 'asap'}, 'price_basis': PRICE_BASIS}
        validate_context(self.context)
        return self.context

    def proof(self, native=None):
        s = native or self.state()
        return {'context': self.context, 'observed_at': s['observed_at'],
                'accepted': native_accepted(s, self.context), 'native': s,
                'basis': 'native_runtime_fulfillment_location_and_open_weekly_hours'}

    def get(self, kind):
        if self.requests >= self.max_requests:
            raise DinevateError('source_request_budget_exhausted')
        url = self.url if kind == 'catalog' else self.url.split('/restaurants/', 1)[0] + '/api/restaurants/' + restaurant_id(self.url) + '/menu-availability/'
        self.requests += 1
        self.pacing.pause('request')
        p = self.client.evaluate(self.tab, '''(async url=>{const started_at=new Date().toISOString();const r=await fetch(url,{credentials:'include',signal:AbortSignal.timeout(45000)});return {requested_url:url,url:r.url,method:'GET',status:r.status,content_type:r.headers.get('content-type'),body:await r.text(),started_at,finished_at:new Date().toISOString()}})(''' + json.dumps(url) + ')', timeout=55)
        self.last_response = p
        self.last_reference = self.save('source-' + kind, p)
        if p['status'] != 200:
            error = DinevateError('source_http_error')
            error.http_status = p['status']
            raise error
        if p['url'] != url:
            raise DinevateError('response_destination_mismatch')
        expected = 'text/html' if kind == 'catalog' else 'application/json'
        if str(p.get('content_type') or '').split(';')[0].lower() != expected:
            raise DinevateError('source_content_type')
        return p
