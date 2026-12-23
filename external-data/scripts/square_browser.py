"""Square-specific native controls and context-bound public API reads."""
from datetime import datetime, timedelta
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from menu_browser_interactions import dismiss_blockers, owned_dialog, poll_until, scroll_into_view
from square_contract import (SOURCE_SCHEMA, SquareContractError, canonical_url,
                             native_id, validate_identity, validate_context,
                             verify_fulfillment, validate_request)
from square_data import decode_source, parse_location_settings


class SquareBrowserError(SquareContractError):
    pass


class SquareRequestError(SquareBrowserError):
    def __init__(self, status, reference):
        self.status, self.reference = status, reference
        super().__init__('source_request_failed')


STATE = r'''(() => {
 const visible=e=>!!e&&e.getBoundingClientRect().height>0&&getComputedStyle(e).visibility!=='hidden';
 let boot=null;
 for(const script of document.scripts){
  const text=script.textContent, m=/window\.__BOOTSTRAP_STATE__\s*=\s*/.exec(text);if(!m)continue;
  const start=text.indexOf('{',m.index+m[0].length);let depth=0,quoted=false,escaped=false;
  for(let i=start;i<text.length;i++){
   const ch=text[i];if(quoted){if(escaped)escaped=false;else if(ch==='\\')escaped=true;else if(ch==='"')quoted=false;continue;}
   if(ch==='"')quoted=true;else if(ch==='{')depth++;else if(ch==='}'&&--depth===0){
    try{const b=JSON.parse(text.slice(start,i+1));boot={siteData:{user:{id:b.siteData.user.id},site:{properties:{classicSiteID:b.siteData.site.properties.classicSiteID}}},storeInfo:{merchant_id:b.storeInfo.merchant_id,currency:b.storeInfo.currency}};}catch(_){}break;
   }
  }break;
 }
 const dialogs=[...document.querySelectorAll('[role="dialog"]')].filter(e=>visible(e)&&!e.querySelector('[role="dialog"]'));
 const header=document.querySelector('.site-wide-fulfillment__text');
 const lines=header?header.innerText.split('\n').map(s=>s.trim()).filter(Boolean):[];
 const buttons=dialogs.flatMap(d=>[...d.querySelectorAll('button')].filter(visible).map(b=>({text:b.innerText.trim().replace(/\s+/g,' '),aria:b.getAttribute('aria-label'),disabled:b.disabled})));
 const radios=dialogs.flatMap(d=>[...d.querySelectorAll('input[type="radio"]')].map(e=>({name:e.name,value:e.value,checked:e.checked,label:e.closest('label')?.innerText.trim().replace(/\s+/g,' ')})));
 const api=performance.getEntriesByType('resource').map(e=>e.name).filter(u=>u.startsWith('https://cdn5.editmysite.com/app/store/api/v28/editor/')&&!/[?&](?:key|token|authorization)=/i.test(u));
 const order_links=[...document.querySelectorAll('a[href]')].filter(e=>{
  if(!visible(e))return false;
  try{const u=new URL(e.href,location.href);return u.origin===location.origin&&/^\/s\/order\/?$/.test(u.pathname);}catch(_){return false;}
 }).map(e=>({href:e.getAttribute('href'),text:(e.innerText||'').trim().replace(/\s+/g,' ')}));
 return {url:location.href,observed_at:new Date().toISOString(),bootstrap:boot,header:lines,
  dialogs:dialogs.map(e=>e.innerText.slice(0,10000)),buttons,radios,api_urls:[...new Set([...api].reverse())].reverse().slice(-80),order_links,
  location_dialog:dialogs.some(e=>e.querySelector('input[name="select-location"]')),
  fulfillment_dialog:dialogs.some(e=>{const labels=[...e.querySelectorAll('button')].filter(visible).map(b=>b.innerText.trim());
   return labels.includes('Pickup')&&labels.some(x=>x==='Delivery'||x==='Shipping')&&labels.some(x=>['View menu','Update changes','Confirm location'].includes(x));}),
  schedule_dialog:dialogs.some(e=>e.querySelector('input[name="select-time"]')),
  challenge:/verify you are human|access denied|checking your browser/i.test(document.title+' '+document.body.innerText.slice(0,1200)),
  cards:[...document.querySelectorAll('.grid__item')].filter(e=>e.querySelector('.w-product-title')).slice(0,8).map(e=>({name:e.querySelector('.w-product-title').innerText,text:e.innerText.slice(0,600)}))};
})()'''


def _clean(value):
    return ' '.join(value.split()).casefold()


def api_base(state):
    try:
        b = state['bootstrap']
        owner = str(b['siteData']['user']['id'])
        site = b['siteData']['site']['properties']['classicSiteID']
        if not re.fullmatch(r'[1-9][0-9]*', owner) or not re.fullmatch(r'[1-9][0-9]*', site):
            raise ValueError()
        return f'https://cdn5.editmysite.com/app/store/api/v28/editor/users/{owner}/sites/{site}'
    except (KeyError, TypeError, ValueError):
        raise SquareBrowserError('unsupported_storefront_bootstrap') from None


def identity_from_sources(state, locations, source_url, *, expected_location_id=None, expected_identity=None):
    base = api_base(state)
    b = state['bootstrap']
    rows = decode_source(locations)['data']
    if not isinstance(rows, list) or not rows:
        raise SquareBrowserError('location_not_returned')
    hint = expected_location_id
    query = parse_qs(urlsplit(state['url']).query)
    hints = query.get('location_id', query.get('location', []))
    if hint is None and len(hints) == 1:
        hint = hints[0]
    if hint is not None:
        matches = [x for x in rows if hint in (x.get('id'), x.get('square_id'), x.get('weebly_id'))]
    elif len(rows) == 1:
        matches = rows
    else:
        header = ' '.join(state.get('header', []))
        matches = [x for x in rows if _clean(x['address']['data']['street']) in _clean(header)]
    if len(matches) != 1:
        raise SquareBrowserError('ambiguous_location')
    loc = matches[0];address = loc['address']['data']
    identity = {'source_url': canonical_url(source_url), 'owner_id': str(b['siteData']['user']['id']),
                'storefront_site_id': b['siteData']['site']['properties']['classicSiteID'],
                'catalog_site_id': loc['site_id'], 'merchant_id': b['storeInfo']['merchant_id'],
                'location_id': loc['id'], 'name': loc['display_name'], 'street_address': address['street'],
                'city': address['city'], 'state': address['region_code'], 'postal_code': address['postal_code']}
    if b['storeInfo']['currency'] != 'USD' or loc['owner_id'] != identity['owner_id']:
        raise SquareBrowserError('identity_mismatch')
    validate_identity(identity, source_url, expected_identity=expected_identity,
                      location_aliases={loc['weebly_id']: loc['id']})
    if canonical_url(state['url']) != identity['source_url'] or not base.endswith('/sites/' + identity['storefront_site_id']):
        raise SquareBrowserError('identity_mismatch')
    return identity


def native_time_label(when, observed_at, zone):
    local = datetime.fromisoformat(observed_at.replace('Z', '+00:00')).astimezone(ZoneInfo(zone))
    dt = datetime.fromisoformat(when).astimezone(ZoneInfo(zone))
    day = ('Today' if dt.date() == local.date() else 'Tomorrow' if dt.date() == local.date() + timedelta(days=1)
           else dt.strftime('%A'))
    return f"{day} at {dt.strftime('%-I:%M %p')}"


def derive_context(state, identity, location, schedule_packet, *, requested=None):
    """Correlate a native pickup/time header with the native API ready_at/earliest."""
    if len(state.get('header', [])) != 2 or state.get('dialogs') or state.get('challenge'):
        raise SquareBrowserError('unverified_fulfillment')
    first, label = state['header']
    if not first.casefold().startswith('pickup from ') or _clean(identity['street_address']) not in _clean(first):
        raise SquareBrowserError('unverified_pickup')
    zone = location['timezone']
    early = decode_source(schedule_packet['body'])['data']['earliest']
    ready_values = []
    for url in state.get('api_urls', []):
        p = urlsplit(url);q = parse_qs(p.query)
        if ('/' + identity['location_id'] + '/') in p.path and p.path.endswith(('/categories', '/item-availabilities')):
            for raw in q.get('ready_at', []):
                if re.fullmatch(r'[1-9][0-9]*', raw):ready_values.append(int(raw))
    asap = bool(re.search(r'asap|as soon|\bin \d+[^\n]*min', label, re.I))
    if ready_values:
        ready = ready_values[-1]
    elif _clean(label) == _clean(early['time_formatted']) or asap:
        ready = early['time_unix']
    else:
        raise SquareBrowserError('unverified_schedule')
    if type(ready) is not int or ready <= 0:
        raise SquareBrowserError('unverified_schedule')
    when = datetime.fromtimestamp(ready, ZoneInfo(zone)).isoformat()
    if not asap and _clean(label) not in (_clean(native_time_label(when, state['observed_at'], zone)),
                                         _clean(early['time_formatted']) if ready == early['time_unix'] else ''):
        raise SquareBrowserError('unverified_schedule')
    if requested == 'asap' and not asap:
        raise SquareBrowserError('asap_unavailable')
    if requested not in (None, 'asap') and when != datetime.fromisoformat(requested).astimezone(ZoneInfo(zone)).isoformat():
        raise SquareBrowserError('schedule_mismatch')
    if not location['pickup_enabled']:
        raise SquareBrowserError('pickup_unavailable')
    context = {k: identity[k] for k in ('source_url', 'owner_id', 'storefront_site_id', 'catalog_site_id', 'merchant_id', 'location_id')}
    context.update(source_schema=SOURCE_SCHEMA, order_mode='pickup', menu_key='pickup_catalog', currency='USD', timezone=zone,
        capture_date=datetime.fromisoformat(state['observed_at'].replace('Z', '+00:00')).astimezone(ZoneInfo(zone)).date().isoformat(),
        schedule={'kind': 'asap'} if asap else {'kind': 'scheduled', 'requested_for': when})
    validate_context(context)
    return context, ready, label


def observation_from_state(state, identity, context, ready, accepted_label):
    """Recompute confirmation from saved native evidence, never saved success flags."""
    b = state.get('bootstrap') or {}
    try:
        correct = (str(b['siteData']['user']['id']) == identity['owner_id']
                   and b['siteData']['site']['properties']['classicSiteID'] == identity['storefront_site_id']
                   and b['storeInfo']['merchant_id'] == identity['merchant_id'] and b['storeInfo']['currency'] == 'USD')
        header = state['header']
        correct = (correct and canonical_url(state['url']) == identity['source_url'] and not state['dialogs']
                   and not state['challenge'] and len(header) == 2 and header[0].casefold().startswith('pickup from ')
                   and _clean(identity['street_address']) in _clean(header[0]) and header[1] == accepted_label)
    except (KeyError, TypeError):
        correct = False
    if not correct:
        raise SquareBrowserError('fulfillment_context_changed')
    return {'context': context, 'confirmed': True, 'basis': 'native_and_api', 'selected_mode': 'pickup',
            'schedule_kind': context['schedule']['kind'], 'location_id': identity['location_id'],
            'effective_ready_at': ready, 'observed_at': state['observed_at']}


class SquareBrowser:
    def __init__(self, client, tab, save, pacing, *, source_url, expected_location_id=None, expected_identity=None):
        self.client,self.tab,self.save,self.pacing = client,tab,save,pacing
        self.source_url,self.expected_location_id,self.expected_identity = source_url,expected_location_id,expected_identity
        self.identity=self.context=self.ready=self.accepted_label=None
        self.actions=[]

    def state(self):
        return self.client.evaluate(self.tab, STATE)

    def checked_state(self):
        state=self.state()
        if state.get('challenge'):raise SquareBrowserError('browser_access_blocked')
        if canonical_url(state['url']) != canonical_url(self.source_url):raise SquareBrowserError('identity_mismatch')
        if self.context is not None:
            observation_from_state(state,self.identity,self.context,self.ready,self.accepted_label)
        return state

    def click(self,selector):
        self.client.click(self.tab,selector);self.actions.append({'action':'native_click','selector':selector})

    def wait(self, predicate, code):
        result=poll_until(self.state,ready=predicate,timeout_s=18,poll_s=.4,max_attempts=46)
        if not result.ready:raise SquareBrowserError(code)
        if result.value.get('challenge'):raise SquareBrowserError('browser_access_blocked')
        return result.value

    def blockers(self):
        def probe():
            state=self.state()
            for text in state.get('dialogs',[]):
                if 'cookie' not in text.casefold():continue
                for b in state['buttons']:
                    if b['text'].casefold() in ('accept all cookies','accept cookies','accept all','got it'):
                        return {'kind':'cookie_notice','selector':'[role="dialog"] button:visible:has-text('+json.dumps(b['text'])+')'}
            return None
        return dismiss_blockers(self.client,self.tab,probe,max_actions=2,timeout_s=5,poll_s=.3,
            on_dismiss=lambda found:self.actions.append({'action':'blocker_dismissed','kind':found['kind']}))

    def _fetch(self,url,label,*,bound=False):
        self.pacing.pause('request')
        before=self.checked_state() if bound else self.state()
        expression='''async url=>{const started_at=new Date().toISOString();try{
          const r=await fetch(url,{credentials:'omit',signal:AbortSignal.timeout(45000)});
          const body=await r.text();return {requested_url:url,response_url:r.url,status:r.status,
          content_type:r.headers.get('content-type'),body,started_at,finished_at:new Date().toISOString()};
          }catch(_){return {requested_url:url,response_url:url,status:0,content_type:null,body:'',
          started_at,finished_at:new Date().toISOString(),network_error:true};}}'''
        packet=self.client.evaluate(self.tab,'('+expression+')('+json.dumps(url)+')',timeout=55)
        packet.update(method='GET',credentials_mode='omit',native_before=before)
        try:packet['native_after']=self.state()
        except BaseException as error:
            packet.update(native_after=None,native_after_error_type=type(error).__name__)
            error.reference=self.save(label,packet)
            raise
        reference=self.save(label,packet)
        if packet['status']!=200:raise SquareRequestError(packet['status'],reference)
        if packet['response_url']!=url or 'application/json' not in (packet['content_type'] or ''):
            error=SquareBrowserError('invalid_response_evidence');error.reference=reference;raise error
        if bound:
            try:
                a=observation_from_state(before,self.identity,self.context,self.ready,self.accepted_label)
                b=observation_from_state(packet['native_after'],self.identity,self.context,self.ready,self.accepted_label)
                verify_fulfillment(self.context,a,b,request_started_at=packet['started_at'],request_finished_at=packet['finished_at'])
            except SquareContractError as error:error.reference=reference;raise
        return packet,reference

    def request_url(self,kind,*,page=1,per_page=200,product_ids=None):
        base=api_base(self.state());loc=self.identity['location_id']
        if kind=='catalog_page':
            path=f'/store-locations/{loc}/products';q={'page':page,'per_page':per_page,
                'include':'images,options,modifiers,category,categories,discounts,media_files,subscriptions,skus',
                'has_categories':1,'fulfillments[]':'pickup'}
        elif kind=='categories':path=f'/store-locations/{loc}/categories';q={'max_depth':2,'nested':1,'product_counts_fulfillments[]':'pickup','ready_at':self.ready}
        elif kind=='availability_batch':path=f'/locations/{loc}/item-availabilities';q={'ids[]':sorted(product_ids),'ready_at':self.ready}
        else:raise SquareBrowserError('unsupported_bulk_kind')
        return base+path+'?'+urlencode(q,doseq=True)

    def get(self,task,label):
        url=self.request_url(task['kind'],page=task.get('page',1),per_page=task.get('per_page',200),product_ids=task.get('product_ids'))
        validate_request(task,url)
        return self._fetch(url,label,bound=True)

    def _change_time(self,requested,zone):
        def is_open():return bool(self.state()['schedule_dialog'])
        def open_dialog():
            def geometry():
                return self.client.evaluate(self.tab,'''(() => {const e=document.querySelector('.site-wide-fulfillment__edit');
                 const r=e?.getBoundingClientRect();return {found:!!e,visible:!!r&&r.top>0&&r.bottom<innerHeight,
                  direction:'up',amount:Math.max(300,innerHeight*.7)};})()''')
            scroll_into_view(self.client,self.tab,geometry,max_scrolls=4,settle_s=.3)
            try:self.click('.site-wide-fulfillment__edit')
            except Exception:
                # The source's header can hide when locator actionability scrolls.
                # Recover with native keyboard focus, not programmatic activation.
                if not is_open():
                    self.client.press(self.tab,'Control+Home')
                    for _ in range(16):
                        self.client.press(self.tab,'Tab')
                        active=self.client.evaluate(self.tab,'document.activeElement.textContent.trim()')
                        if active=='Change':self.client.press(self.tab,'Enter');break
                    else:raise SquareBrowserError('schedule_control_not_reached')
            self.wait(lambda s:s['schedule_dialog'],'schedule_dialog_not_ready')
        def cleanup():
            if is_open():
                self.client.press(self.tab,'Escape')
                self.wait(lambda s:not s['schedule_dialog'],'schedule_dialog_cleanup_failed')
        with owned_dialog(is_open=is_open,open_dialog=open_dialog,cleanup=cleanup):
            state=self.state()
            if requested=='asap':
                choices=[x for x in state['radios'] if re.search('asap|as soon',x.get('label') or '',re.I)]
                if len(choices)!=1:raise SquareBrowserError('asap_unavailable')
                self.click('label:has(input[value='+json.dumps(choices[0]['value'])+'])')
            else:
                target=datetime.fromisoformat(requested).astimezone(ZoneInfo(zone))
                current=datetime.fromisoformat(state['observed_at'].replace('Z','+00:00')).astimezone(ZoneInfo(zone))
                if not 0 <= (target.date()-current.date()).days < 14:raise SquareBrowserError('unsupported_schedule_window')
                day=target.strftime('%b %-d')
                self.click('[role="dialog"] button:visible:has-text('+json.dumps(day)+')')
                value=target.strftime('%H:%M')
                self.wait(lambda s:any(r['name']=='select-time' and r['value']==value for r in s['radios']),'pickup_time_unavailable')
                self.click('label:has(input[name="select-time"][value='+json.dumps(value)+'])')
            state=self.wait(lambda s:any(b['text'].startswith('Change ') and not b['disabled'] for b in s['buttons']),
                            'schedule_confirmation_not_ready')
            buttons=[b for b in state['buttons'] if b['text'].startswith('Change ') and not b['disabled']]
            if len(buttons)!=1:raise SquareBrowserError('unsupported_schedule_confirmation')
            self.click('[role="dialog"] button:visible:has-text("Change")')
            self.wait(lambda s:not s['schedule_dialog'] and not s['dialogs'] and len(s['header'])==2,'schedule_not_accepted')

    def prepare_pickup(self,requested=None):
        self.wait(lambda s:s['bootstrap'] is not None,'restaurant_not_ready');self.blockers()
        state=self.state();base=api_base(state)
        locations,locations_ref=self._fetch(base+'/store-locations?page=1&per_page=100&include=address,free_fulfillment_conditions','locations')
        self.identity=identity_from_sources(state,locations['body'],self.source_url,
            expected_location_id=self.expected_location_id,expected_identity=self.expected_identity)
        location=parse_location_settings(locations['body'],self.identity,requested_url=self.source_url)
        ready_controls=lambda s:s['location_dialog'] or s.get('fulfillment_dialog') or (not s['dialogs'] and len(s['header'])==2)
        if not ready_controls(state) and urlsplit(state['url']).path in ('','/'):
            probe=poll_until(self.state,ready=lambda s:ready_controls(s) or (not s['dialogs'] and not s['header'] and bool(s.get('order_links'))),timeout_s=6,poll_s=.4,max_attempts=16)
            state=probe.value
            if state.get('challenge'):raise SquareBrowserError('browser_access_blocked')
            if not ready_controls(state) and not state['dialogs'] and not state['header'] and state.get('order_links'):
                brief=poll_until(self.state,ready=lambda s:ready_controls(s) or bool(s['dialogs']) or bool(s['header']),timeout_s=3,poll_s=.4,max_attempts=8)
                state=brief.value
                if state.get('challenge'):raise SquareBrowserError('browser_access_blocked')
                if not ready_controls(state) and not state['dialogs'] and not state['header'] and state.get('order_links'):
                    link=next((x for x in state['order_links'] if 'order' in x.get('text','').casefold()),state['order_links'][0])
                    self.click('a[href='+json.dumps(link['href'])+']:visible >> nth=0')
                    self.wait(lambda s:s['bootstrap'] is not None and (urlsplit(s['url']).path.rstrip('/')=='/s/order' or ready_controls(s)),
                              'pickup_controls_not_ready')
                    self.blockers()
        state=self.wait(ready_controls,'pickup_controls_not_ready')
        if not state['dialogs'] and state['header'] and not state['header'][0].casefold().startswith('pickup from '):
            # A Delivery-default header can render shortly before its Pickup/Delivery chooser.
            state=poll_until(self.state,ready=lambda s:s['location_dialog'] or bool(s.get('fulfillment_dialog')),
                             timeout_s=8,poll_s=.4,max_attempts=21).value
        if state['location_dialog'] or state.get('fulfillment_dialog'):
            if any(b['text']=='Pickup' for b in state['buttons']):
                self.click('[role="dialog"] button:visible:has-text("Pickup")')
            elif (any(b['text'] in ('Delivery','Shipping') for b in state['buttons'])
                    or not state['header'] or not state['header'][0].casefold().startswith('pickup from ')):
                raise SquareBrowserError('unverified_pickup')
            state=self.wait(lambda s:any(r['name']=='select-location' and r['value']==self.identity['location_id']
                                         for r in s['radios']),'native_location_not_found')
            radio=next((r for r in state['radios'] if r['name']=='select-location' and r['value']==self.identity['location_id']),None)
            if radio is None:raise SquareBrowserError('native_location_not_found')
            if not radio['checked']:self.click('label:has(input[name="select-location"][value='+json.dumps(radio['value'])+'])')
            state=self.state();confirm=[b['text'] for b in state['buttons'] if b['text'] in ('View menu','Update changes','Confirm location') and not b['disabled']]
            if len(confirm)!=1:raise SquareBrowserError('unsupported_location_confirmation')
            self.click('[role="dialog"] button:visible:has-text('+json.dumps(confirm[0])+')')
        try:
            self.wait(lambda s:not s['dialogs'] and len(s['header'])==2,'pickup_header_not_ready')
        except SquareBrowserError as error:
            state=self.state()
            unscheduled=location['scheduling']['schedule_pickup_enabled'] is False
            unqualified=any('/'+self.identity['location_id']+'/categories' in u and 'ready_at=' not in u for u in state['api_urls'])
            if (error.code=='pickup_header_not_ready' and not state['dialogs'] and len(state['header'])==1
                    and state['header'][0].casefold().startswith('pickup from ') and unscheduled and unqualified):
                problem=SquareBrowserError('unsupported_unqualified_pickup_context')
                problem.reference=self.save('unqualified-pickup',{'native':state,'location':location})
                raise problem from None
            raise
        if not self.state()['header'][0].casefold().startswith('pickup from '):
            raise SquareBrowserError('unverified_pickup')
        selected_asap=bool(re.search(r'asap|as soon|\bin \d+[^\n]*min',self.state()['header'][1],re.I))
        if requested is not None and not (requested=='asap' and selected_asap):
            self._change_time(requested,location['timezone'])
        state=self.state();stamp=int(datetime.fromisoformat(state['observed_at'].replace('Z','+00:00')).timestamp())
        url=base+f"/store-locations/{self.identity['location_id']}/schedule?"+urlencode({'fulfillment':'pickup','from':stamp,'to':stamp+300,'lang':'en','interval':'5m'})
        schedule,schedule_ref=self._fetch(url,'schedule')
        def confirmed(s):
            if s['dialogs'] or len(s['header'])!=2:return False
            try:derive_context(s,self.identity,location,schedule,requested=requested)
            except SquareBrowserError as error:
                if error.code in ('unverified_schedule','schedule_mismatch'):return False
                raise
            return True
        state=self.wait(confirmed,'schedule_not_accepted')
        self.context,self.ready,self.accepted_label=derive_context(state,self.identity,location,schedule,requested=requested)
        proof={'identity':self.identity,'context':self.context,'effective_ready_at':self.ready,'accepted_label':self.accepted_label,
               'requested_url':self.source_url,
               'location':location,'locations':locations_ref,'schedule':schedule_ref,'native':state,'requested':requested,
               'actions':self.actions}
        observation_from_state(state,self.identity,self.context,self.ready,self.accepted_label)
        return proof
