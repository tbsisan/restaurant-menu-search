from copy import deepcopy
from datetime import datetime,timezone
import json
from pathlib import Path
import unittest
from cashapp_contract import (canonical_url,identity,context,request_url,validate_request,
    require_supported,fulfillment,completion,CashAppError)
from cashapp_browser import selection_from_state


class CashAppContractTests(unittest.TestCase):
    def setUp(self):
        fixture=Path(__file__).with_name('fixtures')/'cashapp'/'locations-json.json'
        self.location=json.loads(json.loads(fixture.read_text())['body'])['nearby_locations']['local_locations'][0]
        self.ident=identity('https://cash.app/$banginburgermore','CALB_CAESDU1MNFZZN045S0sxNUM',self.location)
        self.ctx=context(self.ident)
    def test_unsupported_modes_currency_time(self):
        for values in [('delivery',None,'USD'),('pickup','2026-11-17T15:00:00Z','USD'),('pickup',None,'CAD')]:
            with self.assertRaises(CashAppError):require_supported(*values)
    def test_url_boundary(self):
        for url in ['https://cash.app.evil/$x','http://cash.app/$x','https://user@cash.app/$x','https://cash.app/$x?token=secret','https://cash.app/$x/item/CALI_x']:
            with self.assertRaises(CashAppError):canonical_url(url)
    def test_request_bindings(self):
        valid=request_url(self.ctx);validate_request(valid,self.ctx)
        for url in [valid.replace('CALL_','CALL_wrong'),valid+'&scheduling_token=guessed',valid.replace('PICKUP','DELIVERY'),valid+'&page_cursor=guessed']:
            with self.assertRaises(CashAppError):validate_request(url,self.ctx)
    def test_native_confirmed_closed_relative_eta_is_preview(self):
        after={'observed_at':'2026-11-17T12:45:00Z','dialogs':[],'bar':'Closed · Pickup in 90 minutes'}
        settings={'dialogs':[{'controls':[{'text':'Pickup','pressed':'true'},
            {'name':'fulfillment-picker-location','checked':True,'value':self.location['token']}]}],
            'confirmation':{'dialog_closed':True}}
        native=selection_from_state(settings,after)
        self.assertTrue(native['pickup_selected']);self.assertFalse(fulfillment(self.location,native,observed_at=after['observed_at'])['accepted'])
    def test_open_hours_alone_do_not_verify_pickup(self):
        obs='2026-11-17T16:00:00Z'
        result=fulfillment(self.location,{'pickup_selected':False,'asap_selected':True,'settings_open':False,'closed':False},observed_at=obs)
        self.assertTrue(result['open_at_observation']);self.assertFalse(result['accepted'])
    def test_unaccepted_friendly_estimate_is_never_asap(self):
        native=selection_from_state({'dialogs':[{'controls':[{'text':'Pickup','pressed':'true'}]}]},
            {'observed_at':'2026-11-17T16:00:00Z','dialogs':[],'bar':'Pickup in 15 minutes'})
        self.assertFalse(native['asap_selected'])
    def test_translated_native_fulfillment_does_not_guess_open_state(self):
        native=selection_from_state({'dialogs':[]},{'observed_at':'2026-11-17T16:00:00Z','dialogs':[],
            'bar':'Cerrado · Recolección en 24 minutos','language':'es-US'})
        self.assertIsNone(native['closed'])
        self.assertFalse(fulfillment(self.location,native,observed_at=native['observed_at'])['accepted'])
    def test_wrong_native_location_blocks_completion(self):
        native={'asap_basis':'explicit_asap_control','pickup_selected':True,'asap_selected':True,
            'settings_open':False,'closed':False,'location_token':'CALL_wrong'}
        self.assertFalse(fulfillment(self.location,native,observed_at='2026-11-17T16:00:00Z')['accepted'])
    def test_scope_is_not_restaurant_completeness(self):
        value=completion(terminal=True,graph_valid=True,nonempty=True,fulfillment_verified=True,latest_attempt_valid=True)
        self.assertTrue(value['complete']);self.assertFalse(value['restaurant_complete'])
        for key in ('terminal','graph_valid','nonempty','fulfillment_verified','latest_attempt_valid'):
            args=dict(terminal=True,graph_valid=True,nonempty=True,fulfillment_verified=True,latest_attempt_valid=True);args[key]=False
            self.assertFalse(completion(**args)['complete'])


if __name__=='__main__':unittest.main()


def _prepared_now_settings(row='Prepared now\nPickup in 22 minutes\nSchedule', closed=True):
    controls=[{'tag':'BUTTON','text':'Pickup','pressed':'true'},{'tag':'BUTTON','text':'Delivery','pressed':'false'},
        {'tag':'INPUT','name':'fulfillment-picker-location','checked':True,'value':'CALL_X'},
        {'tag':'BUTTON','text':row,'testid':'fulfillment-picker-schedule-row'}]
    return {'dialogs':[{'controls':controls}],'confirmation':{'dialog_closed':closed}}


def test_confirmed_prepared_now_row_is_a_current_asap_choice():
    from cashapp_browser import selection_from_state
    after={'bar':'STORE · 1 Main St\nPickup in 22 minutes','dialogs':[],'observed_at':'2026-12-22T20:02:52Z','language':'en-US'}
    chosen=selection_from_state(_prepared_now_settings(),after)
    assert chosen['asap_selected'] and chosen['asap_basis']=='confirmed_native_prepared_now'
    # A scheduled row or an unconfirmed dialog must not claim it.
    for settings in (_prepared_now_settings('Tomorrow\n11:00 AM\nSchedule'),_prepared_now_settings(closed=False)):
        assert selection_from_state(settings,after)['asap_basis']!='confirmed_native_prepared_now'


def test_receipt_from_before_prepared_now_keeps_its_recorded_basis():
    from cashapp_runtime import as_recorded,selection_matches
    new={'asap_selected':True,'asap_basis':'confirmed_native_prepared_now','bar':'Pickup in 22 minutes'}
    old={**new,'asap_basis':'confirmed_native_relative_eta'}
    assert not selection_matches(old,new)
    assert as_recorded(old,new)==old and selection_matches(old,as_recorded(old,new))
    # Only this one relabel is forgiven; the reverse and any other change still fail.
    assert not selection_matches(new,as_recorded(new,old))
    for changed in ({'asap_basis':None},{'bar':'Pickup in 5 minutes'},{'asap_selected':False}):
        saved={**old,**changed}
        assert not selection_matches(saved,as_recorded(saved,new))
