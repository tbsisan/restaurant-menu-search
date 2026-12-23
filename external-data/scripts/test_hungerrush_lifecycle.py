"""Synthetic lifecycle faults; no network or claim of live validation."""
from copy import deepcopy
from datetime import datetime,timezone,timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from menu_capture_storage import atomic_json,read_artifact
from menu_detail_queue import plan_batch
from hungerrush_contract import *
import hungerrush_capture_storage as storage
from scrape_hungerrush_menu import scrape,parser
from test_hungerrush_worker import Client,Browser,F
class SyntheticBatchBrowser(Browser):
 calls=[];fail_after=None;details=0;drift=False;category_reads=0
 def get(self,url,kind,item_id=None):
  self.calls.append((kind,item_id))
  if kind=='detail':
   if self.fail_after is not None and self.details>=self.fail_after:raise KeyboardInterrupt()
   self.details+=1
   p=json.loads((F/'water-source.json').read_text());d=json.loads(p['body'])
   # Synthetic forms cloned from Water; IDs/titles deliberately rebound for queue tests.
   ident=item_id;cat=json.loads((F/'beverages-source.json').read_text());rows=storage.parse_category(cat,self.identity,url.split('/Order/Item')[0]+'/order/items/1?Name=Beverages')['items'];item=next(i for i in rows if i['item_id']==ident)
   d['html']=d['html'].replace('i36',ident);d['title']='Customize '+item['name'];p['body']=json.dumps(d);p['url']=p['requested_url']=url
  else:
   self.category_reads+=1;p=json.loads((F/'beverages-source.json').read_text())
   if self.drift and self.category_reads%2==0:p['body']=p['body'].replace('data-item-display="(16.9oz)Water"','data-item-display="Changed Water"')
  p['started_at']=storage.now();p['finished_at']=storage.now();p.update(method='GET',credentials_mode='same-origin');return p,self.save('synthetic-'+kind+'-response',p)
class LifecycleTests(unittest.TestCase):
 def setUp(self):SyntheticBatchBrowser.calls=[];SyntheticBatchBrowser.fail_after=None;SyntheticBatchBrowser.details=0;SyntheticBatchBrowser.category_reads=0;SyntheticBatchBrowser.drift=False
 def args(self,p):return parser().parse_args(['https://bcpizza.hungerrush.com/Order/Menu/1',str(p),'--category','Beverages','--detail-limit','2','--proxy-kind','static','--request-delay','0','0','--retry-delay','0','0'])
 def test_interrupt_resumption_and_full_supported_scope(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'m.json';a=self.args(p);SyntheticBatchBrowser.fail_after=1
   with self.assertRaises(KeyboardInterrupt):scrape(a,Client(),browser_class=SyntheticBatchBrowser)
   w=json.loads(Path(str(p)+'.checkpoint.json').read_text());self.assertEqual(len(w['units']),1);selected=w['selection']['selected_keys'];self.assertEqual(len(selected),9)
   SyntheticBatchBrowser.fail_after=None
   for _ in range(4):v=scrape(a,Client(),browser_class=SyntheticBatchBrowser)
   self.assertEqual(len(v['units']),9);self.assertTrue(v['completion']['scoped_partial_complete']);self.assertFalse(v['completion']['full_price_complete'])
   self.assertEqual(sum(k=='detail'for k,_ in SyntheticBatchBrowser.calls),10)
   h=json.loads(Path(str(p)+'.discovery-history.json').read_text());self.assertEqual(len(h['inventories']),1);self.assertTrue(any(r['stop_reason']=='incomplete'for r in h['snapshots']))
 def test_original_freshness_hash_context_and_binding(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'m.json';v=scrape(self.args(p),Client(),browser_class=SyntheticBatchBrowser);ctx=v['context'];i=next(i for i in v['result']if detail_task(i,ctx)['key']in v['units']);u=v['units'][detail_task(i,ctx)['key']]
   storage.reusable(u,i,ctx,max_age_hours=24,clock=datetime.now(timezone.utc))
   changed=deepcopy(i);changed['name']='Changed'
   with self.assertRaises(HungerRushError):storage.reusable(u,changed,ctx,max_age_hours=24,clock=datetime.now(timezone.utc))
   short=deepcopy(u);short['max_age_hours']=.000001
   with self.assertRaises(HungerRushError):storage.reusable(short,i,ctx,max_age_hours=24,clock=datetime.now(timezone.utc)+timedelta(seconds=1))
   with self.assertRaises(HungerRushError):storage.reusable(u,i,{**ctx,'requested_time':'asap'},max_age_hours=24,clock=datetime.now(timezone.utc))
   raw=Path(u['source']['path']);raw.write_text(raw.read_text()+' ')
   with self.assertRaises(ValueError):storage.reusable(u,i,ctx,max_age_hours=24,clock=datetime.now(timezone.utc))
 def test_drift_suppresses_completion(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'m.json';SyntheticBatchBrowser.drift=True
   with self.assertRaises(HungerRushError):scrape(self.args(p),Client(),browser_class=SyntheticBatchBrowser)
   self.assertFalse(p.exists());w=json.loads(Path(str(p)+'.checkpoint.json').read_text());self.assertNotIn('bookends_validated',w['inventory']);self.assertEqual(len(w['units']),2)
 def test_roster_ignores_native_active_state_but_rejects_source_changes(self):
  from hungerrush_data import parse_shell
  rows=parse_shell((F/'carryout.html').read_text(),'https://bcpizza.hungerrush.com/Order/Menu/1')['categories'];changed=deepcopy(rows);changed[0]['raw_attributes']['data-active']='False'
  self.assertEqual(storage.roster_signature(rows),storage.roster_signature(changed));changed[0]['url']+='?Unexpected=true'
  self.assertNotEqual(storage.roster_signature(rows),storage.roster_signature(changed))
 def test_new_detail_forces_new_final_bookend_and_rejects_old_final(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'m.json';a=self.args(p);a.detail_limit=1;first=scrape(a,Client(),browser_class=SyntheticBatchBrowser);old_final=deepcopy(first['evidence']['final']);old_receipts=deepcopy(first['evidence']['category_receipts']['final'])
   work=json.loads(Path(str(p)+'.checkpoint.json').read_text());work['category_acquisition']['state']='incomplete';atomic_json(str(p)+'.checkpoint.json',work);SyntheticBatchBrowser.calls=[]
   second=scrape(a,Client(),browser_class=SyntheticBatchBrowser);self.assertEqual(sum(k=='category'for k,_ in SyntheticBatchBrowser.calls),1);self.assertNotEqual(second['evidence']['final'],old_final)
   bad=deepcopy(second);bad['evidence']['final']=old_final;bad['evidence']['category_receipts']['final']=old_receipts
   with self.assertRaises(HungerRushError)as e:storage.validate_publication(bad)
   self.assertEqual(e.exception.code,'final_bookend_precedes_detail_or_source')
 def test_shared_selection_defers_only_current_roster(self):
  p=plan_batch(['a','b'],['a'],lambda:['b'],selected_keys=['a','gone']);self.assertEqual(p['previous_deferred_keys'],['gone']);self.assertEqual(p['pending_keys'],['b'])
if __name__=='__main__':unittest.main()
