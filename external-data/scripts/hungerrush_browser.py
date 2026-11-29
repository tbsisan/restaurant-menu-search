"""Observed native Carryout transitions and bounded same-origin idempotent reads."""
import json
import hashlib
import re
from urllib.parse import urlencode,urlsplit,unquote
import requests
from bs4 import BeautifulSoup
from menu_browser_interactions import poll_until,InteractionError,scroll_into_view
from hungerrush_contract import *
from hungerrush_data import parse_shell

STATE=r'''(()=>({url:location.href,observed_at:new Date().toISOString(),html:document.documentElement.outerHTML,
 text:document.body.innerText, dialogs:[...document.querySelectorAll('[role="dialog"]')].filter(e=>e.getBoundingClientRect().height>0).map(e=>({text:e.innerText})),
 carryout:!!document.querySelector('#carryout'), item_dialog:!!document.querySelector('input[name="prefix"]')}))()'''

def scrub(value):
    if isinstance(value,dict):return {k:('[REDACTED]'if k.lower()in ('clienttoken','apikey','__requestverificationtoken')and v else scrub(v))for k,v in value.items()}
    if isinstance(value,list):return [scrub(x)for x in value]
    if isinstance(value,str):
        value=re.sub(r'(<input\b(?=[^>]*name="__RequestVerificationToken")[^>]*value=")[^"]*',r'\1[REDACTED]',value)
        value=re.sub(r'(clientToken\s*:\s*")[^"]*',r'\1[REDACTED]',value)
        value=re.sub(r'([?&](?:key|api_key|access_token|token)=)[^&"\s<>]+',r'\1[REDACTED]',value,flags=re.I)
    return value

class HungerRushBrowser:
    def __init__(self,client,tab,save,pacing):self.client,self.tab,self.save,self.pacing=client,tab,save,pacing;self.identity=None;self.get_limit=None;self.get_count=0;self.native_diagnostics=[]
    def click_once(self,selector):
        try:self.client.click(self.tab,selector)
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code!=502:
                e.native_action=True;raise
            row={'kind':'native_action_response_ambiguous','http_status':502,'action_retried':False,'verification':'bounded_read_postcondition_required'}
            self.native_diagnostics.append(row);self.save('native-action-diagnostic',row)
    def post_action_state(self):
        try:return self.state()
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code!=502:raise
            self.save('native-read-diagnostic',{'kind':'transitional_state_read_failed','http_status':502,'action_retried':False})
            return None
    def before_get(self,url):
        if self.get_limit is not None and self.get_count>=self.get_limit:raise HungerRushError('source_get_budget_exhausted')
        self.get_count+=1;self.save('source-get-intent',{'ordinal':self.get_count,'limit':self.get_limit,'url':url})
    def state(self):return scrub(self.client.evaluate(self.tab,STATE))
    def checked_state(self):
        s=self.state()
        if self.identity:
            current=parse_shell(s['html'],s['url'])
            if current['identity']!={k:v for k,v in self.identity.items()if k!='bundle_sha256'} or current['mode_selected']!='pickup':raise HungerRushError('context_changed')
        if any(any(w in d['text'].lower()for w in ('captcha','verify you','access denied'))for d in s['dialogs']):raise HungerRushError('browser_access_blocked')
        return s
    def prepare(self,requested_time=None):
        if requested_time not in (None,'asap'):raise HungerRushError('unsupported_scheduled_pickup')
        s=self.state();self.save('initial-native',s)
        entry=BeautifulSoup(s['html'],'html.parser');carry=entry.select_one('#carryout')
        if carry is not None and carry.get('data-url')==''and entry.select_one('#Zip')and entry.select_one('#findStore'):raise HungerRushError('store_selection_required')
        if urlsplit(s['url']).path.lower()=='/order/ordertype':
            found=poll_until(lambda:self.client.evaluate(self.tab,"!!document.querySelector('#carryout')"),timeout_s=10,poll_s=.25)
            if not found.ready:raise HungerRushError('carryout_control_missing')
            self.pacing.pause('request');self.click_once('label[for="carryout"]')
            def ready_shell(x):
                if not x or '/order/menu/'not in urlsplit(x['url']).path.lower():return False
                try:return parse_shell(x['html'],x['url'])['mode_selected']=='pickup'
                except HungerRushError:return False
            r=poll_until(self.post_action_state,ready=ready_shell,timeout_s=15,poll_s=.25)
            if not r.ready:raise HungerRushError('browser_state_unavailable'if r.value is None else'carryout_action_unverified')
            s=r.value
        setup=parse_shell(s['html'],s['url']);self.identity=setup['identity']
        if setup['mode_selected']!='pickup':raise HungerRushError('pickup_unverified')
        self.save('carryout-native',s)
        bundle_url=self.identity['bundle_url']
        p=urlsplit(bundle_url)
        if p.hostname!=urlsplit(s['url']).hostname or p.path!='/bundles/jsapplibs':raise HungerRushError('unsupported_source_bundle')
        self.pacing.pause('request');self.before_get(bundle_url)
        bundle=self.client.evaluate(self.tab,'''(async(url)=>{const started_at=new Date().toISOString();const r=await fetch(url,{credentials:'same-origin',signal:AbortSignal.timeout(45000)});return {url:r.url,requested_url:url,status:r.status,content_type:r.headers.get('content-type'),body:await r.text(),started_at,finished_at:new Date().toISOString()};})('''+json.dumps(bundle_url)+')',timeout=55)
        bundle=scrub(bundle);bundle_ref=self.save('source-bundle',bundle)
        if bundle.get('status')!=200 or bundle.get('url')!=bundle_url or (bundle.get('content_type')or'').split(';')[0]!='text/javascript':raise HungerRushError('unsupported_source_bundle')
        if 'loadItem = function'not in bundle['body']or 'showModPrice'not in bundle['body']:raise HungerRushError('unsupported_source_generation')
        self.identity['bundle_sha256']=hashlib.sha256(bundle['body'].encode()).hexdigest()
        # No accepted-time surface is demonstrated. Preserve exact negative claim.
        return {'identity':self.identity,'context':context(self.identity,requested_time=requested_time,source_order_type=setup['source_order_type']),
                'native':s,'source_bundle':bundle_ref,'native_diagnostics':self.native_diagnostics,'time_verification':'preview_only_no_accepted_pickup_time'}
    def native_visible(self,selector):
        def probe():
            return self.client.evaluate(self.tab,'''(()=>{const e=document.querySelector('''+json.dumps(selector)+''');if(!e)return {found:false};const r=e.getBoundingClientRect();return {found:true,visible:r.height>0&&r.top>=5&&r.bottom<innerHeight-5,direction:r.top<5?'up':'down',amount:Math.max(200,Math.min(600,Math.abs(r.top-innerHeight/2)))};})()''')
        return scroll_into_view(self.client,self.tab,probe,max_scrolls=5,settle_s=.3)
    def confirm_item(self,item):
        if not item['has_options']:return {'opened':False,'reason':'unsafe_additem_branch_not_clicked'}
        selector='[data-item-id="'+item['item_id']+'"][data-item-hasoptions="True"]'
        # Native category navigation makes the observed source tile visible.
        category=item['memberships'][0]
        current=self.checked_state();roster=parse_shell(current['html'],current['url'])['categories']
        match=[r for r in roster if r['url']==category]
        if len(match)!=1:raise HungerRushError('native_category_binding_missing')
        parsed=urlsplit(category);relative=unquote(parsed.path+('?' + parsed.query if parsed.query else ''))
        # The landing menu's observed empty-ID .menugroup tiles navigate by href;
        # hidden data-endpoint links are also present and must not be clicked.
        tile='a.menugroup[data-item-id=""][href='+json.dumps(match[0]['raw_attributes']['href'])+']'
        nav='[data-endpoint='+json.dumps(relative)+']'
        cat=self.client.evaluate(self.tab,'''((selectors)=>selectors.find(s=>{const e=document.querySelector(s);return e&&e.getBoundingClientRect().height>0;})||null)('''+json.dumps([tile,nav])+')')
        if not cat:raise HungerRushError('native_category_control_missing')
        self.native_visible(cat);self.pacing.pause('request');self.click_once(cat)
        r=poll_until(lambda:self.client.evaluate(self.tab,'!!document.querySelector('+json.dumps(selector)+')'),timeout_s=10,poll_s=.25)
        if not r.ready:raise HungerRushError('native_item_not_found')
        self.native_visible(selector);self.pacing.pause('request');self.click_once(selector)
        r=poll_until(self.post_action_state,ready=lambda s:bool(s)and(s['item_dialog']or any('Select Your Order Type'in d['text']for d in s['dialogs'])),timeout_s=10,poll_s=.25)
        if not r.ready:raise HungerRushError('browser_state_unavailable'if r.value is None else'item_native_action_unverified')
        s=r.value
        if any('Select Your Order Type'in d['text']for d in s['dialogs']):
            if not self.client.evaluate(self.tab,"!!document.querySelector('#Carryout:checked')"):self.click_once('label[for="Carryout"]')
            self.pacing.pause('request');self.click_once('[role="dialog"] button:has-text("Proceed")')
            r=poll_until(self.post_action_state,ready=lambda x:bool(x)and x['item_dialog']and not any('Select Your Order Type'in d['text']for d in x['dialogs']),timeout_s=10,poll_s=.25)
            if not r.ready:raise HungerRushError('browser_state_unavailable'if r.value is None else'confirmation_action_unverified')
            s=r.value
        self.save('item-native',s)
        return {'opened':True,'native':s}
    def get(self,url,kind,item_id=None):
        validate_request(url,self.identity,kind=kind,item_id=item_id);before=self.checked_state();self.pacing.pause('request')
        self.before_get(url)
        headers={'X-Requested-With':'XMLHttpRequest'}if kind=='detail'else{}
        expression='''(async(url,headers)=>{const started_at=new Date().toISOString();const r=await fetch(url,{method:'GET',credentials:'same-origin',headers,signal:AbortSignal.timeout(45000)});return {url:r.url,requested_url:url,status:r.status,content_type:r.headers.get('content-type'),body:await r.text(),started_at,finished_at:new Date().toISOString()};})('''+json.dumps(url)+','+json.dumps(headers)+')'
        packet=self.client.evaluate(self.tab,expression,timeout=55)
        if not isinstance(packet,dict):raise HungerRushError('invalid_response_evidence')
        try:packet['body']=json.dumps(scrub(json.loads(packet['body'])),ensure_ascii=False)
        except ValueError:packet['body']=scrub(packet['body'])
        packet.update(method='GET',credentials_mode='same-origin',header_names=list(headers),native_before={'url':before['url'],'mode':'pickup'})
        ref=self.save(kind+'-response',packet) # Persist rejected bodies before schema validation.
        if packet['status']!=200:
            error=HungerRushError('source_http_error');error.status=packet['status'];error.reference=ref;raise error
        after=self.checked_state();packet['native_after']={'url':after['url'],'mode':'pickup'}
        return packet,ref
    def detail_url(self,item):
        # The observed ordinary-tile click handler calls loadItem with ID/name/
        # hasOptions only. Its helper supports optional style/size, but these raw
        # tile attributes are not arguments in this demonstrated request context.
        query={'Id':self.identity['business_id'],'ItemId':item['item_id']}
        return 'https://'+urlsplit(self.identity['source_url']).hostname+'/Order/Item?'+urlencode(query)
