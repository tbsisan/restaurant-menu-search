from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from appfront_browser import native_observation
from appfront_capture_storage import now,read,validate_publication
from appfront_inventory_receipts import validate_inventory_document
from appfront_lifecycle import tasks,select,task,scan,reusable,validate_batch_publication
from appfront_contract import AppFrontError,instant
from scrape_appfront_menu import parser,scrape
from test_appfront_worker import Client
from test_appfront_contract import FIXTURES

F=Path(__file__).parent/'fixtures/appfront-inventory-v2'
DOCUMENT=json.loads((F/'inventory.json').read_text())
RUN=DOCUMENT['run_id']
PACKETS={k:read(DOCUMENT['evidence'][k],RUN)for k in ('initial_catalog','best_sellers','availability','native_final')}


class BatchBrowser:
    calls=[]
    def __init__(self,client,tab,save,pacing,**_):self.actions=[]
    def state(self):
        value=deepcopy(PACKETS['native_final']);value['observed_at']=now()
        for index,c in enumerate(value['cards']):c['occurrence_id']='dom:'+str(index)
        return value
    def wait(self):return self.state()
    def prepare(self,identity,**_):
        self.identity=identity;self.schedule={'kind':'scheduled','requested_for':'2026-11-17T10:30:00-05:00'}
        return self.schedule,native_observation(self.state(),identity,self.schedule)
    def resources(self):return ['https://savvysliders.appfront.app/best-sellers.json','https://java-backend-production.appfront.ai/BeengoWebService/rest/OrderService/updateOrderAndBeginPayment']
    def url(self,identity,item_id=None):
        return identity['source_origin']+'/page-data/order/'+('items/'+item_id+'/'if item_id else'')+'page-data.json?branchId='+identity['branch_id']+'&servingOptionType=pickup'
    def get(self,url,identity,schedule):
        self.calls.append(url)
        if url.endswith('/shared-data.json'):body=json.loads((FIXTURES/'shared-data.json').read_text())['body']
        elif '/items/'in url:
            name='toast'if'6a1dc06b32164f5080ee8214'in url else'fries'
            body=json.loads((FIXTURES/(name+'-source.json')).read_text())['body']
            if name=='fries':
                # Deliberately synthetic unsupported pricing rule for terminal
                # queue behavior; real saved Fries is separately supported.
                injected=json.loads(body);injected['result']['pageContext']['itemData']['orderItemComponents'][0]['sequencePrices']=[{'synthetic_unsupported':True}]
                body=json.dumps(injected)
        elif 'best-sellers.json'in url:body=PACKETS['best_sellers']['body']
        elif 'getBranchesAvailability'in url:body=PACKETS['availability']['body']
        else:body=PACKETS['initial_catalog']['body']
        before=native_observation(self.state(),identity,schedule)if identity else self.state()
        start=now();finish=now();after=native_observation(self.state(),identity,schedule)if identity else self.state()
        return {'method':'GET','credentials_mode':'omit','requested_url':url,'response_url':url,'status':200,'content_type':'application/json',
            'started_at':start,'finished_at':finish,'body':body,'native_before':before,'native_after':after}


class BatchTests(unittest.TestCase):
    def args(self,output):
        return parser().parse_args(['https://savvysliders.appfront.app',str(output),'--branch-id','62dff1df51e66238960ed48f','--branch-name','Riverview',
            '--batch','--item-ids','6a1dc06b32164f5080ee8214','666b373827bb9b34bd0b0438','--scope','ordinary_menu','--pickup-at','2026-11-17T10:30:00-05:00',
            '--proxy-kind','static','--request-delay','0','0','--retry-delay','0','0','--sample-seed','7'])

    def test_scopes_and_committed_category_selection(self):
        from appfront_contract import instant
        packet=read(DOCUMENT['evidence']['final_catalog'],RUN)
        inventory=validate_inventory_document(DOCUMENT,clock=instant(packet['finished_at'])+timedelta(seconds=1))
        ordinary,ids,products=tasks(inventory,'ordinary_menu')
        promo,_,linked=tasks(inventory,'ordinary_and_promotional')
        self.assertEqual(len(ordinary),47);self.assertGreater(len(promo),47);self.assertLess(len(promo),76)
        self.assertEqual(len(promo),len(set([*ids,*linked])))
        work={};plan,mapping=select(work,inventory,{},scope='ordinary_menu',count=1,seed=4)
        self.assertTrue(plan['pending_keys']);committed=deepcopy(work['selection'])
        resumed,_=select(work,inventory,{},scope='ordinary_menu',count=1,seed=999)
        self.assertTrue(resumed['resumed']);self.assertEqual(committed['selected_keys'],work['selection']['selected_keys'])
        self.assertEqual(work['selection']['seed'],4)
        disappeared=deepcopy(inventory);missing=mapping[plan['pending_keys'][0]]['item_id']
        disappeared['evaluation']['ordinary_item_ids'].remove(missing)
        deferred,_=select(work,disappeared,{},scope='ordinary_menu',count=1,seed=999)
        self.assertIn(plan['pending_keys'][0],deferred['deferred_keys'])

    def test_interruption_resumption_and_terminal_unsupported(self):
        with tempfile.TemporaryDirectory()as temp:
            output=Path(temp)/'capture.json';args=self.args(output);BatchBrowser.calls=[]
            from menu_capture_storage import atomic_json as original_atomic_json
            triggered=False
            def interrupt_after_durable_detail(path,value):
                nonlocal triggered
                result=original_atomic_json(path,value)
                if str(path).endswith('.checkpoint.json')and value.get('units')and not triggered:
                    triggered=True;raise KeyboardInterrupt()
                return result
            with patch('appfront_batch_capture.atomic_json',side_effect=interrupt_after_durable_detail):
                with self.assertRaises(KeyboardInterrupt):scrape(args,Client(),browser_class=BatchBrowser)
            work=json.loads(Path(str(output)+'.checkpoint.json').read_text())
            self.assertEqual(work['last_attempt']['status'],'interrupted');self.assertEqual(len(work['units']),1)
            self.assertEqual(len(work['selection']['selected_keys']),2)
            history=json.loads(Path(str(output)+'.history.json').read_text())
            incomplete=next(o for o in history['snapshots']if o['stop_reason']=='incomplete')
            source=read(work['current_evidence']['initial_catalog'])
            self.assertEqual(instant(incomplete['started_at']),instant(source['started_at']))
            self.assertEqual(instant(incomplete['finished_at']),instant(source['finished_at']))
            self.assertEqual(incomplete['diagnostics']['failed_at'],work['last_attempt']['finished_at'])
            BatchBrowser.calls=[]
            value=scrape(args,Client(),browser_class=BatchBrowser)
            self.assertEqual(sum('/items/'in url for url in BatchBrowser.calls),1)
            self.assertEqual(value['completion']['successful_items'],1);self.assertEqual(value['completion']['unsupported_items'],1)
            self.assertFalse(value['completion']['complete']);self.assertFalse(value['completion']['requested_time_inventory_verified'])
            self.assertFalse(value['completion']['promotional_complete']);self.assertFalse(value['completion']['promotional_coverage_requested'])
            validate_publication(value)
            clock=instant(value['capture_run']['finished_at'])+timedelta(hours=25)
            with self.assertRaisesRegex(AppFrontError,'inventory_evidence_stale'):
                validate_batch_publication(value,clock=clock)
            inventory=validate_inventory_document(read(value['inventory_evidence']))
            modified=deepcopy(next(iter(value['detail_receipts'].values())));modified['max_age_hours']=1
            with self.assertRaisesRegex(AppFrontError,'inventory_evidence_stale'):
                reusable(modified,inventory,clock=instant(value['capture_run']['finished_at'])+timedelta(hours=2),max_age_hours=24)
            acquired=[u['acquired_at']for u in value['detail_receipts'].values()]
            BatchBrowser.calls=[];again=scrape(args,Client(),browser_class=BatchBrowser)
            self.assertFalse(any('/items/'in url for url in BatchBrowser.calls))
            self.assertEqual(sorted(acquired),sorted(u['acquired_at']for u in again['detail_receipts'].values()))

    def test_saved_queue_rejects_changed_context_price_evidence_and_age(self):
        # These are negative synthetic mutations of saved evidence, never live
        # observations or a reason to certify the modified inventory.
        with tempfile.TemporaryDirectory()as temp:
            output=Path(temp)/'capture.json';args=self.args(output);args.item_ids=['6a1dc06b32164f5080ee8214']
            value=scrape(args,Client(),browser_class=BatchBrowser)
            work=json.loads(Path(str(output)+'.checkpoint.json').read_text())
            clock=instant(value['capture_run']['finished_at'])+timedelta(seconds=1)
            inventory=validate_inventory_document(read(value['inventory_evidence']),clock=clock)
            reused,rejected=scan(work,inventory,clock=clock);self.assertEqual(len(reused),1);self.assertEqual(rejected,[])
            for field in ('source_origin','business_id','branch_id','pos_inner_menu_id','serving_option_id','source_schema'):
                changed=deepcopy(inventory);changed['catalog']['context'][field]='synthetic-wrong'
                with self.subTest(context=field):
                    reused,rejected=scan(work,changed,clock=clock)
                    self.assertFalse(reused);self.assertEqual(rejected[0]['reason'],'detail_context_changed')
            for mutate in (
                lambda v:v['catalog']['context']['schedule'].update(requested_for='2026-11-17T12:00:00-05:00'),
                lambda v:v['catalog']['context'].update(schedule={'kind':'preview'}),
                lambda v:v['catalog'].update(interpretation_version=999),
                lambda v:v['gate'].update(inventory_time_basis='requested_pickup_time'),
                lambda v:v['evaluation']['availability_current'].update(temporarilyUnavailablePosItems=['synthetic-stock-change'])):
                changed=deepcopy(inventory);mutate(changed)
                reused,rejected=scan(work,changed,clock=clock)
                self.assertFalse(reused);self.assertEqual(rejected[0]['reason'],'detail_context_changed')
            changed=deepcopy(inventory);changed['catalog']['products'][args.item_ids[0]]['serving_sizes'][0]['base_price']['amount_cents']+=1
            reused,rejected=scan(work,changed,clock=clock)
            self.assertFalse(reused);self.assertEqual(rejected[0]['reason'],'detail_binding_changed')
            plan,_=select(deepcopy(work),changed,reused,scope='ordinary_menu',requested_ids=args.item_ids,seed=7)
            self.assertEqual(len(plan['pending_keys']),1)
            original=deepcopy(next(iter(work['units'].values())))
            for field in ('packet','runtime'):
                damaged=deepcopy(work);next(iter(damaged['units'].values()))[field]['sha256']='0'*64
                reused,rejected=scan(damaged,inventory,clock=clock)
                self.assertFalse(reused);self.assertEqual(len(rejected),1)
            changed_age=deepcopy(work);next(iter(changed_age['units'].values()))['acquired_at']=now()
            reused,rejected=scan(changed_age,inventory,clock=clock)
            self.assertFalse(reused);self.assertEqual(rejected[0]['reason'],'detail_original_age_changed')
            reused,rejected=scan(work,inventory,clock=clock+timedelta(hours=25))
            self.assertFalse(reused);self.assertEqual(rejected[0]['reason'],'inventory_evidence_stale')
            self.assertEqual(next(iter(work['units'].values())),original)


if __name__=='__main__':unittest.main()
