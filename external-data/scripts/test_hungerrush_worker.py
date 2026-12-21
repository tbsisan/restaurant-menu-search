from copy import deepcopy
from datetime import datetime,timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from hungerrush_contract import *
from hungerrush_data import parse_shell
from hungerrush_capture_storage import *
from scrape_hungerrush_menu import parser,scrape,classify
F=Path(__file__).with_name('fixtures')/'hungerrush-v1'
class Client:
 user_id='synthetic-worker-test';proxy={'host':'test','port':'80','username':'x','password':'x'};route_verified=True
 egress_evidence={'verified':True,'browser_sha256':'a'*64,'direct_sha256':'b'*64,'verified_at':now()}
 def open_tab(self,*a):self.egress_evidence={**self.egress_evidence,'verified_at':now()};return 'synthetic-tab'
 def close_tab(self,*a,**kw):self.tab_closed=True
 def close_session(self,**kw):self.session_closed=True
 def screenshot(self,*a):return b'test-only-not-png'
class Browser:
 calls=[];failure=None
 def __init__(self,c,t,save,pacing):self.client=c;self.save=save
 def state(self):return {'html':(F/'carryout.html').read_text(),'url':'https://bcpizza.hungerrush.com/Order/Menu/1'}
 checked_state=state
 def prepare(self,requested=None):
  s=self.state();self.identity=parse_shell(s['html'],s['url'])['identity'];return {'identity':self.identity,'context':context(self.identity,requested_time=requested),'native':s}
 def detail_url(self,item):return 'https://bcpizza.hungerrush.com/Order/Item?Id=1&ItemId='+item['item_id']
 def get(self,url,kind,item_id=None):
  self.calls.append((kind,item_id))
  if kind=='detail'and self.failure:raise self.failure
  n='beverages-source'if kind=='category'else'water-source';p=json.loads((F/(n+'.json')).read_text());p['started_at']=now();p['finished_at']=now();p.update(method='GET',credentials_mode='same-origin')
  return p,self.save(kind+'-response',p)
class WorkerTests(unittest.TestCase):
 def args(self,p):return parser().parse_args(['https://bcpizza.hungerrush.com/Order/Menu/1',str(p),'--category','Beverages','--item-id','i36','--proxy-kind','static','--request-delay','0','0','--retry-delay','0','0'])
 def setUp(self):Browser.calls=[];Browser.failure=None
 def test_bounded_worker_and_reuse(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'pickup'/'menu.json';c=Client();v=scrape(self.args(p),c,browser_class=Browser)
   self.assertTrue(c.tab_closed and c.session_closed);self.assertEqual(v['completion']['successful_tasks'],1);self.assertTrue(v['completion']['batch_complete']);self.assertFalse(v['complete'])
   validate_publication(v,output=p);self.assertEqual(Browser.calls,[('category',None),('detail','i36'),('category',None)])
   Browser.calls=[];v=scrape(self.args(p),Client(),browser_class=Browser);self.assertNotIn(('detail','i36'),Browser.calls);self.assertTrue(v['completion']['batch_complete'])
   h=json.loads(Path(str(p)+'.discovery-history.json').read_text());self.assertEqual(len(h['snapshots']),4);self.assertEqual(len(h['inventories']),1)
 def test_newer_failure_invalidates_old_success(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'menu.json';v=scrape(self.args(p),Client(),browser_class=Browser)
   # Inject source parser failure in a fresh detail attempt. Clearly synthetic.
   work=json.loads(Path(str(p)+'.checkpoint.json').read_text());work['units']={};atomic_json(str(p)+'.checkpoint.json',work);Browser.failure=HungerRushError('application_error')
   with self.assertRaises(HungerRushError):scrape(self.args(p),Client(),browser_class=Browser)
   with self.assertRaises(HungerRushError):validate_publication(v,output=p)
   h=json.loads(Path(str(p)+'.discovery-history.json').read_text());self.assertEqual(h['snapshots'][-1]['stop_reason'],'incomplete')
 def test_false_branch_keeps_catalog_without_detail_or_cart_action(self):
  from bs4 import BeautifulSoup
  class FalseBranchBrowser(Browser):
   def get(self,url,kind,item_id=None):
    packet,ref=super().get(url,kind,item_id)
    if kind=='category':
     soup=BeautifulSoup(packet['body'],'html.parser');soup.select_one('[data-item-id=i36]')['data-item-hasoptions']='False';packet['body']=str(soup);ref=self.save('synthetic-false-branch-category',packet)
    return packet,ref
  with TemporaryDirectory()as d:
   p=Path(d)/'m.json'
   with self.assertRaises(HungerRushError)as e:scrape(self.args(p),Client(),browser_class=FalseBranchBrowser)
   self.assertEqual(e.exception.code,'unsupported_safe_detail_for_optionless_item');self.assertFalse(any(k=='detail'for k,_ in Browser.calls));self.assertFalse(p.exists())
 def test_unsupported_schedule_not_retried(self):
  self.assertFalse(classify(HungerRushError('unsupported_scheduled_pickup'),'carryout')['retryable'])
  e=HungerRushError('source_http_error');e.status=503
  self.assertTrue(classify(e,'detail_get')['retryable']);self.assertFalse(classify(e,'native_item')['retryable'])
  import requests
  r=requests.Response();r.status_code=503;browser_error=requests.HTTPError(response=r);self.assertEqual(classify(browser_error,'carryout')['kind'],'HTTPError');browser_error.native_action=True;self.assertEqual(classify(browser_error,'carryout')['kind'],'native_action_unverified')

 def test_default_geo_mode_and_headless_vs_require_headed(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'pickup'/'headless.json'
   a=self.args(p)
   self.assertEqual(a.geo_mode,'session-location')
   self.assertFalse(a.require_headed)
   headless_client=Client();headless_client.health_response={'backend':'official-camoufox','headless':True}
   v=scrape(a,headless_client,browser_class=Browser)
   validate_publication(v,output=p)
   validate_publication(json.loads(p.read_text()),output=p)
   with self.assertRaises(HungerRushError)as err:
    validate_publication(v,output=p,require_headed=True)
   self.assertEqual(err.exception.code,'invalid_runtime')
   p2=Path(d)/'pickup'/'headed_required.json'
   a_headed=parser().parse_args(['https://bcpizza.hungerrush.com/Order/Menu/1',str(p2),'--category','Beverages','--item-id','i36','--require-headed','--proxy-kind','static','--request-delay','0','0','--retry-delay','0','0'])
   with self.assertRaises(HungerRushError)as err2:
    scrape(a_headed,headless_client,browser_class=Browser)
   self.assertEqual(err2.exception.code,'headed_official_backend_required')
   bad_client=Client();bad_client.health_response={'backend':'legacy-fork','headless':False}
   with self.assertRaises(HungerRushError)as err3:
    scrape(self.args(Path(d)/'pickup'/'bad.json'),bad_client,browser_class=Browser)
   self.assertEqual(err3.exception.code,'official_backend_required')

 def test_proportional_sampling_finish_tail_and_overlap_revisits(self):
  class ThreeCatBrowser(Browser):
   calls=[]
   def get(self,url,kind,item_id=None):
    self.calls.append((kind,item_id if kind=='detail'else url))
    if kind=='category':
     name=url.split('Name=')[-1].lower()
     p=json.loads((F/(name+'-source.json')).read_text())
    else:
     if item_id in ('i1','i2','i3','i4','i5','i6','i7'):
      cat_name,tmpl,base='pizza','create-your-own-source','i1'
     elif item_id in ('i25','i26','i27','i28','i29','i30'):
      cat_name,tmpl,base='salads','tossed-salad-source','i25'
     else:
      cat_name,tmpl,base='beverages','water-source','i36'
     cat_pkt=json.loads((F/(cat_name+'-source.json')).read_text())
     rows=parse_category(cat_pkt,self.identity,cat_pkt['requested_url'])['items']
     item=next(i for i in rows if i['item_id']==item_id)
     p=json.loads((F/(tmpl+'.json')).read_text())
     body=json.loads(p['body']);body['html']=body['html'].replace(base,item_id);body['title']='Customize '+item['name']
     p['body']=json.dumps(body);p['url']=p['requested_url']=url
    p.update(method='GET',credentials_mode='same-origin',started_at=now(),finished_at=now())
    return p,self.save('synthetic-'+kind,p)
  with TemporaryDirectory()as d:
   p=Path(d)/'pickup'/'multi.json'
   base=['https://bcpizza.hungerrush.com/Order/Menu/1',str(p),'--category','Pizza','--category','Beverages','--category','Salads','--target-fraction','0.35','--max-per-section','4','--overlap-rate','0.5','--proxy-kind','static','--request-delay','0','0','--retry-delay','0','0']
   # Run 1: no prior successes -> no overlap revisits, proportional sampling draws subset <= max-per-section per category.
   ThreeCatBrowser.calls=[]
   v1=scrape(parser().parse_args(base+['--sample-seed','11']),Client(),browser_class=ThreeCatBrowser)
   self.assertEqual(len(v1['result']),22)
   self.assertGreater(len(v1['units']),0)
   self.assertLess(len(v1['units']),22)
   self.assertEqual(v1['overlap_keys'],[])
   self.assertEqual(v1['sampling_policy']['target_fraction'],0.35)
   self.assertEqual(v1['sampling_policy']['max_per_section'],4)
   self.assertEqual(v1['sampling_policy']['overlap_rate'],0.5)
   # On-disk publication & checkpoint are compacted with option_groups_table and still validate cleanly.
   disk_pub=json.loads(p.read_text())
   self.assertEqual(disk_pub[VERSION_KEY],STORAGE_VERSION)
   self.assertIn(TABLE_KEY,disk_pub)
   validate_publication(disk_pub,output=p)
   # Run 2: overlap_rate=0.5 revisits previously captured items cleanly without polluting selected_keys.
   prior_keys=set(v1['units'])
   ThreeCatBrowser.calls=[]
   v2=scrape(parser().parse_args(base+['--sample-seed','22']),Client(),browser_class=ThreeCatBrowser)
   self.assertTrue(len(v2['units'])>len(prior_keys))
   self.assertTrue(set(v2['selected_keys']).isdisjoint(prior_keys))
   self.assertTrue(set(v2['overlap_keys'])<=prior_keys)
   detail_calls=[iid for kind,iid in ThreeCatBrowser.calls if kind=='detail']
   self.assertEqual(len(detail_calls),len(v2['selected_keys'])+len(v2['overlap_keys']))
   validate_publication(v2,output=p)
   # Keep running proportional passes until complete; verify finish_tail=5 absorbs final <= 5 items in one pass.
   seen_tail_absorb=False
   cur=v2
   for seed in range(33,80):
    if cur['complete']:break
    remaining_before=22-len(cur['units'])
    ThreeCatBrowser.calls=[]
    cur=scrape(parser().parse_args(base+['--sample-seed',str(seed)]),Client(),browser_class=ThreeCatBrowser)
    if remaining_before<=5:
     self.assertTrue(cur['complete'])
     self.assertEqual(len(cur['selected_keys']),remaining_before)
     seen_tail_absorb=True
     break
    elif cur['complete']:
     seen_tail_absorb=True
     break
   self.assertTrue(cur['complete'])
   self.assertEqual(len(cur['units']),22)
   self.assertTrue(seen_tail_absorb)
   # Run after completion: 0 pending -> 0 overlap revisits and 0 detail fetches.
   ThreeCatBrowser.calls=[]
   v_done=scrape(parser().parse_args(base+['--sample-seed','99']),Client(),browser_class=ThreeCatBrowser)
   self.assertTrue(v_done['complete'])
   self.assertEqual(v_done['overlap_keys'],[])
   self.assertEqual([c for c in ThreeCatBrowser.calls if c[0]=='detail'],[])

 def test_full_roster_category_discovery_and_sampling_validation(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'pickup'/'allcats.json'
   class AllCatBrowser(Browser):
    calls=[]
    def get(self,url,kind,item_id=None):
     self.calls.append((kind,url))
     if kind=='category':
      p_src=json.loads((F/'beverages-source.json').read_text())
      p_src['url']=p_src['requested_url']=url
     else:
      p_src=json.loads((F/'water-source.json').read_text());p_src['url']=p_src['requested_url']=url
     p_src.update(method='GET',credentials_mode='same-origin',started_at=now(),finished_at=now())
     return p_src,self.save('synthetic-'+kind,p_src)
   # Omitting --category acquires roster Name= categories bounded by --category-limit 2.
   a=parser().parse_args(['https://bcpizza.hungerrush.com/Order/Menu/1',str(p),'--category-limit','2','--detail-limit','1','--item-id','i36','--proxy-kind','static','--request-delay','0','0','--retry-delay','0','0'])
   v=scrape(a,Client(),browser_class=AllCatBrowser)
   self.assertEqual(len(v['category_scope']),2)
   self.assertIsNone(v['request_scope']['categories'])
   self.assertEqual(len(v['category_labels']),2)
   validate_publication(v,output=p)
   # Reject invalid sampling flags cleanly.
   for bad_flags,code in [
    (['--target-fraction','0'], 'invalid_sampling_fraction'),
    (['--target-fraction','1.5'], 'invalid_sampling_fraction'),
    (['--target-fraction','0.5','--mean-per-category','2'], 'ambiguous_sampling_policy'),
    (['--max-per-section','0'], 'invalid_max_per_section'),
    (['--overlap-rate','1.2'], 'invalid_overlap_rate'),
   ]:
    bad_args=parser().parse_args(['https://bcpizza.hungerrush.com/Order/Menu/1',str(Path(d)/'bad.json'),*bad_flags,'--proxy-kind','static'])
    with self.assertRaises(HungerRushError)as err:
     scrape(bad_args,Client(),browser_class=Browser)
    self.assertEqual(err.exception.code,code)
if __name__=='__main__':unittest.main()
