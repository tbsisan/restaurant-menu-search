"""Injected lifecycle fixtures: no live accepted context is claimed here."""
import copy
from datetime import datetime,timezone,timedelta
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from menu_capture_storage import atomic_json,read_artifact
from eatstreet_contract import *
from eatstreet_data import parse_catalog
import eatstreet_lifecycle as lifecycle
from test_eatstreet_contract import CONTEXT
from test_eatstreet_worker import Browser,Client
from scrape_eatstreet_menu import scrape,parser
import requests

class BatchBrowser(Browser):
    option_calls=0;interrupt_at=None;missing=None;drift=False;menu_calls=0
    def get(self,kind,pid=None):
        if kind=='options':
            type(self).option_calls+=1
            if type(self).interrupt_at==type(self).option_calls:raise KeyboardInterrupt()
            return {'requested_url':endpoint(self.context,'options',pid),'url':endpoint(self.context,'options',pid),'status':200,
                    'content_type':'application/json','body':'[]','started_at':lifecycle.now(),'finished_at':lifecycle.now()}
        packet=super().get(kind,pid)
        if kind=='menu':
            type(self).menu_calls+=1
            data=json.loads(packet['body'])
            if self.missing:
                data['products']=[p for p in data['products'] if str(p['id'])!=self.missing]
                for c in data['categories']:
                    if 'productIds' in c:c['productIds']=[p for p in c['productIds'] if str(p)!=self.missing]
            if self.drift and type(self).menu_calls%2==0:data['products'][0]['price']+=1
            packet['body']=json.dumps(data)
        return packet

def args_for(directory,ids=None,extra=()):
    options=[CONTEXT['source_url'],str(Path(directory)/'pickup/out.json'),'--user','injected-profile-a','--detail-limit','1']
    if ids:options+=['--item-ids',*ids]
    return parser().parse_args(options+list(extra))

class LifecycleTests(unittest.TestCase):
    def test_new_schedule_archives_pending_old_batch_and_commits_new_selection(self):
        class Scheduled(BatchBrowser):
            def __init__(self,*a,**k):
                super().__init__(*a,**k)
                self.context['schedule']=requested_schedule(k.get('pickup_at'))
        with tempfile.TemporaryDirectory() as d:
            a=args_for(d,['36056938','36056899']);scrape(a,Client(),browser_class=Scheduled)
            work=json.loads(Path(str(a.output)+'.checkpoint.json').read_text());old=work['selection']['batch_id']
            a.item_ids=['36056909'];a.pickup_at=CONTEXT['capture_date']+'T15:00:00-05:00'
            result=scrape(a,Client(),browser_class=Scheduled)
            self.assertNotEqual(result['selection']['batch_id'],old)
            self.assertEqual(result['selection']['selected_keys'],['36056909'])
            work=json.loads(Path(str(a.output)+'.checkpoint.json').read_text())
            self.assertEqual(work['selection_history'][-1]['stop_reason'],'incompatible_fulfillment_context')
            self.assertEqual(work['selection_history'][-1]['selected_keys'],['36056938','36056899'])

    def setUp(self):
        BatchBrowser.option_calls=BatchBrowser.menu_calls=0;BatchBrowser.interrupt_at=None;BatchBrowser.missing=None;BatchBrowser.drift=False;BatchBrowser.accepted=True

    def test_interrupted_batch_resumes_another_process_profile(self):
        with tempfile.TemporaryDirectory() as d:
            args=args_for(d,['36056938','36056899'],['--detail-limit','2'])
            BatchBrowser.interrupt_at=2
            with self.assertRaises(KeyboardInterrupt):scrape(args,Client(),browser_class=BatchBrowser)
            work=json.loads(Path(str(args.output)+'.checkpoint.json').read_text());batch=work['selection']['batch_id']
            self.assertEqual(work['entries']['36056938']['status'],'success');self.assertEqual(work['last_attempt']['status'],'interrupted')
            code="from test_eatstreet_lifecycle import *; a=args_for(sys.argv[1],['36056938','36056899']); a.user='injected-profile-b'; scrape(a,Client(),browser_class=BatchBrowser)"
            result=subprocess.run([sys.executable,'-c',code,d],cwd=Path(__file__).parent,capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            work=json.loads(Path(str(args.output)+'.checkpoint.json').read_text());self.assertEqual(work['selection']['batch_id'],batch)
            self.assertEqual(work['last_attempt']['progress']['successful'],2)
            self.assertTrue(work['last_attempt']['progress']['batch_complete']);self.assertFalse(work['last_attempt']['progress']['served_menu_complete'])
            self.assertEqual(len(list((args.output.parent/(args.output.stem+'-raw')/'bodies').glob('*.json'))),3)
            h=json.loads(Path(str(args.output)+'.discovery-history.json').read_text());self.assertEqual(len(h['inventories']),1)

    def test_freshness_hash_binding_and_context_revalidation(self):
        with tempfile.TemporaryDirectory() as d:
            a=args_for(d,['36056938']);capture=scrape(a,Client(),browser_class=BatchBrowser)
            r=capture['receipts']['36056938'];context=capture['context'];work=json.loads(Path(str(a.output)+'.checkpoint.json').read_text())
            menu=lifecycle.read(work['inventory_reference']);catalog=parse_catalog(response_body(menu,endpoint(context,'menu'),'menu'),BatchBrowser(None,None,None).restaurant)
            self.assertTrue(lifecycle.receipt(r,catalog,context,max_age_hours=24))
            with self.assertRaises(EatStreetError) as e:lifecycle.receipt(r,catalog,context,max_age_hours=24,clock=datetime.now(timezone.utc)+timedelta(days=2))
            self.assertEqual(e.exception.code,'expired_receipt')
            other=copy.deepcopy(context);other['schedule']={'kind':'scheduled','requested_for':'2026-11-18T12:00:00-05:00'}
            with self.assertRaises(EatStreetError):lifecycle.receipt(r,catalog,other,max_age_hours=24)
            changed=copy.deepcopy(catalog);next(p for p in changed['items'] if p['id']=='36056938')['raw']['price']=9
            with self.assertRaises(EatStreetError):lifecycle.receipt(r,changed,context,max_age_hours=24)
            packet=lifecycle.read(r);Path(packet['response']['path']).write_text('{}')
            with self.assertRaises(EatStreetError) as e:lifecycle.receipt(r,catalog,context,max_age_hours=24)
            self.assertEqual(e.exception.code,'damaged_evidence')

    def test_disappeared_committed_product_deferred(self):
        with tempfile.TemporaryDirectory() as d:
            a=args_for(d,['36056938','36056899']);scrape(a,Client(),browser_class=BatchBrowser)
            BatchBrowser.missing='36056899';result=scrape(a,Client(),browser_class=BatchBrowser)
            work=json.loads(Path(str(a.output)+'.checkpoint.json').read_text())
            self.assertEqual(work['selection_history'][-1]['deferred_keys'],['36056899'])
            self.assertEqual(BatchBrowser.option_calls,1)

    def test_drift_rejects_publication_preserves_success(self):
        with tempfile.TemporaryDirectory() as d:
            a=args_for(d,['36056938']);BatchBrowser.drift=True
            with self.assertRaises(EatStreetError) as e:scrape(a,Client(),browser_class=BatchBrowser)
            self.assertEqual(e.exception.code,'inventory_drift');self.assertFalse(a.output.exists())
            work=json.loads(Path(str(a.output)+'.checkpoint.json').read_text());self.assertEqual(work['entries']['36056938']['status'],'success')

    def test_category_sampling_dedup_and_selected_scope(self):
        with tempfile.TemporaryDirectory() as d:
            a=args_for(d,extra=['--per-category','1','--sample-seed','17']);result=scrape(a,Client(),browser_class=BatchBrowser)
            self.assertEqual(len(result['selection']['selected_keys']),8)
            self.assertEqual(len(set(result['selection']['selected_keys'])),8)
            self.assertFalse(result['completion']['batch_complete']);self.assertEqual(result['completion']['successful'],1)

    def test_completion_and_reuse_never_refresh_acquisition(self):
        with tempfile.TemporaryDirectory() as d:
            a=args_for(d,['36056938']);first=scrape(a,Client(),browser_class=BatchBrowser)
            ref=first['receipts']['36056938'];stamp=lifecycle.read(lifecycle.read(ref)['response'])['started_at']
            second=scrape(a,Client(),browser_class=BatchBrowser)
            self.assertEqual(second['receipts']['36056938'],ref)
            self.assertEqual(lifecycle.read(lifecycle.read(ref)['response'])['started_at'],stamp)
            damaged=copy.deepcopy(second);damaged['complete']=True
            with self.assertRaises(EatStreetError):lifecycle.validate_publication(damaged)
            m=lifecycle.read(second['evidence']['initial_menu']);catalog=parse_catalog(response_body(m,endpoint(CONTEXT,'menu'),'menu'),BatchBrowser(None,None,None).restaurant)
            all_results={p['id']:{} for p in catalog['items']}
            p=lifecycle.progress(catalog,{'selected_keys':['36056938']},all_results)
            self.assertTrue(p['served_menu_complete']);self.assertFalse(p['restaurant_complete'])
            all_results.pop('36056899');self.assertFalse(lifecycle.progress(catalog,{},all_results)['served_menu_complete'])

    def test_bounded_read_retry_saved_before_recovery(self):
        class RetryBrowser(BatchBrowser):
            failed=False;recovered=False
            def get(self,kind,pid=None):
                if kind=='options' and not self.failed:
                    self.failed=True;raise requests.ConnectionError('injected transport failure')
                return super().get(kind,pid)
            def recover(self):
                state=json.loads(Path(str(self.output)+'.checkpoint.json').read_text())
                last=state['stages'][-1]
                self.__class__.recovered=last['phase']=='options_get' and last['attempts'][0]['recovery']=='pending'
                return True
        with tempfile.TemporaryDirectory() as d:
            a=args_for(d,['36056938'],['--retry-delay','0','0']);RetryBrowser.output=a.output
            result=scrape(a,Client(),browser_class=RetryBrowser)
            self.assertTrue(RetryBrowser.recovered);self.assertEqual(result['completion']['successful'],1)
            work=json.loads(Path(str(a.output)+'.checkpoint.json').read_text())
            self.assertTrue(any(s['phase']=='options_get' and len(s['attempts'])==2 for s in work['stages']))

    def test_source_bodies_are_physically_deduplicated_across_bookends_and_runs(self):
        with tempfile.TemporaryDirectory() as d:
            a=args_for(d,['36056938']);BatchBrowser.accepted=False
            first=scrape(a,Client(),browser_class=BatchBrowser);second=scrape(a,Client(),browser_class=BatchBrowser)
            raw=a.output.parent/(a.output.stem+'-raw');envelopes=[]
            for f in raw.glob('*/*.json'):
                v=json.loads(f.read_text())
                if isinstance(v,dict) and 'requested_url' in v:
                    self.assertNotIn('body',v);self.assertEqual(v['body_storage'],'content_addressed_utf8')
                    envelopes.append(v)
            self.assertEqual(len(envelopes),8) # 2 restaurant + 4 menu + 2 options
            blobs=list((raw/'bodies').glob('*.json'));self.assertEqual(len(blobs),3)
            for kind in ('/menu?','/options','?yelp_site='):
                records=[x for x in envelopes if kind in x['requested_url']]
                self.assertEqual(len({x['source_body']['path'] for x in records}),1)
                self.assertEqual(len({x['started_at'] for x in records}),len(records))
            lifecycle.validate_publication(first);lifecycle.validate_publication(second)
            # Legacy raw source packet compatibility is retained independently.
            from test_eatstreet_contract import fixture
            legacy=fixture('coleslaw-options.json');ref=atomic_json(Path(d)/'legacy.json',legacy)
            self.assertEqual(lifecycle.read(ref),legacy)

if __name__=='__main__':unittest.main()
