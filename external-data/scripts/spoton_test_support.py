"""Synthetic native/REST transport over preserved SpotOn source fixtures."""
from copy import deepcopy
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
from urllib.parse import urlsplit,parse_qs,urlencode

F=Path(__file__).parent/'fixtures/spoton-v1'
URL='https://order.spoton.com/gregorios-212/wyandotte-mi/BL-CFED-9C78-6BFB/pickup'
BREAD='22s1f3px4nbz3bgjoihcy2vhxu'
GARLIC='f4fv1z22qzf1jp3fcmqxmxtnwy'


def load(name):return json.loads((F/name).read_text())


class Client:
    def __init__(self):
        self.clock=datetime(2026,11,16,16,tzinfo=timezone.utc)
        self.proxy={'host':'fixture.invalid','port':8080,'username':'fixture','password':'fixture'}
        self.route_verified=False;self.egress_evidence=None;self.official=True;self.opened=0;self.closed=[]
        self.confirm=True;self.cookie=False;self.transient_cookie=False;self.no_modal_reads=0;self.incomplete_setup_reads=0
        self.unknown=False;self.picker=False;self.pickup=True;self.asap=False
        self.schedule_mode='custom_time';self.schedule_disabled=False;self.schedule_click_sticks=True
        self.accepted='2026-11-17T16:30:00-05:00';self.options=['2026-11-17T16:30:00-05:00','2026-11-17T16:45:00-05:00','2026-11-17T17:00:00-05:00']
        self.index=0;self.calls=[];self.actions=[];self.counts={};self.failures={};self.interrupt=None;self.after_fetch=None;self.mutate=None
        self.fail_cleanup=False;self.api_urls=[]
    def now(self):
        self.clock+=timedelta(milliseconds=100);return self.clock.isoformat()
    def health(self):return self.official
    def open_tab(self,*_):
        self.opened+=1;self.route_verified=True;self.confirm=True
        self.egress_evidence={'verified':True,'browser_sha256':'a'*64,'direct_sha256':'b'*64,'verified_at':self.now()};return 'fixture-tab'
    def close_tab(self,tab,**kw):
        self.closed.append(('tab',tab))
        if self.fail_cleanup:raise RuntimeError('Synthetic close failure')
    def close_session(self,**kw):self.closed.append(('session',None))
    def screenshot(self,tab):return b'fixture-image'
    def state(self):
        from spoton_browser import native_time_label
        at=self.now();dialogs=[]
        if self.cookie:dialogs=[{'label':'Cookie notice','text':'Cookie notice','buttons':[{'text':'Dismiss','aria':None,'disabled':False}]}]
        elif self.unknown:dialogs=[{'label':'Unknown','text':'Unknown blocker','buttons':[]}]
        elif self.confirm:dialogs=[{'label':'Confirm pickup time','text':'Confirm pickup time Tomorrow at 4:30 PM','buttons':[{'text':'Yes, schedule pickup','aria':None,'disabled':False}]}]
        elif self.picker:dialogs=[{'label':'Pickup time','text':'Pickup time','buttons':[{'text':'Update','aria':None,'disabled':False}]}]
        no_modal=self.no_modal_reads>0
        if no_modal:self.no_modal_reads-=1;dialogs=[]
        transient=self.transient_cookie and self.cookie
        if transient:self.transient_cookie=False;self.cookie=False
        return {'url':URL,'observed_at':at,'identity':{'merchant_id':'BL-CFED-9C78-6BFB','location_id':'Location396','business_alias':'5f6000fe9adef368fd84d29e'},
            'body_header':"Gregorio's Pickup From 2356 Biddle Ave Wyandotte"if not self.confirm or no_modal else 'Menu waiting for confirmation',
            'lead_time':{'text':'Enter address'if transient else 'ASAP'if self.asap else native_time_label(self.accepted,at,'America/New_York'),'aria':'Pickup time'},
            'modes':[{'value':'pickup','checked':self.pickup,'disabled':False},{'value':'delivery','checked':not self.pickup,'disabled':False}],
            'dialogs':dialogs,'selected_time':self.options[self.index]if self.picker else None,
            'time_options':[{'value':v,'text':v,'disabled':False}for v in self.options]if self.picker and self.schedule_mode=='custom_time' else [],
            'pickup_time_modes':[{'value':v,'checked':v==self.schedule_mode,'disabled':self.schedule_disabled if v=='custom_time'else False}
                                 for v in ('asap','custom_time')]if self.picker else [],
            'api_urls':list(self.api_urls),'challenge':False}
    def evaluate(self,tab,expression,**kw):
        if 'SPOTON_SETUP_V1'in expression:
            d=load('identity-source.json')
            if self.incomplete_setup_reads:self.incomplete_setup_reads-=1;d['jsonld']={}
            return {'url':URL,'observed_at':self.now(),**{k:d[k]for k in ('merchantData','digital_location','jsonld','recommendations')}}
        if 'SPOTON_STATE_V1'in expression:return self.state()
        if 'getBoundingClientRect'in expression:return {'found':True,'visible':True,'direction':'up','amount':500}
        if 'await fetch(url'in expression:
            url=json.loads(expression.rsplit(')(',1)[1][:-1]);p=urlsplit(url)
            route='type'if '/ordertypes/'in p.path else 'catalog'if p.path.endswith('/menu-groups')else'detail'
            self.counts[route]=number=self.counts.get(route,0)+1;self.calls.append((route,url))
            if self.interrupt==(route,number):raise KeyboardInterrupt
            body=load('pickup-order-type.json')if route=='type'else load('catalog.json')if route=='catalog'else load('bread-basket.json')if p.path.endswith(BREAD)else load('garlic-butter.json')
            if self.mutate:body=self.mutate(route,number,deepcopy(body))
            packet={'method':'GET','requested_url':url,'response_url':url,'status':self.failures.get((route,number),200),
                    'content_type':'application/json','body':json.dumps(body,separators=(',',':')),'started_at':self.now(),'finished_at':self.now()}
            if self.after_fetch:self.after_fetch(route,number)
            return packet
        raise AssertionError('Unexpected read-only expression')
    def click(self,tab,selector):
        self.actions.append(('click',selector))
        if 'Dismiss'in selector:self.cookie=False
        elif 'Yes, schedule pickup'in selector:self.confirm=False
        elif 'custom_time'in selector:
            if self.schedule_click_sticks:self.schedule_mode='custom_time'
        elif 'input[type="radio"]'in selector:self.pickup=True
        elif 'lead-time'in selector:self.picker=True
        elif 'time-dropdown'in selector:pass
        elif 'Update'in selector:
            self.accepted=self.options[self.index];self.picker=False
            self.api_urls.append('https://order.spoton.com/api/merchants/BL-CFED-9C78-6BFB/menu-groups?'+urlencode(
                {'orderTypeId':'ejmctjavgzbwvdlwj0wjmhpcjy','orderDateTime':self.accepted,'includeMenuItems':'true'}))
        elif 'button[aria-label='in selector:pass
        else:raise AssertionError('Unexpected native click')
    def press(self,tab,key):
        self.actions.append(('press',key))
        if key=='Home':self.index=0
        elif key=='ArrowDown':self.index+=1
        elif key=='Escape':self.picker=False
        elif key!='Enter':raise AssertionError('Unexpected native key')
