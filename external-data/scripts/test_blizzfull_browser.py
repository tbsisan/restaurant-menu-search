from copy import deepcopy
from blizzfull_browser import native_accepted,BlizzfullBrowser,BLOCKER
from menu_capture_control import Pacing
C={'restaurant_id':'869','location_id':'1'}
URL='https://sukhothai.blizzfull.com/'
def state():return {'url':URL,'runtime_verified':True,'is_open':True,'restaurant':{'id':'869','location_id':'1','takingOrders':'1','hardClose':False,'pickupFutureOnly':False},'order':{'restaurant_id':'869','location_id':'1','type':'take-out','bridge_type':'pickup','delayedTime':0},'pickup_label':True,'asap_label':True,'dialogs':[]}
def test_context_needs_current_open_state_and_matching_runtime_order():
    s=state();assert native_accepted(s,C,URL)
    for k,v in [('is_open',False),('runtime_verified',False),('dialogs',['unrecognized'])]:
        bad=deepcopy(s);bad[k]=v;assert not native_accepted(bad,C,URL)
    bad=deepcopy(s);bad['order']['restaurant_id']='999';assert not native_accepted(bad,C,URL)
    bad=deepcopy(s);bad['order']['bridge_type']='delivery';assert not native_accepted(bad,C,URL)
def test_observed_pickup_chooser_uses_native_click_once_and_verifies_absence():
    class Client:
        def __init__(self):self.clicked=[]
        def evaluate(self,t,js):
            assert js==BLOCKER
            return None if self.clicked else {'kind':'pickup_choice','selector':'role=button[name="Pick it up Ready for you at the restaurant."]'}
        def click(self,t,selector):self.clicked.append(selector)
    c=Client();b=BlizzfullBrowser(c,'t',URL,pacing=Pacing({}));assert len(b.blockers())==1 and len(c.clicked)==1
