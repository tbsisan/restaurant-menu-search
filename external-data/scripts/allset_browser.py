"""Allset browser transport and native pickup-only/current-menu verification."""
import json,re
from collections import Counter
from allset_contract import *
from allset_data import parse_catalog
from menu_browser_interactions import dismiss_blockers,poll_until,InteractionError
from menu_capture_control import Pacing

STATE=r'''(()=>{const w=window.wrappedJSObject,s=w.INITIAL_STATE,r=s?.restaurants?.[s.selectedRestaurant],visible=e=>!!e&&e.getBoundingClientRect().height>0&&getComputedStyle(e).display!=='none';let t=document.body?.innerText||'';
return {url:location.href,observed_at:new Date().toISOString(),restaurant:r?{id:r.id,slug:r.slug,title:r.title,address:r.address,type:r.type,isPaused:r.isPaused}:null,
checkout:s?.checkout?{orderType:s.checkout.orderType,visitAt:s.checkout.visitAt}:null,
ready:/Ready in \d+(?:-\d+)? mins/.test(t),closed:/not accepting orders|currently closed|opens (?:at|tomorrow)/i.test(t),
cookie:visible(document.querySelector('#onetrust-banner-sdk')),
dialogs:[...document.querySelectorAll('[role="dialog"],dialog[open]')].filter(visible).map(e=>e.innerText.slice(0,160)),
menu_buttons:[...document.querySelectorAll('button')].filter(e=>visible(e)&&/Available until/.test(e.innerText)).map(e=>e.innerText),
cards:[...document.querySelectorAll('button')].filter(e=>e.querySelector('h3')&&visible(e)).map(e=>({name:e.querySelector('h3').innerText,text:e.innerText})),text:t.slice(0,900)}})()'''

class AllsetBrowser:
    def __init__(self,client,tab,url,*,restaurant_id=None,menu_id=None,pickup_at=None,pacing=None,save=None,max_requests=8):
        require_supported(pickup_at=pickup_at)
        self.client,self.tab,self.url=client,tab,canonical_url(url)
        self.expected_id=restaurant_id;self.menu_id=identifier(menu_id);self.pacing=pacing or Pacing({'request':(1,2)})
        self.save=save or (lambda *a:None);self.requests=0;self.max_requests=max_requests;self.context=None;self.catalog=None;self.query_runner=None
    def state(self):return self.client.evaluate(self.tab,STATE)
    def blockers(self):
        def probe():return {'kind':'onetrust','selector':'#onetrust-reject-all-handler'} if self.state()['cookie'] else None
        return dismiss_blockers(self.client,self.tab,probe,max_actions=2,timeout_s=3,poll_s=.2)
    def query(self,operation,ident):
        if self.requests>=self.max_requests:raise AllsetError('source_request_budget_exhausted')
        self.requests+=1;self.pacing.pause('request');payload=request_payload(operation,ident)
        js='''(async p=>{const started_at=new Date().toISOString();const r=await fetch('''+json.dumps(ENDPOINT)+''',{method:'POST',credentials:'omit',headers:{'Content-Type':'application/json'},body:JSON.stringify(p),signal:AbortSignal.timeout(45000)});return {requested_url:'''+json.dumps(ENDPOINT)+''',url:r.url,method:'POST',operation:p.operationName,variables:p.variables,query_sha_context:'source_documents_v1',status:r.status,content_type:r.headers.get('content-type'),body:await r.text(),started_at,finished_at:new Date().toISOString()}})('''+json.dumps(payload)+')'
        packet=self.client.evaluate(self.tab,js,timeout=55);self.last_response=packet;self.last_reference=self.save('source-'+operation,packet)
        try:response_body(packet,operation,ident)
        except AllsetError as error:
            error.http_status=packet['status'];raise
        return packet
    def prepare(self):
        ready=poll_until(self.state,ready=lambda s:bool(s['restaurant'] and s['cards']),timeout_s=30,poll_s=.5,max_attempts=61)
        if not ready.ready:raise AllsetError('native_menu_not_ready')
        self.blockers();s=self.state();r=s['restaurant'];rid=identifier(r['id'])
        if canonical_url(s['url'])!=self.url or r['slug']!=self.url.rsplit('/',1)[1] or self.expected_id and rid!=self.expected_id:raise AllsetError('restaurant_identity_mismatch')
        packet=(self.query_runner or self.query)('GetMenusByRestaurantId',rid);c=parse_catalog(response_body(packet,'GetMenusByRestaurantId',rid),rid,self.menu_id)
        self.catalog=c;zone=(c['menu']['declared_schedule'] or {}).get('timeZone')
        if not zone:raise AllsetError('unsupported_restaurant_timezone')
        self.context={'source_schema':SCHEMA,'source_url':self.url,'restaurant_id':rid,'menu_id':self.menu_id,'currency':'USD','order_mode':'pickup','schedule':{'kind':'asap'},'timezone':zone}
        title=c['menu']['name'];selector='button:has-text('+json.dumps(title,ensure_ascii=False)+')'
        if not self.cards_match(self.state(),c):
            self.client.click(self.tab,selector)
        result=poll_until(self.state,ready=lambda s:self.cards_match(s,c),timeout_s=15,poll_s=.3,max_attempts=52)
        if not result.ready:raise AllsetError('native_catalog_mismatch')
        self.save('native-prepared',result.value)
        return c
    @staticmethod
    def cards_match(s,c):
        try:
            actual=Counter((' '.join(x['name'].split()),int(round(float(re.findall(r'\$([\d.,]+)',x['text'])[-1].replace(',',''))*100))) for x in s['cards'])
            expected=Counter((' '.join(x['name'].split()),x['price_cents']) for x in c['items'])
            return actual==expected
        except (ValueError,KeyError,IndexError):return False
    @staticmethod
    def menu_available(s,c):
        title=' '.join(c['menu']['name'].split())
        return any(' '.join(label.splitlines()[0].split())==title and 'Available until' in label for label in s.get('menu_buttons',[]))
    def observation(self):
        self.blockers();s=self.state();r=s['restaurant'] or {};checkout=s['checkout'] or {}
        accepted=native_mode_matches(self.context,s) and self.cards_match(s,self.catalog) and self.menu_available(s,self.catalog)
        return {'context':self.context,'observed_at':s['observed_at'],'accepted':bool(accepted),'basis':'pickup_only_regular_storefront_and_native_menu','native':s,'inactive_regular_date':'retained raw, not used as a scheduled request; scheduled contexts are unsupported'}
    def recover(self):return self.observation()['accepted']
