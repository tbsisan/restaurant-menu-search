from copy import deepcopy
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from cashapp_worker import capture, parser
from cashapp_runtime import metrics, checked_capture, save_object, read_object, now
from cashapp_contract import CashAppError
from cashapp_browser import selection_from_state
from menu_capture_storage import capture_lock, CaptureLockedError

FIXTURES = Path(__file__).with_name('fixtures')/'cashapp'
URL='https://cash.app/$banginburgermore/l/CALL_CAESDUxSWDg2TTNDVjdLQzQ/pickup?a=OWG'


class FakeClient:
    health_info={'backend':'official-camoufox','headless':False}
    last_geo_mode=None
    def __init__(self,*a,**kw):
        type(self).last_geo_mode=kw.get('geo_mode')
        self.proxy={'host':'test','port':80,'username':'x','password':'x'}
        self.route_verified=True;self.egress_evidence={'verified':True,'verified_at':now()}
    def open_tab(self,*a):return 'owned'
    def close_tab(self,*a,**kw):pass
    def close_session(self,*a,**kw):pass


class FakeBrowser:
    transient=0; fail_catalog=False
    def __init__(self,*a):pass
    def state(self):return {'url':URL,'observed_at':now(),'profile':{'cashtag':'$banginburgermore',
        'brand_token':'CALB_CAESDU1MNFZZN045S0sxNUM'},'dialogs':[],'bar':'Pickup ASAP','bar_label':'Pickup ASAP',
        'language':'en-US','browser_language':'en-US','browser_timezone':'America/Detroit'}
    def ready(self):return self.state()
    def pickup(self,save,expected_location=None):return selection_from_state({'dialogs':[{'controls':[
        {'text':'Pickup','selected':'true'}, {'text':'ASAP','checked':True},
        {'name':'fulfillment-picker-location','checked':True,'value':'CALL_CAESDUxSWDg2TTNDVjdLQzQ'}]}]},self.state())
    def get(self,url):
        if '/catalog?' in url and type(self).fail_catalog:raise KeyboardInterrupt()
        kind='locations-json.json' if '/locations?' in url else 'filters-json.json' if '/filters?' in url else 'catalog-no-cookies.json'
        value=json.loads((FIXTURES/kind).read_text());value.update(url=url,requested_url=url,
            method='GET',explicit_header_names=['Accept'],started_at=now(),finished_at=now())
        if kind=='locations-json.json':
            body=json.loads(value['body']);location=body['nearby_locations']['local_locations'][0]
            ms=int(datetime.now(timezone.utc).timestamp()*1000)
            location['fulfillment_hours'][0]['hours_and_status']['open_hours']['hours_for_days']=[{'ranges':[{'opening_time':ms-60000,'closing_time':ms+60000}]}]
            value['body']=json.dumps(body)
        if kind=='catalog-no-cookies.json' and type(self).transient:
            type(self).transient-=1;value['status']=503
        return value


class CashAppWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.output=Path(self.temp.name)/'menu.json'
        self.args=parser().parse_args([URL,str(self.output),'--user','synthetic-only',
            '--proxy-kind','static','--request-delay','0','0','--retry-delay','0','0'])
        FakeBrowser.transient=0;FakeBrowser.fail_catalog=False
    def tearDown(self):self.temp.cleanup()
    def run_worker(self):return capture(self.args,client_class=FakeClient,browser_class=FakeBrowser)
    def test_synthetic_verified_publication(self):
        result=self.run_worker();self.assertTrue(result['complete'])
        self.assertEqual(FakeClient.last_geo_mode,'session-location')
        self.assertTrue(metrics(self.output,URL)['menu_complete'])
        self.assertFalse(result['completion']['restaurant_complete'])
    def test_headless_official_backend_accepted_by_default_and_rejected_when_require_headed(self):
        class HeadlessClient(FakeClient):
            health_info={'backend':'official-camoufox','headless':True}
        result=capture(self.args,client_class=HeadlessClient,browser_class=FakeBrowser)
        self.assertTrue(result['complete'])
        self.assertTrue(metrics(self.output,URL)['menu_complete'])
        self.assertEqual(metrics(self.output,URL,require_headed=True)['state'],'damaged')
        headed_args=parser().parse_args([URL,str(Path(self.temp.name)/'headed.json'),'--user','synthetic-only',
            '--proxy-kind','static','--request-delay','0','0','--retry-delay','0','0','--require-headed'])
        with self.assertRaises(CashAppError) as e:capture(headed_args,client_class=HeadlessClient,browser_class=FakeBrowser)
        self.assertEqual(e.exception.code,'official_headed_backend_required')
    def test_non_official_backend_rejected(self):
        class WrongBackendClient(FakeClient):
            health_info={'backend':'deprecated-fork','headless':True}
        with self.assertRaises(CashAppError) as e:capture(self.args,client_class=WrongBackendClient,browser_class=FakeBrowser)
        self.assertEqual(e.exception.code,'official_backend_required')
    def test_requested_market_context_must_match_observed_native_language(self):
        class WrongLanguage(FakeBrowser):
            def state(self):return {**super().state(),'language':'es-US','browser_language':'es-US'}
        with self.assertRaises(CashAppError) as e:capture(self.args,client_class=FakeClient,browser_class=WrongLanguage)
        self.assertEqual(e.exception.code,'native_market_context_mismatch')
    def test_preview_not_complete(self):
        class Preview(FakeBrowser):
            def state(self):return {**super().state(),'bar':'Closed'}
        result=capture(self.args,client_class=FakeClient,browser_class=Preview)
        self.assertFalse(result['complete']);self.assertEqual(result['fulfillment']['status'],'preview')
    def test_retry_is_bounded_and_saved(self):
        FakeBrowser.transient=1;self.run_worker()
        work=json.loads(Path(str(self.output)+'.checkpoint.json').read_text())
        self.assertEqual(len(work['request_attempts']['catalog']['attempts']),2)
        first=work['request_attempts']['catalog']['attempts'][0]
        self.assertEqual(read_object(first['artifact'])['status'],503)
    def test_later_interrupted_attempt_invalidates_old_complete(self):
        self.run_worker();FakeBrowser.fail_catalog=True
        with self.assertRaises(KeyboardInterrupt):self.run_worker()
        self.assertFalse(metrics(self.output,URL)['menu_complete'])
        self.assertEqual(metrics(self.output,URL)['successful'],51)
    def test_expiry_uses_acquisition_not_publish_time(self):
        result=self.run_worker()
        with self.assertRaises(CashAppError) as e:checked_capture(result,clock=datetime.now(timezone.utc)+timedelta(hours=25))
        self.assertEqual(e.exception.code,'stale_acquisition')
    def test_hash_tamper(self):
        result=self.run_worker();Path(result['parsed']['path']).write_text('{}')
        self.assertEqual(metrics(self.output,URL)['state'],'damaged')
    def test_history_dedup_and_fresh_observation(self):
        self.run_worker();self.run_worker()
        history=json.loads(Path(str(self.output)+'.history.json').read_text())
        self.assertEqual(len(history['snapshots']),2);self.assertEqual(len(history['inventories']),1)
        self.assertNotEqual(history['snapshots'][0]['started_at'],history['snapshots'][1]['started_at'])
    def test_output_lock(self):
        with capture_lock(str(self.output)+'.lock'):
            with self.assertRaises(CaptureLockedError):self.run_worker()
    def test_content_address_reuses_exact_object(self):
        a=save_object(self.output,{'same':True});b=save_object(self.output,{'same':True});self.assertEqual(a,b)
    def test_fresh_receipts_share_unchanged_body_without_resetting_window(self):
        a=save_object(self.output,{'requested_url':'https://cash.app/example','body':'same body','started_at':'2026-11-17T12:00:00Z'})
        b=save_object(self.output,{'requested_url':'https://cash.app/example','body':'same body','started_at':'2026-11-17T13:00:00Z'})
        x=json.loads(Path(a['path']).read_text());y=json.loads(Path(b['path']).read_text())
        self.assertEqual(x['body_reference'],y['body_reference']);self.assertNotEqual(a,b)
        self.assertNotEqual(read_object(a)['started_at'],read_object(b)['started_at'])


if __name__=='__main__':unittest.main()
