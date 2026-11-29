"""Synthetic browser transport for offline Menufy worker failure tests."""
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path

from menufy_browser import settings_observation,BrowserRequestError
from menufy_capture_storage import now

FIXTURES=Path(__file__).parent/'fixtures/menufy-v1'
WORKER=Path(__file__).parent/'fixtures/menufy-worker'


def load(name):return json.loads((FIXTURES/name).read_text())


class Clock:
    def __init__(self):self.value=datetime(2026,11,15,20,tzinfo=timezone.utc)
    def now(self):
        self.value+=timedelta(seconds=1)
        return self.value.isoformat()


class Client:
    def __init__(self,clock):
        self.clock=clock;self.proxy={k:'test-only' for k in ('host','username','password')};self.proxy['port']=8080
        self.route_verified=True;self.egress_evidence=None;self.opened=0;self.closed=False;self.session_closed=False
        self.fail_cleanup=False;self.official=True
    def health(self):return self.official
    def open_tab(self,*args):
        self.opened+=1;self.egress_evidence={'verified':True,'method':'browser_ip_echo_vs_direct',
            'verified_at':self.clock.now(),'browser_sha256':'a'*64,'direct_sha256':'b'*64};return 'synthetic-tab'
    def close_tab(self,tab,*,strict=False):
        assert strict
        if self.fail_cleanup:raise RuntimeError('synthetic cleanup failure')
        self.closed=True
    def close_session(self,*,strict=False):self.session_closed=True
    def screenshot(self,tab):return b'synthetic-failure-screenshot'


class Browser:
    failure=None
    def __init__(self,client,tab,save,pacing,*,expected_location_id=None):
        self.client,self.save=client,save;self.clock=client.clock
        self.identity=load('expected.json')['identity'];self.context=None;self.options_attempts=0
    def state(self):
        return {'url':self.identity['source_url'],'observed_at':self.clock.now(),
            'location_ids':['52986','52986'],'jsonld':load('identity-source.json')['jsonld'],
            'challenge':False,'modal_open':False,'settings_open':False,'item_open':False}
    def checked_state(self):
        packet={'url':self.identity['source_url'].rstrip('/')+'/Website/OrderSettings',
            'requested_url':self.identity['source_url'].rstrip('/')+'/Website/OrderSettings','status':200,
            'content_type':'text/html','started_at':self.clock.now(),'finished_at':self.clock.now(),
            'native':self.state(),'body':(WORKER/'committed-settings.html').read_text()}
        reference=self.save('server-context',packet)
        result=settings_observation(packet,self.identity,self.context)
        return {**result,'evidence':reference}
    def prepare_pickup(self,requested=None):
        observed=self.checked_state();self.context=observed['context'];return observed
    def get(self,label,*,item=None):
        if label=='final-catalog' and self.failure=='interrupt':raise KeyboardInterrupt()
        if item is not None:
            self.options_attempts+=1
            if self.failure=='retry' and self.options_attempts==1:
                ref=self.save('rejected-options',{'status':503,'body':'synthetic temporary failure'})
                raise BrowserRequestError(503,reference=ref)
            if self.failure=='rate_limited':raise BrowserRequestError(429)
        before=self.checked_state();start=self.clock.now()
        body=(FIXTURES/('catalog.json' if item is None else 'aac-options.html')).read_text()
        if self.failure=='schema' and item is None:body='{"categories":[],"unknown":true}'
        packet={'body':body,'status':200,'requested_url':('https://api.menufy.com/v1/locations/52986/categories/all' if item is None
            else self.identity['source_url'].rstrip('/')+'/WebsiteItem/12284175/1142495'),
            'content_type':'application/json' if item is None else 'text/html','started_at':start,
            'finished_at':self.clock.now(),'native':self.state(),'context_before':before,'context_after':self.checked_state()}
        packet['url']=packet['requested_url'];return packet,self.save(label,packet)
    def inventory(self):
        before=self.checked_state();start=self.clock.now();snapshot=load('rendered-catalog.json')
        packet={'snapshot':snapshot,'started_at':start,'finished_at':self.clock.now(),
                 'context_before':before,'context_after':self.checked_state()}
        return packet,self.save('native-inventory',packet)
    def native_item(self,item):
        before=self.checked_state();start=self.clock.now()
        html=(WORKER/'aac-native.html').read_text()
        if self.failure=='native_price':html=html.replace('data-base-price="7.50"','data-base-price="8.50"')
        packet={'html':html,'started_at':start,'finished_at':self.clock.now(),
                 'context_before':before,'context_after':self.checked_state()}
        return packet,self.save('native-item',packet)
