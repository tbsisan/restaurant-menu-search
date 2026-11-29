"""Native pickup context and browser-session structured reads for Blizzfull."""
import json
from blizzfull_contract import *
from blizzfull_data import parse_document,parse_catalog
from menu_browser_interactions import poll_until,dismiss_blockers,close_dialog
from menu_capture_control import Pacing
STATE=r'''(()=>{const w=window.wrappedJSObject,b=w.BLIZZFULL||{},n=b.nova||{},bridge=n.appStore?.restaurant,ri=bridge?.instance,r=b.restaurant||{},om=n.orderModel,os=n.orderBridge?.state,o=om||b.order||{},t=document.body?.innerText||'',tail=t.slice(t.lastIndexOf('Your Order'));let open=null;try{if(typeof bridge?.isOpen==='function')open=bridge.isOpen('take-out')}catch{}return {url:location.href,observed_at:new Date().toISOString(),runtime_verified:!!(ri&&om&&os),is_open:open,restaurant:{id:ri?.restaurantID||r.id||r.restaurantID,location_id:ri?.locationID||r.locationID,name:r.name,takingOrders:r.takingOrders,hardClose:r.hardClose,closedUntil:r.closedUntil,pickupFutureOnly:r.pickupFutureOnly},order:{restaurant_id:om?.restaurant?.restaurantID||o.restaurantID,location_id:om?.restaurant?.locationID||o.locationID,type:o.type,bridge_type:os?.type,delayedTime:o.delayedTime,item_count:o.items?.length},pickup_label:/\bPickup\b/.test(tail),asap_label:/\bASAP\b/.test(tail),dialogs:[...document.querySelectorAll('[role="dialog"],dialog[open]')].filter(e=>e.getBoundingClientRect().height>0).map(e=>e.innerText.slice(0,150)),sidebar:tail.slice(0,1000)}})()'''
BLOCKER=r'''(()=>{const ds=[...document.querySelectorAll('[role="dialog"],dialog[open]')].filter(e=>e.getBoundingClientRect().height>0);for(const d of ds){if(/How would you like your order\?/.test(d.innerText)&&[...d.querySelectorAll('button')].some(e=>/^Pick it up\b/.test(e.innerText)))return {kind:'pickup_choice',selector:'role=button[name="Pick it up Ready for you at the restaurant."]'};}return null})()'''
class BlizzfullBrowser:
    def __init__(self,client,tab,url,*,restaurant_id=None,location_id=None,pickup_at=None,pacing=None,save=None,max_requests=8,custom_domain_verified=False):
        require_supported(pickup_at=pickup_at);self.client,self.tab=client,tab;self.url=canonical_url(url,allow_custom=custom_domain_verified);self.expected_restaurant_id=restaurant_id;self.expected_location_id=location_id;self.custom_domain_verified=custom_domain_verified;self.pacing=pacing or Pacing({'request':(1,2)});self.save=save or (lambda *a:None);self.max_requests=max_requests;self.requests=0;self.context=None;self.owns_dialog=False
    def state(self):return self.client.evaluate(self.tab,STATE)
    def blockers(self):
        # Only the observed initial fulfillment chooser is recognized.
        return dismiss_blockers(self.client,self.tab,lambda:self.client.evaluate(self.tab,BLOCKER),max_actions=1)
    def prepare(self):
        result=poll_until(self.state,ready=lambda s:s['restaurant'].get('id') is not None and s['order'].get('type') is not None and s['pickup_label'],timeout_s=30,poll_s=.5,max_attempts=61)
        if not result.ready:raise BlizzfullError('native_menu_not_ready')
        self.blockers();html=self.client.evaluate(self.tab,'document.documentElement.outerHTML');self.save('initial-native-document',{'body':html,'source_url':self.url,'observed_at':now()})
        source=parse_document(html);catalog=parse_catalog(source,self.url,self.expected_restaurant_id,self.expected_location_id);r=catalog['restaurant']
        self.context={'source_schema':SCHEMA,'source_url':self.url,'restaurant_id':r['id'],'location_id':r['location_id'],'timezone':r['timezone'],'currency':'USD','order_mode':'pickup','schedule':{'kind':'asap'},'custom_domain_verified':self.custom_domain_verified}
        self.catalog=catalog;validate_context(self.context);return catalog
    def observation(self):
        s=self.state();r=s['restaurant'];o=s['order'];c=self.context
        accepted=native_accepted(s,c,self.url,self.custom_domain_verified)
        return {'context':c,'observed_at':s['observed_at'],'accepted':bool(accepted),'basis':'native_pickup_asap_runtime_order_and_current_open_state','native':s}
    def get(self,kind,pid=None):
        if self.requests>=self.max_requests:raise BlizzfullError('source_request_budget_exhausted')
        url=self.url+'?orderType=take-out' if kind=='catalog' else detail_url(self.context,pid)
        self.requests+=1;self.pacing.pause('request')
        p=self.client.evaluate(self.tab,'''(async url=>{const started_at=new Date().toISOString();const r=await fetch(url,{credentials:'include',signal:AbortSignal.timeout(45000)});return {requested_url:url,url:r.url,status:r.status,content_type:r.headers.get('content-type'),body:await r.text(),started_at,finished_at:new Date().toISOString()}})('''+json.dumps(url)+')',timeout=55)
        self.last_response=p;self.last_reference=self.save('source-'+kind,p)
        if p['status']!=200:
            error=BlizzfullError('source_http_error');error.http_status=p['status'];raise error
        if p['url']!=url:raise BlizzfullError('response_destination_mismatch')
        if kind=='catalog':
            if str(p.get('content_type')or'').split(';')[0].lower()!='text/html':raise BlizzfullError('source_content_type')
            parse_document(p['body'])
        else:response_json(p,url)
        return p
    def recover(self):return self.observation()['accepted']
    def close_owned_dialog(self):
        if self.owns_dialog:
            close_dialog(self.client,self.tab,lambda:bool(self.client.evaluate(self.tab,"!!document.querySelector('button[aria-label=\"Close\"]')")),max_presses=1)
            self.owns_dialog=False
