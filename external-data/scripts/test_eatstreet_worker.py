"""Injected offline runtime tests; accepted fixture states are not live evidence."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from test_eatstreet_contract import CONTEXT,fixture,injected_native
from eatstreet_data import parse_restaurant
from eatstreet_contract import EatStreetError
from scrape_eatstreet_menu import scrape,parser
from scrape_eatstreet_menu import classify
import eatstreet_lifecycle as lifecycle

class Client:
    proxy={'host':'test-only'};route_verified=True;egress_evidence={'verified':True,'injected_test':True}
    closed_tab=closed_session=False
    def health(self):return True
    def open_tab(self,*a):return 'injected-tab'
    def screenshot(self,*a):return b'injected png bytes'
    def close_tab(self,*a,**k):self.closed_tab=True
    def close_session(self,**k):self.closed_session=True

class Browser:
    accepted=True;failure=False;calls=[]
    def __init__(self,*a,**k):
        self.context=copy.deepcopy(CONTEXT)
        self.restaurant=parse_restaurant(json.loads(fixture('restaurant-preview.json')['body']),CONTEXT['source_url'],'87133')
    def state(self):return {'injected_test':True,'text':'Injected accepted fixture state'}
    def prepare(self):return self.get('restaurant')
    def observation(self):return {'context':self.context,'observed_at':lifecycle.now(),'selected_mode':'pickup','schedule':self.context['schedule'],
        'accepted':self.accepted,'blocked':not self.accepted,'basis':'native_accepted','evidence':{'injected_test':True,'native':injected_native(self.context)}}
    def get(self,kind,pid=None):
        self.calls.append((kind,pid))
        if kind=='options' and self.failure:raise EatStreetError('wrong_product_options')
        name={'restaurant':'restaurant-preview.json','menu':'menu-marketplace.json','options':'coleslaw-options.json'}[kind]
        p=fixture(name);p['started_at']=lifecycle.now();p['finished_at']=lifecycle.now();return p
    def recover(self):return True

class WorkerTests(unittest.TestCase):
    def test_native_preclick_conflict_is_neutral_interaction_not_route_failure(self):
        import requests
        response=requests.Response();response.status_code=409;response._content=b'{"error":"Click target moved or became disabled; retry with a fresh target"}'
        d=classify(requests.HTTPError(response=response),'restaurant_get')
        self.assertEqual(d['kind'],'interaction_unverified');self.assertFalse(d['retryable'])
        response._content=b'{"error":"Session profile conflict"}'
        self.assertEqual(classify(requests.HTTPError(response=response),'restaurant_get')['kind'],'browser_transport_error')

    def setUp(self):Browser.accepted=True;Browser.failure=False;Browser.calls=[]
    def args(self,d):return parser().parse_args([CONTEXT['source_url'],str(Path(d)/'pickup/out.json'),'--user','injected-test',
                                               '--expected-restaurant-id','87133','--item-ids','36056938'])
    def test_partial_publication_history_cleanup_and_resume(self):
        with tempfile.TemporaryDirectory() as d:
            args=self.args(d);client=Client();result=scrape(args,client,browser_class=Browser)
            self.assertFalse(result['complete']);self.assertEqual(result['completion']['successful'],1)
            self.assertTrue(result['completion']['batch_complete']);self.assertTrue(client.closed_tab and client.closed_session)
            lifecycle.validate_publication(result)
            Browser.calls=[];scrape(args,Client(),browser_class=Browser)
            self.assertFalse(any(k=='options' for k,_ in Browser.calls))
            h=json.loads(Path(str(args.output)+'.discovery-history.json').read_text())
            self.assertEqual(len(h['snapshots']),4);self.assertEqual(len(h['inventories']),1)
            self.assertTrue(all('raw' not in str(i) for i in h['inventories'].values()))

    def test_closed_preview_no_served_coverage(self):
        with tempfile.TemporaryDirectory() as d:
            Browser.accepted=False;args=self.args(d);client=Client()
            result=scrape(args,client,browser_class=Browser)
            self.assertTrue(args.output.exists());self.assertTrue(client.closed_session)
            self.assertEqual(result['status'],'preview');self.assertFalse(result['fulfillment_verified']);self.assertFalse(result['complete'])
            self.assertEqual(result['completion']['successful'],0);self.assertEqual(len(result['preview_details']),1)
            lifecycle.validate_publication(result)

    def test_new_failure_visible_with_historical_success(self):
        with tempfile.TemporaryDirectory() as d:
            args=self.args(d);scrape(args,Client(),browser_class=Browser)
            Browser.accepted=False;args.require_accepted=True
            with self.assertRaises(EatStreetError):scrape(args,Client(),browser_class=Browser)
            old=json.loads(args.output.read_text());latest=json.loads(Path(str(args.output)+'.attempts.json').read_text())
            self.assertEqual(old['status'],'partial');self.assertEqual(latest['status'],'failed')
            work=json.loads(Path(str(args.output)+'.checkpoint.json').read_text());self.assertEqual(work['entries']['36056938']['status'],'success')

    def test_failed_detail_keeps_original_catalog_window_and_failure_is_diagnostic(self):
        with tempfile.TemporaryDirectory() as d:
            Browser.failure=True;args=self.args(d)
            with self.assertRaises(EatStreetError):scrape(args,Client(),browser_class=Browser)
            h=json.loads(Path(str(args.output)+'.discovery-history.json').read_text())
            first,incomplete=h['snapshots']
            self.assertEqual(first['started_at'],incomplete['started_at']);self.assertEqual(first['finished_at'],incomplete['finished_at'])
            self.assertEqual(first['diagnostics']['evidence'],incomplete['diagnostics']['evidence'])
            self.assertNotEqual(incomplete['diagnostics']['failed_native'],incomplete['diagnostics']['evidence'])
            self.assertGreaterEqual(lifecycle.instant(incomplete['diagnostics']['failed_at']),lifecycle.instant(incomplete['finished_at']))
            self.assertFalse(incomplete['complete']);self.assertFalse(incomplete['absence_supported'])

    def test_failure_before_catalog_creates_no_source_inventory_sighting(self):
        class BeforeCatalogFailure(Browser):
            def prepare(self):raise EatStreetError('source_application_error')
        with tempfile.TemporaryDirectory() as d:
            args=self.args(d)
            with self.assertRaises(EatStreetError):scrape(args,Client(),browser_class=BeforeCatalogFailure)
            self.assertFalse(Path(str(args.output)+'.discovery-history.json').exists())

if __name__=='__main__':unittest.main()
