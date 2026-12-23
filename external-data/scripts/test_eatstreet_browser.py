import copy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from eatstreet_browser import EatStreetBrowser
from eatstreet_contract import native_schedule
from menu_browser_interactions import InteractionError
from test_eatstreet_contract import CONTEXT
from test_eatstreet_contract import fixture

class BrowserReadTests(unittest.TestCase):
    def test_default_empty_cart_probe_restores_pickup_preview_without_cart_actions(self):
        actions=[]
        b=EatStreetBrowser(SimpleNamespace(),'tab',CONTEXT['source_url'],expected_id='87133')
        b.set_pickup=lambda:actions.append('select_pickup');b._checkout=lambda:False
        b._navigate=lambda url:actions.append(url);b.get=lambda kind:fixture('restaurant-preview.json')
        b.prepare()
        self.assertEqual(actions,['select_pickup',CONTEXT['source_url'],'select_pickup'])
        self.assertFalse(b.temporary_cart)

    def test_live_guest_time_fixture_interpretations_and_hashes(self):
        import hashlib
        d=Path(__file__).with_name('fixtures')/'eatstreet-guest-v3'
        for row in json.loads((d/'provenance.json').read_text())['files']:
            self.assertEqual(hashlib.sha256((d/row['fixture']).read_bytes()).hexdigest(),row['sha256'])
        for name in ('native-asap-inactive-future.json','native-empty-cart-asap.json'):
            s=json.loads((d/name).read_text());self.assertEqual(native_schedule(CONTEXT,s),{'kind':'asap'})
        s=json.loads((d/'native-scheduled.json').read_text())
        self.assertEqual(native_schedule(CONTEXT,s),{'kind':'scheduled','requested_for':'2026-11-17T15:00:00-05:00'})

    def test_guest_uses_fresh_frame_accessibility_ref_once_not_parent_text(self):
        clicks=[];saved=[]
        client=SimpleNamespace(server='http://test-only',user_id='owned',_post=lambda *args:clicks.append(args))
        b=EatStreetBrowser(client,'tab',CONTEXT['source_url'],evidence=lambda *x:saved.append(x))
        b._navigate=lambda url:{'url':'https://eatstreet.com/signin','inputs':[]}
        b.dismiss=lambda:None
        b.checked_state=lambda:{'url':'https://eatstreet.com/checkout/order','text':'Takeout','order_state':{},'inputs':[{'id':'radio-pickup'}]}
        response=SimpleNamespace(raise_for_status=lambda:None,json=lambda:{'snapshot':'- button "Continue as Guest" [fresh-frame-ref]'})
        with patch('eatstreet_browser.requests.get',return_value=response):self.assertTrue(b._checkout())
        self.assertEqual(clicks,[('/tabs/tab/click',{'ref':'fresh-frame-ref'})])
        self.assertEqual(saved[0][0],'guest-frame-accessibility')

    def test_delayed_and_post_navigation_cookie_notices_dismiss_natively_and_verify(self):
        state={'cookie_notice':False,'dialogs':[]};clicks=[];saved=[]
        def click(tab,selector):
            clicks.append(selector);state['cookie_notice']=False
        b=EatStreetBrowser(SimpleNamespace(click=click),'tab',CONTEXT['source_url'],evidence=lambda *x:saved.append(x))
        b.state=lambda:copy.deepcopy(state)
        b.checked_state();self.assertEqual(clicks,[])
        for _ in range(2): # Delayed rendering, then a new notice after navigation/guest.
            state['cookie_notice']=True
            self.assertFalse(b.checked_state()['cookie_notice'])
        self.assertEqual(clicks,['button.cipa-explict-consent']*2)
        self.assertEqual(len(b.blocker_actions),2);self.assertEqual(len(saved),4)
        state['cookie_notice']=True
        b.client.click=lambda *x:clicks.append('stuck')
        with patch('menu_browser_interactions.time.sleep'),patch('menu_browser_interactions.time.monotonic',side_effect=range(100)):
            with self.assertRaises(InteractionError):b.dismiss()
        self.assertEqual(clicks.count('stuck'),1)

    def test_every_read_including_multi_item_batch_uses_shared_pacing(self):
        names=[]
        pacing=SimpleNamespace(pause=names.append)
        client=SimpleNamespace(evaluate=lambda *args,**kwargs:{'injected_test':True})
        b=EatStreetBrowser(client,'injected-tab',CONTEXT['source_url'],pacing=pacing)
        b.context=copy.deepcopy(CONTEXT)
        for kind,pid in [('restaurant',None),('menu',None),('options','36056938'),('options','36056899'),('menu',None)]:
            b.get(kind,pid)
        self.assertEqual(names,['request']*5)

    def test_closed_unavailable_takeout_never_clicks_disabled_controls(self):
        calls=[]
        client=SimpleNamespace(click=lambda *args:calls.append(args))
        b=EatStreetBrowser(client,'injected-tab',CONTEXT['source_url'])
        state={'pickup':False,'text':'Closed\nTakeout Unavailable','cookie_notice':False,'dialogs':[]}
        b.ready=lambda:state;b.state=lambda:state
        self.assertEqual(b.set_pickup(),state)
        self.assertTrue(b.pickup_selection_unavailable);self.assertEqual(calls,[])

if __name__=='__main__':unittest.main()
