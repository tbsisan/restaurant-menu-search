"""Menufy native pickup controls and same-session, context-bound read requests."""
from datetime import datetime
import json
import re
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
import requests

from menu_browser_interactions import (InteractionError, dismiss_blockers, owned_dialog,
                                        poll_until, scroll_into_view)
from menufy_contract import (SOURCE_SCHEMA, MenufyContractError, canonical_url,
                             stable_id, validate_identity, verify_fulfillment)

SETTINGS = '/Website/OrderSettings'
PICKUP = '#defaultModal label:has(input[value="CarryOut"]:not([data-dine-in]))'
STATE = r'''(() => {
 const visible=e=>!!e&&e.getBoundingClientRect().height>0&&getComputedStyle(e).visibility!=='hidden';
 const ids=[...document.querySelectorAll('settings-context,cart-context')].map(e=>e.getAttribute('location-id'));
 let ld=null;for(const s of document.querySelectorAll('script[type="application/ld+json"]')){
  try{const d=JSON.parse(s.textContent);if(d['@type']==='Restaurant')ld=d;}catch(_){}
 }
 const modal=document.querySelector('#defaultModal');
 const entry=[...document.querySelectorAll('a[href]')].find(a=>visible(a)&&a.origin===location.origin&&a.pathname==='/order'&&!a.search&&!a.hash);
 const orderNotice=document.querySelector('menufy-order-type-and-time')?.shadowRoot?.querySelector('.alert-warning');
 const settingsAnchor=document.querySelector('a[href="#settings"]')||
  document.querySelector('menufy-order-type-and-time')?.shadowRoot?.querySelector('a[href="#settings"]');
 return {url:location.href,observed_at:new Date().toISOString(),location_ids:ids,jsonld:ld,
  modal_open:visible(modal)&&modal.classList.contains('show'),
  settings_open:visible(modal)&&modal.classList.contains('show')&&!!modal.querySelector('#order-settings-form'),
  item_open:visible(modal)&&modal.classList.contains('show')&&!!modal.querySelector('#item-form'),
  order_entry:entry?.getAttribute('href')||null,
  ordering_unavailable:visible(orderNotice)&&/not accepting online orders at this time/i.test(orderNotice.textContent),
  ordering_notice:visible(orderNotice)?orderNotice.textContent.trim():null,
  fulfillment_interface:settingsAnchor?'legacy-settings':
   document.querySelector('menufy-order-type-and-time')?.shadowRoot?'shadow-settings':null,
  rendered_item_count:document.querySelectorAll('new-menufy-item-card[item-id]').length,
  challenge:/verify you are human|checking your browser|access denied|proxy server is refusing/i.test(document.body.innerText.slice(0,2000))};
})()'''
DRAFT = r'''(() => {const f=document.querySelector('#defaultModal #order-settings-form'),e=f?.querySelector('#order-time');
 return {html:f?.outerHTML||null,checked:[...f?.querySelectorAll('input[type="radio"]:checked')||[]].map(e=>({value:e.value,dine_in:e.getAttribute('data-dine-in')})),
 options:e?[...e.options].map((o,index)=>({index,value:o.value,text:o.textContent,disabled:o.disabled})):[],value:e?.value};})()'''
RENDERED = r'''(() => {
 const sections=[];
 for(const s of document.querySelectorAll('new-menufy-category[category-id]')){
  const items=[...s.querySelectorAll('new-menufy-item-card[item-id]')].map(c=>{
   const a=c.querySelector('a.item-action');
   const p=c.querySelector('[id="'+a?.getAttribute('aria-describedby')+'"]')?.textContent.trim();
   return {item_id:c.getAttribute('item-id'),section_id:c.getAttribute('category-id'),name:a?.textContent.trim(),
    description:c.getAttribute('item-description'),displayed_price:p,has_upgrades:p?.endsWith('+')};
  });
  sections.push({section_id:s.getAttribute('category-id'),name:s.querySelector('h2')?.textContent.trim(),items});
 }
 return {sections};
})()'''


class MenufyBrowserError(MenufyContractError):
    def __init__(self, code, *, reference=None):
        self.reference = reference
        super().__init__(code)


class BrowserRequestError(RuntimeError):
    def __init__(self, status=None, *, reference=None):
        self.status, self.reference = status, reference
        super().__init__('Menufy browser GET failed')


def identity_from_state(state, *, expected_location_id=None):
    if not isinstance(state, dict) or state.get('challenge'):
        raise MenufyBrowserError('browser_access_blocked')
    ids = state.get('location_ids')
    if not isinstance(ids, list) or len(ids) != 2 or len(set(ids)) != 1:
        raise MenufyBrowserError('restaurant_identity_unverified')
    location_id = stable_id(ids[0])
    try:
        ld = state['jsonld']; address = ld['address']
        identity = {'location_id': location_id, 'source_url': canonical_url(state['url']),
                    'name': ld['name'], 'street_address': address['streetAddress'],
                    'city': address['addressLocality'], 'state': address['addressRegion'],
                    'postal_code': address['postalCode']}
        if canonical_url(ld['menu']) != identity['source_url']:
            raise ValueError('different storefront')
        return validate_identity(identity, state['url'], expected_location_id=expected_location_id)
    except (KeyError, TypeError, ValueError):
        raise MenufyBrowserError('restaurant_identity_unverified') from None


def schedule_from_token(value, text, zone):
    if value == '' and re.search(r'\bASAP\b|as soon as possible', text, re.I) and not re.search(r'-\s*m\b', text):
        return {'kind': 'asap'}
    try:
        naive = datetime.strptime(value, '%m/%d/%Y %I:%M %p')
        early, late = naive.replace(tzinfo=ZoneInfo(zone), fold=0), naive.replace(tzinfo=ZoneInfo(zone), fold=1)
        if early.utcoffset() != late.utcoffset():
            raise ValueError('ambiguous/nonexistent local time')
        return {'kind': 'scheduled', 'requested_for': early.isoformat()}
    except (TypeError, ValueError):
        raise MenufyBrowserError('unsupported_schedule') from None


def settings_observation(packet, identity, context=None):
    """Reconstruct acceptance from a fresh server settings GET, never draft DOM."""
    if (packet.get('status') != 200 or packet.get('url') != identity['source_url'].rstrip('/') + SETTINGS
            or packet.get('requested_url') != packet.get('url')):
        raise MenufyBrowserError('invalid_settings_response')
    state = packet.get('native', {})
    if identity_from_state(state, expected_location_id=identity['location_id']) != identity or state.get('modal_open') is not False:
        raise MenufyBrowserError('fulfillment_context_changed')
    soup = BeautifulSoup(packet.get('body', ''), 'html.parser')
    forms = soup.select('form#order-settings-form')
    if len(forms) != 1 or forms[0].get('data-action', '').lower() != '/website/settings':
        raise MenufyBrowserError('unsupported_settings_schema')
    text = soup.get_text(' ', strip=True)
    for field in ('street_address', 'city', 'postal_code'):
        if ' '.join(identity[field].casefold().split()) not in ' '.join(text.casefold().split()):
            raise MenufyBrowserError('identity_mismatch')
    checked = forms[0].select('input[name="order-type"][checked]')
    if (len(checked) != 1 or checked[0].get('value') != 'CarryOut'
            or checked[0].get('data-dine-in') not in (None, 'false')):
        raise MenufyBrowserError('pickup_context_unverified')
    zone_match = re.search(r'All times in ([A-Za-z0-9_+/-]+)', text)
    if not zone_match:
        raise MenufyBrowserError('timezone_unverified')
    zone_label = zone_match[1]
    zone = {'US/Eastern': 'America/New_York'}.get(zone_label, zone_label)
    ZoneInfo(zone)
    selectors = forms[0].select('select#order-time')
    if len(selectors) != 1:
        raise MenufyBrowserError('unsupported_settings_schema')
    options = selectors[0].select('option'); selected = selectors[0].select('option[selected]')
    if not selected and options: selected = options[:1]  # Native HTML select default.
    if len(selected) != 1 or selected[0].has_attr('disabled'):
        raise MenufyBrowserError('unsupported_schedule')
    schedule = schedule_from_token(selected[0].get('value'), selected[0].get_text(), zone)
    instant = datetime.fromisoformat(packet['finished_at'])
    actual = {'source_schema': SOURCE_SCHEMA, 'location_id': identity['location_id'],
              'source_url': identity['source_url'], 'order_mode': 'pickup', 'menu_key': 'catalog_all',
              'timezone': zone, 'capture_date': instant.astimezone(ZoneInfo(zone)).date().isoformat(), 'schedule': schedule}
    if context is not None:
        actual['capture_date'] = context['capture_date']
        if actual != context:
            raise MenufyBrowserError('fulfillment_context_changed')
    result = {'context': actual, 'selected_mode': 'pickup', 'native_order_type': 'CarryOut',
              'dine_in': False, 'confirmed': True, 'committed': True,
              'observed_at': packet['finished_at'], 'timezone_label': zone_label,
              'verification_method': 'fresh_server_order_settings'}
    verify_fulfillment(actual, result, result, request_started_at=result['observed_at'], request_finished_at=result['observed_at'])
    return result


class MenufyBrowser:
    def __init__(self, client, tab, save, pacing, *, expected_location_id=None):
        self.client, self.tab, self.save, self.pacing = client, tab, save, pacing
        self.expected_location_id, self.identity, self.context = expected_location_id, None, None

    def state(self):
        result = self.client.evaluate(self.tab, STATE)
        identity_from_state(result, expected_location_id=self.expected_location_id)
        return result

    def click(self, selector):
        for attempt in range(2):
            try:
                self.client.click(self.tab, selector)
                return
            except requests.HTTPError as error:
                status=error.response.status_code if error.response is not None else None
                # The REST backend returns 409 BEFORE mouse-down if the target
                # moved/became obscured. Reacquiring it is safe; a timeout is
                # ambiguous and must never cause an automatic second click.
                if status==409 and attempt==0:
                    self.save('native-click-retry',{'selector':selector,'http_status':409,'attempt':1,
                        'observed_at':datetime.now().astimezone().isoformat()})
                    if self.pacing is not None:self.pacing.pause('request')
                    continue
                if status in (409,504):raise InteractionError('Native Menufy action was not verified') from error
                raise

    def close_owned(self):
        def probe():
            return {'kind': 'owned_menufy_modal', 'selector': '#defaultModal button[data-dismiss="modal"]'} if self.state()['modal_open'] else None
        dismiss_blockers(self.client, self.tab, probe, max_actions=1)

    def raw_get(self, label, url, *, api=False):
        # Destination and auth are constructed here, never accepted from a menu row.
        origin = self.identity['source_url'].rstrip('/')
        allowed = origin + SETTINGS if not api else f"https://api.menufy.com/v1/locations/{self.identity['location_id']}/categories/all"
        if not api and url != allowed and not re.fullmatch(re.escape(origin) + r'/WebsiteItem/[1-9][0-9]*/[1-9][0-9]*', url):
            raise MenufyBrowserError('unsupported_request_destination')
        if api and url != allowed: raise MenufyBrowserError('unsupported_request_destination')
        expression = r'''(async args=>{
         let target=args.url;const started_at=new Date().toISOString();
         if(args.api){const e=document.querySelector('settings-context');
          if(e?.getAttribute('host')!=='api.menufy.com'||e?.getAttribute('protocol')!=='https'||e?.getAttribute('location-id')!==args.id)
           return {error:'api_configuration_unverified'};
          const key=e.getAttribute('api-key');if(!key)return {error:'api_configuration_unverified'};
          target+='?api_key='+encodeURIComponent(key);}
         const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),15000);
         try{const r=await fetch(target,{method:'GET',credentials:'same-origin',cache:'no-store',redirect:'error',signal:controller.signal});
          const body=await r.text();return {requested_url:args.url,url:r.url.split('?')[0],status:r.status,
           content_type:r.headers.get('content-type'),started_at,finished_at:new Date().toISOString(),body,native:__STATE__};
         }catch(_){return {requested_url:args.url,error:'browser_get_failed',started_at,finished_at:new Date().toISOString()};}
         finally{clearTimeout(timer);}
        })(__ARGS__)'''.replace('__STATE__', STATE).replace('__ARGS__', json.dumps({'url': url, 'api': api, 'id': self.identity['location_id']}))
        packet = self.client.evaluate(self.tab, expression, timeout=45)
        reference = self.save(label, packet)
        if not isinstance(packet, dict) or packet.get('error') or packet.get('status') != 200:
            if isinstance(packet,dict) and packet.get('error') == 'api_configuration_unverified':
                raise MenufyBrowserError('unsupported_api_configuration', reference=reference)
            raise BrowserRequestError(packet.get('status') if isinstance(packet, dict) else None, reference=reference)
        if packet.get('url') != url:
            raise MenufyBrowserError('response_destination_changed', reference=reference)
        return packet, reference

    def checked_state(self):
        packet, reference = self.raw_get('server-context', self.identity['source_url'].rstrip('/') + SETTINGS)
        try: result = settings_observation(packet, self.identity, self.context)
        except MenufyContractError as error:
            error.reference = reference
            raise
        return {**result, 'evidence': reference}

    def prepare_pickup(self, requested=None):
        def ready_state():
            state = self.client.evaluate(self.tab, STATE)
            if state.get('challenge'): raise MenufyBrowserError('browser_access_blocked')
            if state.get('ordering_unavailable'):
                raise MenufyBrowserError('ordering_unavailable',reference=self.save('ordering-unavailable',state))
            return state
        def ready_menu(s):
            return bool(s.get('jsonld') and len(s.get('location_ids', [])) == 2 and s.get('rendered_item_count',0)>0
                        and s.get('fulfillment_interface') in ('legacy-settings','shadow-settings'))
        ready = poll_until(ready_state, ready=lambda s: ready_menu(s) or bool(s.get('order_entry')), timeout_s=30, poll_s=.5)
        if ready.ready and not ready_menu(ready.value):
            entry = ready.value['order_entry']
            if canonical_url(urljoin(ready.value['url'],entry)) != canonical_url(ready.value['url']):
                raise MenufyBrowserError('restaurant_identity_unverified')
            self.save('ordering-entry',ready.value)
            self.click('a[href='+json.dumps(entry)+']:visible >> nth=0')
            ready = poll_until(ready_state,ready=ready_menu,timeout_s=30,poll_s=.5)
        if not ready.ready: raise MenufyBrowserError('restaurant_not_ready')
        self.identity = identity_from_state(ready.value, expected_location_id=self.expected_location_id)
        self.save('identity', ready.value)
        if ready.value.get('fulfillment_interface')=='shadow-settings':
            raise MenufyBrowserError('unsupported_fulfillment_interface',reference=self.save('unsupported-fulfillment',ready.value))
        def open_settings():
            self.click('a[href="#settings"]:visible >> nth=0')
            if not poll_until(self.state, ready=lambda s:s['settings_open']).ready:
                raise MenufyBrowserError('settings_did_not_open')
        with owned_dialog(is_open=lambda:self.state()['modal_open'], open_dialog=open_settings, cleanup=self.close_owned):
            self.click(PICKUP)
            def draft_ready(d):
                return (d.get('checked') == [{'value':'CarryOut','dine_in':None}]
                        and any(not o['disabled'] and (o['value'] or re.search(r'ASAP', o['text']) and not re.search(r'-\s*m\b', o['text'])) for o in d.get('options',[])))
            draft = poll_until(lambda:self.client.evaluate(self.tab, DRAFT), ready=draft_ready)
            if not draft.ready: raise MenufyBrowserError('pickup_draft_unverified')
            self.save('pickup-draft', draft.value)
            zone_match = re.search(r'All times in ([A-Za-z0-9_+/-]+)', BeautifulSoup(draft.value['html'],'html.parser').get_text(' ',strip=True))
            if not zone_match: raise MenufyBrowserError('timezone_unverified')
            zone = {'US/Eastern':'America/New_York'}.get(zone_match[1],zone_match[1]); candidates=[]
            for option in draft.value['options']:
                if option['disabled'] or not option['value'] and 'ASAP' not in option['text']: continue
                schedule = schedule_from_token(option['value'],option['text'],zone)
                if schedule['kind']=='scheduled' and datetime.fromisoformat(schedule['requested_for']) <= datetime.now(ZoneInfo(zone)): continue
                candidates.append((option['index'],schedule))
            if requested == 'asap': candidates=[c for c in candidates if c[1]['kind']=='asap']
            elif requested:
                try:
                    stamp=datetime.fromisoformat(requested)
                    if stamp.utcoffset() is None: raise ValueError()
                    wanted=stamp.astimezone(ZoneInfo(zone)).isoformat()
                except (TypeError,ValueError): raise MenufyBrowserError('invalid_schedule') from None
                candidates=[c for c in candidates if c[1].get('requested_for')==wanted]
            if not candidates: raise MenufyBrowserError('requested_schedule_unavailable')
            index, schedule = next((c for c in candidates if c[1]['kind']=='asap'), candidates[0])
            self.click('#defaultModal #order-time'); self.client.press(self.tab,'Home')
            for _ in range(index): self.client.press(self.tab,'ArrowDown')
            self.client.press(self.tab,'Enter')
            selected=self.client.evaluate(self.tab,DRAFT)
            if selected['value'] != draft.value['options'][index]['value']: raise MenufyBrowserError('schedule_selection_unverified')
            self.save('selected-pickup-draft',selected)
            self.click('#defaultModal #update-settings-btn')
            if not poll_until(self.state,ready=lambda s:not s['modal_open']).ready:
                raise MenufyBrowserError('pickup_commit_unverified')
        accepted=self.checked_state()
        if accepted['context']['schedule'] != schedule: raise MenufyBrowserError('fulfillment_context_changed')
        self.context=accepted['context']
        return accepted

    def get(self, label, *, item=None):
        before=self.checked_state(); self.pacing.pause('request')
        url=(f"https://api.menufy.com/v1/locations/{self.identity['location_id']}/categories/all" if item is None else
             self.identity['source_url'].rstrip('/')+f"/WebsiteItem/{item['item_id']}/{item['section_id']}")
        packet,raw=self.raw_get(label+'-raw',url,api=item is None)
        try: after=self.checked_state()
        except BaseException as error:
            error.reference=self.save(label+'-incomplete',{**packet,'context_before':before,'raw_response':raw})
            raise
        packet.update(context_before=before,context_after=after,raw_response=raw)
        verify_fulfillment(self.context,before,after,request_started_at=packet['started_at'],request_finished_at=packet['finished_at'])
        return packet,self.save(label,packet)

    def inventory(self):
        before=self.checked_state(); started=datetime.now().astimezone().isoformat()
        previous=None;stable=0
        def ready(snapshot):
            nonlocal previous,stable
            cards=[i for s in snapshot.get('sections',[]) for i in s.get('items',[])]
            populated=bool(cards) and all(isinstance(i.get('displayed_price'),str) and i.get('name') for i in cards)
            stable=stable+1 if populated and snapshot==previous else 1 if populated else 0
            previous=snapshot
            return stable>=2
        settled=poll_until(lambda:self.client.evaluate(self.tab,RENDERED),ready=ready,timeout_s=30,poll_s=.5)
        if not settled.ready:
            reference=self.save('native-inventory-incomplete',{'snapshot':settled.value,'started_at':started,'finished_at':datetime.now().astimezone().isoformat()})
            raise MenufyBrowserError('native_inventory_not_ready',reference=reference)
        snapshot=settled.value
        # Parse displayed decimal text in Python, never a JS floating conversion.
        from menufy_data import cents
        for s in snapshot['sections']:
            for card in s['items']:
                card['price_cents']=cents(card['displayed_price'].replace('$','').replace('+','').replace(',',''),html=True)
        finished=datetime.now().astimezone().isoformat();after=self.checked_state()
        packet={'snapshot':snapshot,'started_at':started,'finished_at':finished,'context_before':before,'context_after':after}
        verify_fulfillment(self.context,before,after,request_started_at=started,request_finished_at=finished)
        return packet,self.save('native-inventory',packet)

    def native_item(self,item):
        before=self.checked_state()
        selector=f'new-menufy-item-card[item-id="{item["item_id"]}"][category-id="{item["section_id"]}"] a.item-action'
        def geometry():
            return self.client.evaluate(self.tab,r'''(sel=>{const e=document.querySelector(sel);if(!e)return {found:false};const r=e.getBoundingClientRect();
             return {found:true,visible:r.top>=80&&r.bottom<=innerHeight-40,top:r.top,bottom:r.bottom,
              direction:r.top<80?'up':'down',amount:innerHeight*.65};})(__SEL__)'''.replace('__SEL__',json.dumps(selector)))
        def open_item():
            # The native category carousel reaches distant sections without
            # exhausting the bounded wheel fallback on long static menus.
            category=f'new-category-carousel button[data-category="{item["section_id"]}"]'
            exists=self.client.evaluate(self.tab,'document.querySelector("new-category-carousel")?.shadowRoot?.querySelector('+json.dumps(f'button[data-category="{item["section_id"]}"]')+')!=null')
            if exists:
                self.click(category)
                poll_until(geometry,ready=lambda g:g.get('visible'),timeout_s=2,poll_s=.2)
            scroll_into_view(self.client,self.tab,geometry,max_scrolls=12)
            previous=None;stable=0
            def still(g):
                nonlocal previous,stable
                position=(round(g.get('top',-1)),round(g.get('bottom',-1)))
                stable=stable+1 if position==previous and g.get('visible') else 0
                previous=position
                return stable>=2
            if not poll_until(geometry,ready=still,timeout_s=3,poll_s=.2).ready:
                raise MenufyBrowserError('item_position_unverified')
            self.click(selector)
            if not poll_until(self.state,ready=lambda s:s['item_open']).ready: raise MenufyBrowserError('item_dialog_did_not_open')
        started=datetime.now().astimezone().isoformat()
        with owned_dialog(is_open=lambda:self.state()['modal_open'],open_dialog=open_item,cleanup=self.close_owned):
            html=self.client.evaluate(self.tab,'document.querySelector("#defaultModal").outerHTML')
            size_states=[]
            select=BeautifulSoup(html,'html.parser').select_one('#item-size select')
            if select is not None:
                # Every size is a distinct native server round-trip. Capturing
                # the default state alone cannot establish a complete detail.
                from menufy_data import parse_size_choices
                sizes,selected=parse_size_choices(BeautifulSoup(html,'html.parser').select_one('#item-form'))
                if len(sizes)>12:raise MenufyBrowserError('unsupported_size_inventory_limit')
                size_states.append(self.save('native-size-state',{'html':html}))
                for index,size in enumerate(sizes):
                    if size['size_id']==selected['size_id']:continue
                    self.click('#defaultModal #OrderItem_SizeId');self.client.press(self.tab,'Home')
                    for _ in range(index):self.client.press(self.tab,'ArrowDown')
                    self.client.press(self.tab,'Enter')
                    expression=r'''(() => {const f=document.querySelector('#defaultModal #item-form'),s=f?.querySelector('#OrderItem_SizeId');
                     return {value:s?.value,committed:s?.querySelector('option[selected]')?.value,
                      price:f?.getAttribute('data-price'),busy:f?.style.pointerEvents==='none'};})()'''
                    expected=f"{size['price_cents']//100}.{size['price_cents']%100:02d}"
                    settled=poll_until(lambda:self.client.evaluate(self.tab,expression),
                        ready=lambda v:v.get('value')==size['size_id'] and v.get('committed')==size['size_id']
                            and v.get('price')==expected and not v.get('busy'),timeout_s=30,poll_s=.5)
                    if not settled.ready:raise MenufyBrowserError('size_selection_unverified')
                    state_html=self.client.evaluate(self.tab,'document.querySelector("#defaultModal").outerHTML')
                    size_states.append(self.save('native-size-state',{'html':state_html}))
        finished=datetime.now().astimezone().isoformat();after=self.checked_state()
        packet={'html':html,'started_at':started,'finished_at':finished,'context_before':before,'context_after':after}
        if size_states:packet['size_states']=size_states
        verify_fulfillment(self.context,before,after,request_started_at=started,request_finished_at=finished)
        return packet,self.save('native-item',packet)
