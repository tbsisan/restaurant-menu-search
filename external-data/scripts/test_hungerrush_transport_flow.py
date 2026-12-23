"""Entire real worker/browser/parser/storage flow over a synthetic transport.

Original saved response bodies/native snapshots remain unchanged. Only the test
transport's request URLs and clock windows are synthetic, labelled explicitly;
these tests never establish live acquisition or renew original source freshness.
"""
from copy import deepcopy
import hashlib,json,re
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import requests
from bs4 import BeautifulSoup
from hungerrush_browser import STATE
from hungerrush_data import parse_shell
from hungerrush_contract import HungerRushError
from hungerrush_capture_storage import now,validate_publication
from scrape_hungerrush_menu import parser,scrape
F=Path(__file__).with_name('fixtures');V=F/'hungerrush-v1';N=F/'hungerrush-native-v2'
def retained(name):return json.loads((N/name).read_text())['data']
def native(html,url):
 s=BeautifulSoup(html,'html.parser')
 return {'url':url,'observed_at':now(),'html':html,'text':s.get_text(' ',strip=True),'dialogs':[{'text':e.get_text(' ',strip=True)}for e in s.select('[role=dialog]')if 'display: none'not in e.get('style','')], 'item_dialog':bool(s.select_one('input[name=prefix]'))}
class ReplayTransport:
 proxy={'host':'synthetic','port':80,'username':'synthetic','password':'synthetic'};user_id='synthetic-offline-flow';route_verified=True
 def __init__(self,ready_native='step3d-failed-native.json',ambiguous=True):
  self.mode='entry';self.ambiguous=ambiguous;self.read_count=0;self.clicks=[];self.source_reads=[];self.ready_native=ready_native
 def open_tab(self,*args):self.egress_evidence={'verified':True,'verified_at':now(),'browser_sha256':'a'*64,'direct_sha256':'b'*64};return 'synthetic-tab'
 def close_tab(self,*a,**kw):self.tab_closed=True
 def close_session(self,**kw):self.session_closed=True
 def screenshot(self,*a):return (N/'water-options.png').read_bytes()
 def state(self):
  if self.mode=='entry':return retained('step3d-initial-native.json')
  if self.mode=='loading':
   self.read_count+=1
   if self.read_count==1 and self.ambiguous:
    r=requests.Response();r.status_code=502;raise requests.HTTPError(response=r)
   if self.read_count<=2:
    # Reproduce the incomplete shell observed before the source bundle mounted.
    d=deepcopy(retained(self.ready_native));s=BeautifulSoup(d['html'],'html.parser')
    for e in s.select('script[src]'):
     if '/bundles/jsapplibs'in e.get('src',''):e.decompose()
    d['html']=str(s);return d
   if self.ready_native=='step3c-failed-native.json'and self.read_count>3:return retained('step3d-failed-native.json')
   return retained(self.ready_native)
  if self.mode=='menu':return retained('step3d-failed-native.json')
  if self.mode=='category':return native((N/'beverages-category.html').read_text(),'https://bcpizza.hungerrush.com/Order/Menu/1#beverages')
  if self.mode=='confirmation':return native((N/'create-your-own-default.html').read_text(),'https://bcpizza.hungerrush.com/Order/Menu/1#beverages')
  return native((N/'water-options.html').read_text(),'https://bcpizza.hungerrush.com/Order/Menu/1#beverages')
 def evaluate(self,tab,expression,**kw):
  if expression==STATE:
   d=deepcopy(self.state());d.setdefault('item_dialog',False);return d
  if 'fetch(url'in expression:
   # The actual adapter's serialized fetch URL is the last JSON string argument.
   match=re.search(r'\}\)\(("(?:[^"\\]|\\.)*")',expression);assert match,expression[:80]
   url=json.loads(match.group(1));self.source_reads.append(url)
   if '/bundles/jsapplibs'in url:self.mode='menu';p=json.loads((F/'hungerrush-live-source-v3/source-bundle.json').read_text())
   elif '/order/items/'in url:p=json.loads((F/'hungerrush-live-source-v3/beverages-source.json').read_text())
   else:p=json.loads((V/'water-source.json').read_text())
   p['fixture_original_window']={k:p[k]for k in ('started_at','finished_at')};p['fixture_original_request']=p['requested_url'];p['synthetic_transport']=True
   p.update(url=url,requested_url=url,started_at=now(),finished_at=now());return p
  if expression.startswith('((selectors)=>selectors.find'):
   selectors=json.loads(expression[expression.rfind(')([')+2:-1]);self.asserted_category_selectors=selectors
   assert selectors[0].startswith('a.menugroup[data-item-id=')
   assert BeautifulSoup(self.state()['html'],'html.parser').select_one(selectors[0])is not None
   return selectors[0]
  if 'getBoundingClientRect'in expression:return {'found':True,'visible':True,'direction':'down','amount':200}
  if '!!document.querySelector'in expression:
   if '#Carryout:checked'in expression:return True
   if '#carryout'in expression:return self.mode=='entry'
   return True
  raise AssertionError(expression[:100])
 def click(self,tab,selector):
  self.clicks.append(selector)
  if selector=='label[for="carryout"]':
   self.mode='loading'
   if self.ambiguous:r=requests.Response();r.status_code=502;raise requests.HTTPError(response=r)
  elif selector.startswith('a.menugroup['):self.mode='category'
  elif 'data-item-id="i36"'in selector:self.mode='confirmation'
  elif 'Proceed'in selector:self.mode='item'
  else:raise AssertionError('Unsafe/unrecognized native action '+selector)
class TransportFlowTests(unittest.TestCase):
 def test_all_retained_snapshots_reparse_without_identity_hash_confusion(self):
  count=0
  for f in N.glob('*failed-native.json'):
   d=json.loads(f.read_text())['data']
   if f.name=='step3c-failed-native.json':
    with self.assertRaises(HungerRushError)as e:parse_shell(d['html'],d['url'])
    self.assertEqual(e.exception.code,'unsupported_source_bundle')
   else:
    s=parse_shell(d['html'],d['url']);self.assertEqual(s['identity']['site_id'],'bcpizza');self.assertEqual(s['mode_selected'],'pickup');self.assertNotIn('#',s['identity']['source_url'])
   count+=1
  self.assertEqual(count,4)
  for f in N.glob('*initial-native.json'):
   self.assertIn('/Order/OrderType',json.loads(f.read_text())['data']['url'])
 def test_entire_real_adapter_flow_all_retained_ready_states(self):
  for ready in sorted(f.name for f in N.glob('*failed-native.json')):
   with self.subTest(ready=ready),TemporaryDirectory()as d:
    p=Path(d)/'pickup/menu.json';a=parser().parse_args(['https://bcpizza.hungerrush.com/',str(p),'--category','Beverages','--item-id','i36','--detail-limit','1','--get-limit','6','--native-compare','--proxy-kind','static','--request-delay','0','0','--retry-delay','0','0'])
    c=ReplayTransport(ready);v=scrape(a,c);validate_publication(v,output=p)
    self.assertEqual(len(c.source_reads),4);self.assertEqual(len(c.clicks),4);self.assertEqual(c.clicks.count('label[for="carryout"]'),1);self.assertTrue(c.tab_closed and c.session_closed)
    self.assertEqual(v['completion']['successful_tasks'],1);self.assertTrue(v['completion']['batch_complete']);self.assertFalse(v['completion']['full_price_complete']);self.assertFalse(v['context']['orderable_verified'])
    detail=next(iter(v['units'].values()))['detail'];self.assertEqual(detail['sizes'][0]['absolute_price_cents'],100);self.assertTrue(detail['sizes'][0]['selected'])
 def test_source_only_flow_has_no_category_or_item_native_dependency(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'pickup/menu.json';a=parser().parse_args(['https://bcpizza.hungerrush.com/',str(p),'--category','Beverages','--item-id','i36','--detail-limit','1','--get-limit','6','--proxy-kind','static','--request-delay','0','0'])
   c=ReplayTransport();v=scrape(a,c);validate_publication(v,output=p)
   self.assertEqual(c.clicks,['label[for="carryout"]']);self.assertEqual(len(c.source_reads),4);self.assertEqual(v['completion']['successful_tasks'],1);self.assertFalse(v['context']['orderable_verified']);self.assertTrue(c.tab_closed and c.session_closed)
 def test_fixture_hashes(self):
  for row in json.loads((N/'provenance.json').read_text())['fixtures']:
   self.assertEqual(hashlib.sha256((N/row['fixture']).read_bytes()).hexdigest(),row['sha256'])
if __name__=='__main__':unittest.main()
