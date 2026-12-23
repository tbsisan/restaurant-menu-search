from datetime import datetime,timezone,timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import cashapp_worker as worker
from cashapp_runtime import metrics,replay_pending,useful_acquisitions,read_object
from cashapp_contract import CashAppError
from menu_capture_storage import atomic_json
from test_cashapp_worker import FakeClient,FakeBrowser,URL


class CashAppLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.output=Path(self.temp.name)/'menu.json'
        self.args=worker.parser().parse_args([URL,str(self.output),'--user','synthetic-lifecycle','--proxy-kind','static',
            '--request-delay','0','0','--retry-delay','0','0'])
        FakeBrowser.transient=0;FakeBrowser.fail_catalog=False
    def tearDown(self):self.temp.cleanup()
    def capture(self):return worker.capture(self.args,client_class=FakeClient,browser_class=FakeBrowser)
    def test_interrupted_acquisition_remains_useful_without_false_completion(self):
        with patch.object(worker,'extract_catalog',side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):self.capture()
        result=metrics(self.output,URL)
        self.assertEqual(result['successful'],51);self.assertFalse(result['menu_complete'])
        work=json.loads(Path(str(self.output)+'.checkpoint.json').read_text())
        self.assertEqual(work['acquisitions'][0]['stage'],'acquired')
        with self.assertRaises(CashAppError):replay_pending(self.output)
    def test_validated_publication_replays_original_window_and_history(self):
        def interrupted(path,value):
            if Path(path)==self.output:raise KeyboardInterrupt
            return atomic_json(path,value)
        with patch.object(worker,'atomic_json',side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):self.capture()
        work=json.loads(Path(str(self.output)+'.checkpoint.json').read_text())
        original=read_object(work['pending_publication']['reference'])
        result=replay_pending(self.output)
        self.assertEqual(result,original);self.assertTrue(metrics(self.output,URL)['menu_complete'])
        history=json.loads(Path(str(self.output)+'.history.json').read_text())
        self.assertEqual(len(history['snapshots']),1)
        self.assertEqual(history['snapshots'][0]['started_at'].replace('Z','+00:00'),read_object(result['catalog_packet'])['started_at'])
    def test_newer_attempt_supersedes_pending_replay(self):
        self.capture();work=json.loads(Path(str(self.output)+'.checkpoint.json').read_text())
        work['pending_publication']['stage']='validated';work['last_attempt']['run_id']='newer'
        atomic_json(str(self.output)+'.checkpoint.json',work)
        with self.assertRaises(CashAppError) as error:replay_pending(self.output)
        self.assertEqual(error.exception.code,'pending_publication_superseded')
    def test_useful_progress_expires_and_runs_are_not_unioned(self):
        self.capture();work=json.loads(Path(str(self.output)+'.checkpoint.json').read_text())
        useful,rejected=useful_acquisitions(work,clock=datetime.now(timezone.utc)+timedelta(hours=25))
        self.assertEqual(useful,0);self.assertEqual(rejected[0]['reason'],'stale_acquisition')
    def test_changed_filter_rejects_reuse(self):
        self.capture();work=json.loads(Path(str(self.output)+'.checkpoint.json').read_text())
        work['acquisitions'][0]['context']['filters']['fulfillment_types']='DELIVERY'
        useful,rejected=useful_acquisitions(work)
        self.assertEqual(useful,0);self.assertEqual(rejected[0]['reason'],'identity_mismatch')
    def test_new_profile_reacquires_coherent_page_and_keeps_interrupted_sighting(self):
        with patch.object(worker,'extract_catalog',side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):self.capture()
        work=json.loads(Path(str(self.output)+'.checkpoint.json').read_text())
        original=read_object(work['acquisitions'][0]['packet'])
        self.args.user='synthetic-second-profile';self.capture()
        history=json.loads(Path(str(self.output)+'.history.json').read_text())
        self.assertEqual(len(history['snapshots']),2)
        first=history['snapshots'][0]
        self.assertFalse(first['absence_supported']);self.assertFalse(first['complete'])
        self.assertEqual(first['started_at'].replace('Z','+00:00'),original['started_at'])
    def test_nonterminal_page_never_reuses_as_menu_complete(self):
        class Nonterminal(FakeBrowser):
            def get(self,url):
                value=super().get(url)
                if '/catalog?' in url:
                    body=json.loads(value['body']);body['catalog']['page_info']={'has_more':True,'page_cursor':'synthetic-unverified'};value['body']=json.dumps(body)
                return value
        result=worker.capture(self.args,client_class=FakeClient,browser_class=Nonterminal)
        self.assertFalse(result['complete']);self.assertIn('unsupported_pagination_cursor',result['completion']['warnings'])


if __name__=='__main__':unittest.main()
