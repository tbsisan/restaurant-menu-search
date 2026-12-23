from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from appfront_contract import AppFrontError, digest
from appfront_capture_storage import now, read, validate_publication
from scrape_appfront_menu import parser, scrape, classify
from test_appfront_contract import FIXTURES


class Client:
    proxy={'host':'example.invalid','port':'8080','username':'fixture','password':'fixture'}
    route_verified=True
    egress_evidence={'verified':True,'browser_sha256':'a'*64,'direct_sha256':'b'*64,'verified_at':now()}
    test_health={'backend':'official-camoufox','headless':False}
    def open_tab(self,*_):
        self.egress_evidence=dict(self.egress_evidence,verified_at=now())
        return 'owned'
    def screenshot(self,*_):return b'fixture screenshot'
    def close_tab(self,*_,**__):self.tab_closed=True
    def close_session(self,**_):self.session_closed=True


class Browser:
    def __init__(self,client,tab,save,pacing,**_):self.actions=[]
    def wait(self):return self.state()
    def state(self):return {'observed_at':now(),'text':'Synthetic fixture test; no live acquisition','cards':[]}
    def prepare(self,*_,**__):return {'kind':'preview'},self.state()
    def url(self,identity,item_id=None):
        return identity['source_origin']+'/page-data/order/'+('items/'+item_id+'/'if item_id else'')+'page-data.json?branchId='+identity['branch_id']+'&servingOptionType=pickup'
    def get(self,url,identity,schedule):
        name='shared-data'if url.endswith('/shared-data.json')else'toast-source'if'/items/'in url else'catalog'
        source=json.loads((FIXTURES/(name+'.json')).read_text())
        return {'method':'GET','credentials_mode':'omit','requested_url':url,'response_url':url,'status':200,'content_type':'application/json',
                'started_at':now(),'finished_at':now(),'body':source['body'],'native_before':self.state(),'native_after':self.state()}


class WorkerTests(unittest.TestCase):
    def args(self,output):
        return parser().parse_args(['https://savvysliders.appfront.app',str(output),'--branch-id','62dff1df51e66238960ed48f',
            '--branch-name','Riverview','--item-id','6a1dc06b32164f5080ee8214','--proxy-kind','static','--request-delay','0','0'])

    def test_preview_receipts_dedup_history_and_cleanup(self):
        with tempfile.TemporaryDirectory()as temp:
            output=Path(temp)/'capture.json';client=Client();value=scrape(self.args(output),client,browser_class=Browser)
            self.assertEqual(value['status'],'preview');self.assertFalse(value['completion']['complete'])
            self.assertTrue(client.tab_closed and client.session_closed)
            validate_publication(value)
            history=json.loads(Path(str(output)+'.history.json').read_text())
            self.assertEqual(len(history['snapshots']),2);self.assertEqual(len(history['inventories']),1)
            self.assertTrue(all(not s['absence_supported']for s in history['snapshots']))
            initial=json.loads(Path(value['evidence']['initial_catalog']['path']).read_text())
            final=json.loads(Path(value['evidence']['final_catalog']['path']).read_text())
            self.assertEqual(initial['body'],final['body'])
            changed=deepcopy(value);changed['details']['6a1dc06b32164f5080ee8214']['name']='tampered'
            with self.assertRaisesRegex(AppFrontError,'publication_projection_mismatch'):validate_publication(changed)

    def test_latest_failure_preserves_historical_output(self):
        class Broken(Browser):
            def prepare(self,*_,**__):raise AppFrontError('unsupported_requested_schedule')
        with tempfile.TemporaryDirectory()as temp:
            output=Path(temp)/'capture.json';good=scrape(self.args(output),Client(),browser_class=Browser)
            with self.assertRaises(AppFrontError):scrape(self.args(output),Client(),browser_class=Broken)
            latest=json.loads(Path(str(output)+'.attempts.json').read_text())
            self.assertEqual(latest['status'],'failed');self.assertNotEqual(latest['run_id'],good['capture_run']['run_id'])
            self.assertEqual(json.loads(output.read_text())['capture_run']['run_id'],good['capture_run']['run_id'])


if __name__=='__main__':unittest.main()
