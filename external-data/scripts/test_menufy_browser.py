"""Native-input plans and executable JS checks without a live restaurant."""
import copy
import json
from pathlib import Path
import shutil
import subprocess

from bs4 import BeautifulSoup
import pytest

from menufy_browser import MenufyBrowser,STATE,DRAFT,RENDERED,settings_observation
from menufy_test_support import Client,Clock,WORKER,load,Browser
from menu_capture_control import Pacing


@pytest.mark.parametrize('expression',[STATE,DRAFT,RENDERED])
def test_inspection_javascript_parses(expression):
    if not shutil.which('node'):pytest.skip('Node required for offline JavaScript syntax validation')
    result=subprocess.run(['node','-e','new Function(process.argv[1])','return '+expression],capture_output=True,text=True)
    assert result.returncode==0,result.stderr


class NativePlan:
    def __init__(self,*,asap=False,landing=False,skeleton=False):
        self.clock=Clock();self.actions=[];self.open=False;self.selected=0;self.asap=asap
        self.native=Browser(Client(self.clock),'tab',lambda *args:{},None)
        self.landing=landing
        self.skeleton=skeleton
    def click(self,tab,selector):
        self.actions.append(('click',selector))
        if selector=='a[href="/order"]:visible >> nth=0':self.landing=False
        if selector=='a[href="#settings"]:visible >> nth=0':self.open=True
        elif 'update-settings-btn' in selector:self.open=False
    def press(self,tab,key):
        self.actions.append(('press',key))
        if key=='Home':self.selected=0
        if key=='ArrowDown':self.selected+=1
    def html(self):
        soup=BeautifulSoup((WORKER/'committed-settings.html').read_text(),'html.parser');s=soup.select_one('#order-time')
        s.clear()
        if self.asap:
            o=soup.new_tag('option',value='');o.string='ASAP (15 - 25 m)';s.append(o)
        else:
            for value,text in [('', 'Select Order Time...'),('11/16/2026 11:30 AM','Mon, 11/16, 11:30 AM')]:
                o=soup.new_tag('option',value=value);o.string=text;s.append(o)
        for index,o in enumerate(s.select('option')):
            if index==self.selected:o['selected']='selected'
        return str(soup)
    def evaluate(self,tab,expression,**kwargs):
        if expression==STATE:
            state=self.native.state();state.update(modal_open=self.open,settings_open=self.open,rendered_item_count=145,fulfillment_interface='legacy-settings')
            if self.skeleton:
                state.update(rendered_item_count=0,fulfillment_interface='shadow-settings');self.skeleton=False
            if self.landing:state.update(jsonld=None,order_entry='/order')
            return state
        if expression==DRAFT:
            soup=BeautifulSoup(self.html(),'html.parser');opts=soup.select('#order-time option')
            return {'html':str(soup),'checked':[{'value':'CarryOut','dine_in':None}],
                    'options':[{'index':i,'value':o['value'],'text':o.get_text(),'disabled':False} for i,o in enumerate(opts)],
                    'value':opts[self.selected]['value']}
        raise AssertionError('Unexpected synthetic browser call')


@pytest.mark.parametrize('asap',[True,False])
@pytest.mark.parametrize('landing',[True,False])
@pytest.mark.parametrize('skeleton',[True,False])
def test_pickup_plan_uses_native_label_and_keyboard_then_server_acceptance(asap,landing,skeleton,monkeypatch):
    # Freeze candidate filtering too; these are synthetic input plans, not live proof.
    import menufy_browser
    from datetime import datetime,timezone
    class Fixed(datetime):
        @classmethod
        def now(cls,tz=None):return datetime(2026,11,15,20,tzinfo=timezone.utc).astimezone(tz)
    monkeypatch.setattr(menufy_browser,'datetime',Fixed)
    client=NativePlan(asap=asap,landing=landing,skeleton=skeleton);browser=MenufyBrowser(client,'tab',lambda *args:{},Pacing({'request':0}))
    def accepted():
        state=client.native.state()
        packet={'status':200,'url':client.native.identity['source_url'].rstrip('/')+'/Website/OrderSettings',
                'requested_url':client.native.identity['source_url'].rstrip('/')+'/Website/OrderSettings',
                'body':client.html(),'native':state,'finished_at':client.clock.now()}
        return settings_observation(packet,client.native.identity)
    monkeypatch.setattr(browser,'checked_state',accepted)
    result=browser.prepare_pickup()
    assert result['context']['schedule']['kind']==('asap' if asap else 'scheduled')
    assert any(action=='click' and 'label:has' in target for action,target in client.actions)
    assert ('press','Home') in client.actions and ('press','Enter') in client.actions
    assert ('press','ArrowDown') not in client.actions if asap else ('press','ArrowDown') in client.actions
    assert any('/order' in target for action,target in client.actions if action=='click')==landing


def test_native_ordering_unavailable_stops_before_fulfillment_clicks():
    from menufy_browser import MenufyBrowserError
    client=NativePlan(asap=True)
    original=client.evaluate
    def evaluate(tab,expression,**kwargs):
        value=original(tab,expression,**kwargs)
        if expression==STATE:value['ordering_unavailable']=True
        return value
    client.evaluate=evaluate
    browser=MenufyBrowser(client,'tab',lambda *args:{},Pacing({'request':0}))
    with pytest.raises(MenufyBrowserError,match='ordering_unavailable'):browser.prepare_pickup()
    assert client.actions==[]


@pytest.mark.parametrize('status',[409,504])
def test_unverified_native_targets_do_not_blame_the_proxy(status):
    import requests
    from menu_browser_interactions import InteractionError
    from scrape_menufy_menu import classify
    from menufy_harvest_metrics import failure_effect
    class MovingTarget:
        calls=0
        def click(self,*args):
            self.calls+=1
            response=requests.Response();response.status_code=status
            raise requests.HTTPError(response=response)
    browser=MenufyBrowser(MovingTarget(),'tab',lambda *args:{},None)
    with pytest.raises(InteractionError) as error:browser.click('#synthetic-target')
    diagnostic=classify(error.value,'native_item')
    assert diagnostic['kind']=='interaction_unverified'
    assert diagnostic['native_http_status']==status
    assert browser.client.calls==(2 if status==409 else 1)
    assert failure_effect(diagnostic['kind'])=='neutral'


def test_one_prepress_conflict_can_reacquire_a_target_without_repeating_an_ambiguous_action():
    import requests
    class Once:
        calls=0
        def click(self,*args):
            self.calls+=1
            if self.calls==1:
                response=requests.Response();response.status_code=409
                raise requests.HTTPError(response=response)
    saved=[];client=Once()
    browser=MenufyBrowser(client,'tab',lambda label,value:saved.append((label,value)),Pacing({'request':0}))
    browser.click('#synthetic-target')
    assert client.calls==2 and len(saved)==1 and saved[0][0]=='native-click-retry'


def test_unavailable_ordering_is_a_nonretryable_target_outcome():
    from menufy_browser import MenufyBrowserError
    from scrape_menufy_menu import classify
    from menufy_harvest_metrics import failure_effect
    diagnostic=classify(MenufyBrowserError('ordering_unavailable'),'fulfillment')
    assert diagnostic['kind']=='ordering_unavailable' and not diagnostic['retryable']
    assert failure_effect(diagnostic['kind'])=='target'


def test_new_fulfillment_interface_is_explicitly_unsupported_before_clicking():
    from menufy_browser import MenufyBrowserError
    client=NativePlan(asap=True);original=client.evaluate
    def evaluate(tab,expression,**kwargs):
        value=original(tab,expression,**kwargs)
        if expression==STATE:value['fulfillment_interface']='shadow-settings'
        return value
    client.evaluate=evaluate
    browser=MenufyBrowser(client,'tab',lambda *args:{},None)
    with pytest.raises(MenufyBrowserError,match='unsupported_fulfillment_interface'):browser.prepare_pickup()
    assert client.actions==[]


def test_native_settings_anchor_inside_shadow_root_is_the_supported_interface():
    if not shutil.which('node'):pytest.skip('Node required for DOM inspection replay')
    prelude=r'''
const anchor={}, component={shadowRoot:{querySelector:s=>s==='a[href="#settings"]'?anchor:null}};
global.location={href:'https://example.menufy.com/',origin:'https://example.menufy.com'};
global.document={body:{innerText:''},querySelector:s=>s==='menufy-order-type-and-time'?component:null,
 querySelectorAll:s=>s==='settings-context,cart-context'?[{getAttribute:()=> '52986'},{getAttribute:()=> '52986'}]:
 s==='script[type="application/ld+json"]'?[{textContent:'{"@type":"Restaurant"}'}]:
 s==='new-menufy-item-card[item-id]'?[{}]:[]};
'''
    result=subprocess.run(['node','-e',prelude+'console.log(JSON.stringify('+STATE+'))'],capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    assert json.loads(result.stdout)['fulfillment_interface']=='legacy-settings'


@pytest.mark.parametrize('timeout',[False,True])
def test_inventory_waits_through_context_reload_and_never_accepts_empty(timeout,monkeypatch):
    import menufy_browser
    from datetime import datetime,timedelta,timezone
    from types import SimpleNamespace
    class Fixed(datetime):
        value=datetime(2026,11,15,20,tzinfo=timezone.utc)
        @classmethod
        def now(cls,tz=None):
            cls.value+=timedelta(milliseconds=1)
            return cls.value.astimezone(tz)
    monkeypatch.setattr(menufy_browser,'datetime',Fixed)
    snapshot=load('rendered-catalog.json')
    for section in snapshot['sections']:
        for row in section['items']:
            row['displayed_price']=f"${row['price_cents']/100:.2f}"+('+' if row['has_upgrades'] else '')
    class Reload:
        calls=0
        def evaluate(self,tab,expression):
            assert expression==RENDERED
            self.calls+=1
            return {'sections':[]} if self.calls<=2 else copy.deepcopy(snapshot)
    saved=[];client=Reload();native=Browser(Client(Clock()),'tab',lambda *args:{},None)
    browser=MenufyBrowser(client,'tab',lambda label,value:saved.append((label,value)) or {'fixture':label},None)
    def accepted():
        state=native.state();state['observed_at']=Fixed.now(timezone.utc).isoformat()
        url=native.identity['source_url'].rstrip('/')+'/Website/OrderSettings'
        return settings_observation({'status':200,'url':url,'requested_url':url,'native':state,
            'finished_at':state['observed_at'],'body':(WORKER/'committed-settings.html').read_text()},native.identity)
    browser.context=accepted()['context'];browser.checked_state=accepted
    if timeout:
        monkeypatch.setattr(menufy_browser,'poll_until',lambda probe,**kwargs:SimpleNamespace(ready=False,value=probe()))
        with pytest.raises(menufy_browser.MenufyBrowserError,match='native_inventory_not_ready') as error:browser.inventory()
        assert error.value.reference=={'fixture':'native-inventory-incomplete'}
        assert saved[-1][1]['snapshot']=={'sections':[]}
    else:
        packet,_=browser.inventory()
        assert client.calls==4
        assert sum(len(s['items']) for s in packet['snapshot']['sections'])==145


@pytest.mark.parametrize('reason',['restaurant_not_ready','native_inventory_not_ready'])
def test_unready_browser_is_not_a_restaurant_schema_failure(reason):
    from scrape_menufy_menu import classify
    from menufy_browser import MenufyBrowserError
    from menufy_harvest_metrics import failure_effect
    result=classify(MenufyBrowserError(reason),'initial_inventory')
    assert result['kind']=='browser_loading_error'
    assert failure_effect(result['kind'])=='profile'
