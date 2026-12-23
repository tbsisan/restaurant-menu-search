"""Native readiness regression with saved source evidence; no browser/network."""
from copy import deepcopy
from pathlib import Path
import json
import unittest
import requests
from unittest.mock import patch
from hungerrush_browser import HungerRushBrowser,STATE
from hungerrush_data import parse_shell
from hungerrush_contract import HungerRushError
from menu_capture_control import Pacing
F=Path(__file__).with_name('fixtures')/'hungerrush-v1'
class Client:
 def __init__(self):self.clicked=[];self.state_calls=0
 def evaluate(self,tab,expression,**kw):
  if expression==STATE:
   self.state_calls+=1
   if self.state_calls==1:return {'url':'https://bcpizza.hungerrush.com/Order/OrderType','html':'<input id="carryout">','text':'Carryout','dialogs':[]}
   if self.state_calls==2:return {'url':'https://bcpizza.hungerrush.com/Order/Menu/1','html':'<div>Loading</div>','text':'Loading','dialogs':[]}
   return {'url':'https://bcpizza.hungerrush.com/Order/Menu/1','html':(F/'carryout.html').read_text(),'text':'Carryout','dialogs':[]}
  if '!!document.querySelector' in expression:return True
  if 'fetch(url' in expression:return json.loads((F.parent/'hungerrush-source-v1/core-bundle.json').read_text())
  raise AssertionError(expression[:100])
 def click(self,tab,selector):self.clicked.append(selector)
class AmbiguousClient(Client):
 def evaluate(self,tab,expression,**kw):
  if expression==STATE and self.state_calls==1:
   self.state_calls+=1;r=requests.Response();r.status_code=502;raise requests.HTTPError(response=r)
  return super().evaluate(tab,expression,**kw)
 def click(self,tab,selector):
  super().click(tab,selector);r=requests.Response();r.status_code=502;raise requests.HTTPError(response=r)
class ReadClient(Client):
 requests=0
 def evaluate(self,tab,expression,**kw):
  if expression==STATE:return {'url':'https://bcpizza.hungerrush.com/Order/Menu/1','html':(F/'carryout.html').read_text(),'text':'Carryout','dialogs':[]}
  if 'fetch(url'in expression:
   self.requests+=1;return {'url':'https://bcpizza.hungerrush.com/order/items/1?Name=Beverages','requested_url':'https://bcpizza.hungerrush.com/order/items/1?Name=Beverages','status':503,'content_type':'text/html','body':'Synthetic source error','started_at':'2026-11-17T12:00:00Z','finished_at':'2026-11-17T12:00:01Z'}
  raise AssertionError(expression[:100])
class BrowserTests(unittest.TestCase):
 def test_multistore_root_is_explicit_gate(self):
  d=json.loads((F.parent/'hungerrush-multistore-v1/entry.json').read_text())
  class GateClient:
   def evaluate(self,*a,**kw):return d
   def click(self,*a):raise AssertionError('Store root must not pick an implicit branch')
  b=HungerRushBrowser(GateClient(),'synthetic',lambda *a:None,Pacing({'request':0}))
  with self.assertRaises(HungerRushError)as e:b.prepare()
  self.assertEqual(e.exception.code,'store_selection_required')
 def test_rejected_body_saved_and_source_get_budget_enforced(self):
  c=ReadClient();saved=[];b=HungerRushBrowser(c,'synthetic',lambda label,v:saved.append(label)or{'synthetic':True},Pacing({'request':0}));b.identity=parse_shell((F/'carryout.html').read_text(),'https://bcpizza.hungerrush.com/Order/Menu/1')['identity'];b.get_limit=1
  with self.assertRaises(HungerRushError)as error:b.get('https://bcpizza.hungerrush.com/order/items/1?Name=Beverages','category')
  self.assertEqual(error.exception.status,503);self.assertEqual(saved[-1],'category-response');self.assertEqual(c.requests,1)
  with self.assertRaises(HungerRushError)as error:b.get('https://bcpizza.hungerrush.com/order/items/1?Name=Beverages','category')
  self.assertEqual(error.exception.code,'source_get_budget_exhausted');self.assertEqual(c.requests,1)

 def test_ambiguous_action_verified_by_reads_without_click_retry(self):
  c=AmbiguousClient();saved=[];b=HungerRushBrowser(c,'synthetic',lambda label,v:saved.append(label)or{'synthetic':True},Pacing({'request':0}))
  proof=b.prepare();self.assertEqual(len(c.clicked),1);self.assertEqual(proof['identity']['store_id'],'100666');self.assertIn('native-action-diagnostic',saved);self.assertIn('native-read-diagnostic',saved)

 def test_native_label_and_transitional_shell_readiness(self):
  c=Client();saved=[];b=HungerRushBrowser(c,'synthetic',lambda label,v:saved.append(label)or{'synthetic':True},Pacing({'request':0}))
  proof=b.prepare();self.assertEqual(c.clicked,['label[for="carryout"]']);self.assertEqual(proof['identity']['store_id'],'100666');self.assertEqual(len(proof['identity']['bundle_sha256']),64);self.assertFalse(proof['context']['orderable_verified']);self.assertIn('source-bundle',saved)
if __name__=='__main__':unittest.main()
