"""EatStreet native context and same-session GET reader using official Camoufox."""
from __future__ import annotations
from datetime import datetime, timezone
import json
import re
import requests
from menu_browser_interactions import poll_until, dismiss_blockers, scroll_into_view,InteractionError
from menu_capture_control import Pacing
from eatstreet_contract import *

STATE_JS = r'''(()=>{const visible=e=>!!e&&e.getBoundingClientRect().height>0&&getComputedStyle(e).visibility!=='hidden';
const ds=[...document.querySelectorAll('[role="dialog"],dialog,.modal')].filter(visible);
let order_state=null,order_state_error=null;try{const w=window.wrappedJSObject;const x=w.angular.element(w.document.body).injector().get('$order').getOrder();
order_state={restaurant_id:x.restId,delivery_method:x.deliveryMethod,time_type:x.orderTimeType,future_date:x.futureDate,future_time:x.futureTime,pickup_minutes:x.pickupTimeMinutes,
products_count:x.products?.length,products:[]};for(let i=0;i<(x.products?.length||0);i++){const p=x.products[i];order_state.products.push({id:p.id,quantity:p.qty})}}catch(e){order_state_error=String(e).slice(0,180)}
let time_component=null;try{const w=window.wrappedJSObject,n=w.document.querySelector('order-time-component');if(n){const q=w.angular.element(n).isolateScope();time_component={time_valid:q.timeValid,time_type:q.orderTimeType,future_date:q.futureDate,future_time:q.futureTime,today:q.today,
restaurant_flags:q.restaurant?{isOpen:q.restaurant.isOpen,isOpenForPickup:q.restaurant.isOpenForPickup,isWithinPickupHours:q.restaurant.isWithinPickupHours,currentlyOpen:q.restaurant.currentlyOpen,manuallyClosed:q.restaurant.manuallyClosed,futureOrdering:q.restaurant.futureOrdering}:null}}}catch(e){}
return {url:location.href,observed_at:new Date().toISOString(),title:document.title,text:document.body.innerText,
cookie_notice:visible(document.querySelector('button.cipa-explict-consent')),
cookie_blockers:[...document.querySelectorAll('button.cipa-explict-consent')].filter(visible).map(e=>({text:e.innerText,button:e.outerHTML,container:e.parentElement?.outerHTML.slice(0,5000)})),
order_state,order_state_error,time_component,
pickup:!!document.querySelector('#checkbox-takeout:checked,#radio-pickup:checked'),delivery:!!document.querySelector('#checkbox-delivery:checked,#radio-delivery:checked'),
inputs:[...document.querySelectorAll('input,select')].filter(visible).map(e=>({tag:e.tagName,id:e.id,type:e.type,name:e.name,value:e.value,checked:e.checked,disabled:e.disabled,
options:e.tagName==='SELECT'?[...e.options].map(o=>({text:o.text,value:o.value,selected:o.selected,disabled:o.disabled})):null,html:e.outerHTML.slice(0,6000)})),
frames:[...document.querySelectorAll('iframe')].filter(visible).map(e=>({src:e.src,title:e.title})),
days:[...document.querySelectorAll('[data-order-date]')].filter(visible).map(e=>({text:e.innerText,selected:e.getAttribute('aria-selected')==='true',html:e.outerHTML.slice(0,1200)})),
dialogs:ds.map(e=>({text:e.innerText,html:e.outerHTML.slice(0,20000)})),
jsonld:[...document.querySelectorAll('script[type="application/ld+json"]')].map(e=>e.textContent)}})()'''


class EatStreetBrowser:
    def __init__(self, client, tab, url, *, expected_id=None, pickup_at=None,pacing=None,budget=None,run_id=None,context_probe_coleslaw=False,evidence=None):
        self.client=client;self.tab=tab;self.url=canonical_url(url);self.expected_id=expected_id
        self.pickup_at=pickup_at;self.context=None;self.restaurant=None
        self.last_response=None
        self.pacing=pacing if pacing is not None else Pacing({'request':(1,2)})
        self.budget=budget;self.run_id=run_id;self.context_probe_coleslaw=context_probe_coleslaw
        self.evidence=evidence or (lambda label,value:None);self.blocker_actions=[];self.temporary_cart=False

    def dismiss(self):
        def before_click(blocker):
            if len(self.blocker_actions)>=6:raise InteractionError('Bounded blocker action limit reached')
            self.evidence('blocker-before-native-click',{'blocker':blocker,'state':self.state()})
        def on_dismiss(blocker):
            self.blocker_actions.append({'kind':blocker['kind'],'at':datetime.now(timezone.utc).isoformat()})
            self.evidence('blocker-dismissals',{'actions':self.blocker_actions,'state':self.state()})
        dismissed=dismiss_blockers(self.client,self.tab,self.blocker,max_actions=2,before_click=before_click,on_dismiss=on_dismiss)
        return dismissed

    def checked_state(self):
        self.dismiss()
        return self.state()

    def _poll(self,ready,timeout=15):
        result=poll_until(self.checked_state,ready=ready,timeout_s=timeout,poll_s=.3,max_attempts=int(timeout/.3)+2)
        if not result.ready:raise EatStreetError('native_context_unverified')
        return result.value

    def _action(self,label,operation,ready):
        error=None
        try:operation()
        except requests.RequestException as failed:error=failed
        try:state=self._poll(ready)
        except EatStreetError:
            raise EatStreetError('native_context_unverified') from error
        self.evidence(label,{'state':state,'ambiguous_transport_error':type(error).__name__ if error else None})
        return state

    def _navigate(self,url):
        self.client._post(f'/tabs/{self.tab}/navigate',{'url':url})
        return self._poll(lambda s:bool(s.get('text')) and s.get('order_state') is not None,timeout=30)

    def _checkout(self):
        state=self._navigate('https://eatstreet.com/checkout/order')
        if '/signin' in state['url']:
            snapshot_result=None
            def guest_snapshot():
                nonlocal snapshot_result
                self.dismiss()
                response=requests.get(self.client.server+f'/tabs/{self.tab}/snapshot',params={'userId':self.client.user_id},timeout=30)
                response.raise_for_status();snapshot_result=response.json()
                refs=re.findall(r'button "Continue as Guest" \[([^\]]+)\]',snapshot_result.get('snapshot',''))
                return refs[0] if len(refs)==1 else None
            guest=poll_until(guest_snapshot,timeout_s=25,poll_s=.5,max_attempts=51)
            if not guest.ready:raise EatStreetError('guest_context_unverified')
            self.evidence('guest-frame-accessibility',snapshot_result)
            state=self._action('guest-continue',lambda:self.client._post(f'/tabs/{self.tab}/click',{'ref':guest.value}),
                lambda s:'/signin' not in s['url'] and bool(s.get('text')) and s.get('order_state') is not None)
        self.evidence('guest-entry-result',state)
        return state['url']=='https://eatstreet.com/checkout/order' and any(i.get('id')=='radio-pickup' for i in state['inputs'])

    def _temporary_coleslaw(self):
        if not self.context_probe_coleslaw or self.budget is None:raise EatStreetError('pickup_context_requires_scoped_probe')
        if not self.client.user_id.startswith('eatstreet-remaining-'):raise EatStreetError('context_probe_owned_profile_required')
        current=self._navigate(self.url);self.set_pickup()
        if (current.get('order_state') or {}).get('products_count')!=0:raise EatStreetError('context_probe_cart_not_empty')
        packet=self.get('options','36056938');self.evidence('context-probe-options',packet)
        if response_body(packet,endpoint(self.context,'options','36056938'),'options')!=[]:raise EatStreetError('context_probe_not_optionless')
        self._navigate(self.url+'/options/36056938')
        state=self._poll(lambda s:s['url'].endswith('/options/36056938') and 'Add to Cart' in s['text'] and 'Coleslaw' in s['text'])
        if (state.get('order_state') or {}).get('products_count')!=0:raise EatStreetError('context_probe_cart_not_empty')
        self.evidence('context-probe-empty-before',state)
        self.temporary_cart=True # Cleanup must inspect even an ambiguous click.
        self._action('context-probe-added',lambda:self.client.click(self.tab,'#confirm-options'),
            lambda s:(s.get('order_state') or {}).get('products_count')==1 and
                [p['id'] for p in s['order_state'].get('products',[])]==[36056938])

    def _choose_time(self,label):
        state=self.checked_state()
        controls=[i for i in state['inputs'] if i.get('tag')=='SELECT' and 'timeSelection' in i.get('html','')]
        if len(controls)!=1:raise EatStreetError('pickup_time_control_unverified')
        options=[o for o in controls[0]['options'] if not o.get('disabled')]
        matches=[i for i,o in enumerate(options) if o['text']==label]
        if len(matches)!=1:raise EatStreetError('requested_pickup_time_not_offered')
        if options[matches[0]].get('selected'):return state
        def select():
            self.client.click(self.tab,'select.timeSelection');self.client.press(self.tab,'Home')
            for _ in range(matches[0]):self.client.press(self.tab,'ArrowDown')
            self.client.press(self.tab,'Enter')
        return self._action('native-time-selected',select,lambda s:any(o.get('selected') and o['text']==label
            for i in s['inputs'] if i.get('tag')=='SELECT' and 'timeSelection' in i.get('html','') for o in i.get('options',[])))

    def cleanup_probe(self):
        if not self.temporary_cart:return
        state=self.checked_state();order=state.get('order_state') or {}
        if order.get('products_count')==0:
            self.temporary_cart=False;self.evidence('context-probe-empty-after',state);return
        if order.get('products_count')!=1 or [p['id'] for p in order.get('products',[])]!=[36056938]:
            raise EatStreetError('context_probe_unexpected_cart')
        self._action('context-probe-removed',lambda:self.client.click(self.tab,'#remove-item[title="Remove Coleslaw"]'),
            lambda s:(s.get('order_state') or {}).get('products_count')==0)
        self.temporary_cart=False;self.evidence('context-probe-empty-after',self.state())

    def state(self): return self.client.evaluate(self.tab,STATE_JS)

    def ready(self):
        p=poll_until(self.state,ready=lambda s:'Takeout' in s['text'] and 'Loading Menu' not in s['text'],timeout_s=30,poll_s=.5,max_attempts=61)
        if not p.ready: raise EatStreetError('restaurant_not_ready')
        return p.value

    def blocker(self):
        s=self.state()
        if s.get('cookie_notice'):
            return {'kind':'cookie_notice','selector':'button.cipa-explict-consent'}
        for d in s.get('dialogs',[]):
            if 'Item Cannot be Added' in d['text']:
                return {'kind':'item_unavailable','selector':'.modal-dialog button:has-text("OK")'}
        return None

    def set_pickup(self):
        self.ready();self.dismiss()
        current=self.state()
        if not current['pickup'] and 'Takeout Unavailable' in current['text']:
            self.pickup_selection_unavailable=True
            return current # Source/context limitation; never click a disabled control.
        if not current['pickup']:
            # A single native click; timeout is observable failure, never a blind toggle.
            self.client.click(self.tab,'#checkbox-takeout')
            if not poll_until(self.state,ready=lambda s:s['pickup'],timeout_s=10,poll_s=.3).ready:
                raise EatStreetError('pickup_selection_unverified')

    def accept_schedule(self, requested):
        when=instant(requested).astimezone(ZoneInfo(self.context['timezone']))
        if when.date().isoformat()!=self.context['capture_date']:
            raise EatStreetError('unsupported_native_other_day_schedule')
        self._choose_time(when.strftime('%I:%M %p').lstrip('0'))

    def get(self, kind, product_id=None):
        url=endpoint(self.context,kind,product_id)
        self.dismiss()
        self.pacing.pause('request')
        token=self.budget.source(self.run_id,url,kind,product_id) if self.budget else None
        try:packet=self.client.evaluate(self.tab,r'''(async url=>{if(new URL(url).origin!==location.origin)throw Error('origin');
const started_at=new Date().toISOString();const r=await fetch(url,{credentials:'include',signal:AbortSignal.timeout(45000)});
return {requested_url:url,url:r.url,status:r.status,content_type:r.headers.get('content-type'),body:await r.text(),started_at,finished_at:new Date().toISOString()};})('''+json.dumps(url)+')',timeout=55)
        except BaseException as error:
            if token:self.budget.result(token,error=error)
            raise
        if token:self.budget.result(token,packet=packet)
        self.last_response=packet
        return packet

    def prepare(self):
        self.set_pickup()
        # Descriptor is provisional until restaurant identity and native acceptance agree.
        self.context={'source_schema':SOURCE_SCHEMA,'source_url':self.url,'slug':self.url.rsplit('/',1)[1],
                      'restaurant_id':native_id(self.expected_id or '1'),'order_mode':'pickup','timezone':'America/New_York',
                      'inventory_scope':'served_bulk_catalog','query':{'isWhiteLabelContext':False},
                      'schedule':requested_schedule(self.pickup_at)}
        packet=self.get('restaurant')
        from eatstreet_data import parse_restaurant
        row=response_body(packet,endpoint(self.context,'restaurant'),'restaurant')
        self.restaurant=parse_restaurant(row,self.url,self.expected_id)
        self.context.update(restaurant_id=self.restaurant['restaurant_id'],timezone=self.restaurant['timezone'])
        self.context['capture_date']=instant(packet['started_at']).astimezone(ZoneInfo(self.context['timezone'])).date().isoformat()
        validate_context(self.context)
        if not self._checkout():
            if not self.context_probe_coleslaw:
                self._navigate(self.url);self.set_pickup()
                return packet
            self._temporary_coleslaw()
            if not self._checkout():raise EatStreetError('guest_checkout_unverified')
        if not self.state()['pickup']:
            self._action('checkout-pickup-selected',lambda:self.client.click(self.tab,'#radio-pickup'),lambda s:s['pickup'])
        if self.context['schedule']['kind']=='scheduled':self.accept_schedule(self.pickup_at)
        else:self._choose_time('ASAP')
        self._poll(lambda s:native_schedule(self.context,s)==self.context['schedule'])
        self.evidence('native-time-accepted-before-empty',self.state())
        self.evidence('frontend-availability-rules',self.client.evaluate(self.tab,r'''(()=>{const w=window.wrappedJSObject,a=w.angular.element(w.document.body).injector().get('$restaurant'),out={};for(const k of ['isOpen','isOpenMethod','isOpenForPickup','isWithinPickupTimeInShift','isTakeoutAvailable','isFutureTakeoutAvailable','getOrderingAbility','isClosed'])out[k]=String(a[k]).slice(0,7000);return out})()'''))
        # The scoped cart is needed only to enter this native surface. The
        # accepted controls remain mounted after removal, before source reads.
        self.cleanup_probe()
        self._poll(lambda s:native_schedule(self.context,s)==self.context['schedule'])
        return packet

    def observation(self):
        s=self.checked_state();row=self.restaurant['raw']
        blocked=bool(s.get('dialogs'))
        actual=native_schedule(self.context,s)
        accepted=not blocked and actual==self.context['schedule']
        return {'context':self.context,'observed_at':s['observed_at'],'selected_mode':'pickup' if s['pickup'] else 'delivery',
                'schedule':self.context['schedule'],'accepted':accepted,'blocked':blocked,'basis':'native_accepted',
                'evidence':{'native':s,'actual_native_schedule':actual,'source_currently_open':row.get('currentlyOpen'),
                    'source_pickup_hours':row.get('isWithinPickupHours'),'interpretation':'native_guest_controls_v1',
                    'inactive_future_fields':'retained raw; ignored only when active Now and selected ASAP/pickup minutes agree'}}

    def recover(self):
        # Read-only recovery certifies the state; it never replays an uncertain click.
        o=self.observation()
        if o['accepted']:return True
        native=o['evidence']['native'];order=native.get('order_state') or {}
        return bool(o['selected_mode']=='pickup' and str(order.get('restaurant_id'))==self.context['restaurant_id']
                    and not native['dialogs'] and native['url'].startswith(self.url))
