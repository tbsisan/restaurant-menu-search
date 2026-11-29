"""Native context and cookie/session-bound bulk Ajax reads for EzOrderNow."""
from collections import Counter
import json
import re
from ezordernow_contract import *
from menu_browser_interactions import poll_until, close_dialog
from menu_capture_control import Pacing

# Read the specific storefront Provider store; never dispatch actions or alter it.
STORE = r'''const w=window.wrappedJSObject,el=w.document.getElementById('externalApp');
let queue=el?Object.keys(el).filter(k=>k.includes('react')||k.includes('React')).map(k=>el[k]):[],seen=new Set,store=null;
for(let n=0;queue.length&&n<200;n++){let f=queue.shift();if(!f||typeof f!=='object'||seen.has(f))continue;seen.add(f);let candidate=f.memoizedProps?.store;if(candidate&&typeof candidate.getState==='function'){store=candidate;break}queue.push(f.child,f.sibling,f.current,f._internalRoot?.current)}
const state=store?.getState(),r=state?.restaurantReducer?.restaurant,cart=state?.cartReducer?.cart||{},headers=w.axios?.defaults?.headers?.common||{};'''

STATE = r'''(()=>{''' + STORE + r'''
const visible=e=>!!e&&e.getBoundingClientRect().height>0&&getComputedStyle(e).visibility!=='hidden';
return {url:location.href,observed_at:new Date().toISOString(),runtime_verified:!!r&&!state.restaurantReducer.pending,
dataset:{restaurant_id:el?.dataset.restaurantId,url_name:el?.dataset.url},
restaurant:r?Object.fromEntries(['id','merchant_id','restaurant_name','timezone','type_of_service','is_open','is_break','is_view_only','enable_preorder','status'].map(k=>[k,r[k]])):null,
cart_empty:Object.keys(cart).length===0,cart_when_for:cart.when_for??null,
recipe_ready:!!headers['X-CSRF-TOKEN']&&headers['X-Requested-With']==='XMLHttpRequest'&&!!headers.Accept,
open_label:document.querySelector('a[data-target="#hoursModal"]')?.innerText.trim(),
dialogs:[...document.querySelectorAll('.modal.show,[role="dialog"],dialog[open]')].filter(visible).map(e=>e.innerText.slice(0,200)),
cards:[...document.querySelectorAll('[data-cy="menuItem"]')].filter(visible).map(e=>({name:e.querySelector('.menu-name')?.innerText.trim(),price:e.querySelector('.menu-price')?.innerText,category_id:e.closest('li[id^="category-"]')?.id.replace('category-','')})),
categories:[...document.querySelectorAll('li[id^="category-"]')].map(e=>({id:e.id.replace('category-',''),class:e.className,title:e.querySelector('.ez-accordion-header > div > div')?.innerText})),
source_modules:[...document.scripts].map(s=>s.src).filter(s=>s.includes('/build/assets/'))};})()'''


class EzOrderNowBrowser:
    def __init__(self, client, tab, url, *, restaurant_id=None, merchant_id=None,
                 pickup_at=None, pacing=None, save=None, max_requests=4):
        require_supported(pickup_at=pickup_at)
        self.client, self.tab, self.url = client, tab, canonical_url(url)
        self.expected_id, self.expected_merchant = restaurant_id, merchant_id
        self.pacing = pacing or Pacing({'request': (1, 2)})
        self.save = save or (lambda *args: None)
        self.requests, self.max_requests = 0, max_requests
        self.context, self.owns_dialog = None, False

    def state(self):
        return self.client.evaluate(self.tab, STATE)

    def prepare(self):
        ready = poll_until(self.state, ready=lambda s: bool(s.get('runtime_verified') and s.get('cards') and s.get('recipe_ready')),
            timeout_s=30, poll_s=.5, max_attempts=61)
        if not ready.ready:
            raise EzOrderNowError('native_menu_not_ready')
        s, r = ready.value, ready.value['restaurant']
        rid, mid = identifier(r['id']), identifier(r['merchant_id'])
        if self.expected_id and rid != str(self.expected_id) or self.expected_merchant and mid != str(self.expected_merchant):
            raise EzOrderNowError('restaurant_identity_mismatch')
        self.context = {'source_schema': SCHEMA, 'source_url': self.url,
            'restaurant_id': rid, 'merchant_id': mid, 'currency': 'USD',
            'timezone': r['timezone'], 'order_mode': 'pickup', 'schedule': {'kind': 'asap'}}
        validate_context(self.context)
        self.save('native-prepared', s)
        return self.context

    def observation(self):
        state = self.state()
        return {'context': self.context, 'observed_at': state['observed_at'],
            'accepted': bool(native_accepted(state, self.context)),
            'basis': 'native_pickup_only_current_open_storefront_no_preorder', 'native': state}

    def get(self):
        if self.requests >= self.max_requests:
            raise EzOrderNowError('source_request_budget_exhausted')
        self.requests += 1
        self.pacing.pause('request')
        # Discover current browser request endpoint and Axios recipe, without exporting tokens.
        js = r'''(async expected=>{''' + STORE + r'''
if(!r||String(r.id)!==expected)return {source_error:'fulfillment_identity_drift',observed_at:new Date().toISOString()};
const observed=performance.getEntriesByType('resource').map(e=>e.name).filter(u=>{try{let p=new URL(u);return p.origin===location.origin&&p.pathname==='/restaurants/'+expected+'/'}catch{return false}}).pop();
if(!observed)return {source_error:'unsupported_request_endpoint',observed_at:new Date().toISOString()};
const url=new URL(observed);url.searchParams.set('t',String(Date.now()));
const selected={};for(const k of ['Accept','X-Requested-With','X-CSRF-TOKEN']){if(typeof headers[k]!=='string'||!headers[k])return {source_error:'unsupported_request_recipe',observed_at:new Date().toISOString()};selected[k]=headers[k]}
const started_at=new Date().toISOString();const res=await fetch(url,{headers:selected,credentials:'include',signal:AbortSignal.timeout(45000)});
return {requested_url:url.href,url:res.url,status:res.status,content_type:res.headers.get('content-type'),header_names:Object.keys(selected),recipe_basis:'current_browser_axios_defaults_v1',body:await res.text(),started_at,finished_at:new Date().toISOString()};})(''' + json.dumps(self.context['restaurant_id']) + ')'
        packet = self.client.evaluate(self.tab, js, timeout=55)
        self.last_response = packet
        self.last_reference = self.save('source-catalog', packet)
        if packet.get('source_error'):
            raise EzOrderNowError(packet['source_error'])
        response_json(packet, self.context['restaurant_id'])
        return packet

    @staticmethod
    def cards_match(native, catalog):
        try:
            # Observed renderer hides the card price exactly when source base=0.
            # An empty rendered label matches only an explicit source zero.
            actual = Counter((' '.join(i['name'].split()), 0 if i['price'] == '' else int(round(float(re.findall(r'[\d.,]+', i['price'])[0].replace(',', '')) * 100)), i['category_id']) for i in native['cards'])
            expected = Counter((' '.join(i['name'].split()), i['price_cents'], category)
                for i in catalog['items'] if i['status'] == 1 for category in i['category_ids'])
            return actual == expected
        except (KeyError, TypeError, ValueError, IndexError):
            return False

    @staticmethod
    def availability(native):
        """Observed category state stays separate from declared hours/inventory."""
        states = {}
        for category in native.get('categories', []):
            title = category.get('title')
            states[str(category['id'])] = ('unknown' if not isinstance(title, str) or not title.strip()
                else 'unavailable' if '[CLOSED]' in title or native.get('open_label') != 'Open' else 'available')
        return {'observed_at': native['observed_at'], 'basis': 'native_category_closed_label',
            'restaurant_open': native.get('open_label') == 'Open', 'categories': states}

    def close_owned_dialog(self):
        if self.owns_dialog:
            close_dialog(self.client, self.tab, lambda: bool(self.state()['dialogs']), max_presses=1)
            self.owns_dialog = False
