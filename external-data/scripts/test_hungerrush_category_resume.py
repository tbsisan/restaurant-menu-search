"""Synthetic multi-category acquisition/resumption over original source bodies."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import json,unittest
from bs4 import BeautifulSoup
from hungerrush_capture_storage import now,validate_publication
from hungerrush_contract import detail_task
from scrape_hungerrush_menu import scrape,parser
from test_hungerrush_worker import Client,Browser,F
from test_hungerrush_lifecycle import SyntheticBatchBrowser
class MultiCategoryBrowser(Browser):
 calls=[];stop_category=None;category_count=0
 def get(self,url,kind,item_id=None):
  self.calls.append((kind,url))
  if kind=='category':
   type(self).category_count+=1
   if type(self).stop_category==type(self).category_count:raise KeyboardInterrupt()
   name=url.split('Name=')[-1].lower();p=json.loads((F/(name+'-source.json')).read_text())
   if name=='pizza':
    # Synthetic overlap: same Water tile and source context occurs in two categories.
    b=BeautifulSoup(json.loads((F/'beverages-source.json').read_text())['body'],'html.parser');tile=b.select_one('[data-item-id=i36]');tile['data-item-grp']='Pizza';s=BeautifulSoup(p['body'],'html.parser');s.select_one('.menuItemsPlaceholder').append(tile);p['body']=str(s)
  else:p=json.loads((F/'water-source.json').read_text())
  p.update(method='GET',credentials_mode='same-origin',started_at=now(),finished_at=now());return p,self.save('synthetic-'+kind,p)
class CategoryResumeTests(unittest.TestCase):
 def setUp(self):MultiCategoryBrowser.calls=[];MultiCategoryBrowser.stop_category=None;MultiCategoryBrowser.category_count=0;SyntheticBatchBrowser.calls=[];SyntheticBatchBrowser.fail_after=None;SyntheticBatchBrowser.details=0;SyntheticBatchBrowser.category_reads=0;SyntheticBatchBrowser.drift=False
 def test_three_categories_resume_without_renewing_old_fragment_observation(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'m.json';a=parser().parse_args(['https://bcpizza.hungerrush.com/Order/Menu/1',str(p),'--category','Pizza','--category','Beverages','--category','Salads','--category-limit','3','--item-id','i36','--proxy-kind','static','--request-delay','0','0'])
   MultiCategoryBrowser.stop_category=2
   with self.assertRaises(KeyboardInterrupt):scrape(a,Client(),browser_class=MultiCategoryBrowser)
   work=json.loads(Path(str(p)+'.checkpoint.json').read_text());old=next(iter(work['category_acquisition']['phases']['initial'].values()));oid=old['observation_id'];old_snapshot=next(s for s in json.loads(Path(str(p)+'.discovery-history.json').read_text())['snapshots']if s['observation_id']==oid)
   MultiCategoryBrowser.stop_category=None;MultiCategoryBrowser.calls=[];client=Client();client.user_id='synthetic-profile-b';client.proxy={**client.proxy,'host':'synthetic-route-b'};v=scrape(a,client,browser_class=MultiCategoryBrowser);validate_publication(v,output=p)
   self.assertEqual(v['reused_category_fragments'],1);self.assertEqual(len(v['result']),22)
   water=next(i for i in v['result']if i['item_id']=='i36');self.assertEqual(len(water['memberships']),2)
   self.assertEqual(sum(k=='category'and u.endswith('Name=Pizza')for k,u in MultiCategoryBrowser.calls),1) # final only; initial reused
   new_snapshot=next(s for s in json.loads(Path(str(p)+'.discovery-history.json').read_text())['snapshots']if s['observation_id']==oid);self.assertEqual(old_snapshot,new_snapshot)
 def test_sampling_selection_resumes_and_explicit_scope_does_not_escape(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'m.json';base=['https://bcpizza.hungerrush.com/Order/Menu/1',str(p),'--category','Beverages','--proxy-kind','static','--request-delay','0','0','--per-category','2','--sample-seed','7']
   a=parser().parse_args(base);v=scrape(a,Client(),browser_class=SyntheticBatchBrowser);self.assertEqual(len(v['selected_keys']),2);self.assertEqual(len(v['units']),1)
   selected=v['selected_keys'];v=scrape(a,Client(),browser_class=SyntheticBatchBrowser);self.assertEqual(v['selected_keys'],selected);self.assertEqual(len(v['units']),2);self.assertTrue(v['completion']['batch_complete']);self.assertFalse(v['complete'])
   before=len(SyntheticBatchBrowser.calls);a=parser().parse_args(base+['--item-id','i36']);v=scrape(a,Client(),browser_class=SyntheticBatchBrowser);selected_items=[i['item_id']for i in v['result']if detail_task(i,v['context'])['key']in v['selected_keys']];self.assertTrue(set(selected_items)<= {'i36'})
if __name__=='__main__':unittest.main()
