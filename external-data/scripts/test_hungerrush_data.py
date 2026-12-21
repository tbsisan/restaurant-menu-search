from copy import deepcopy
import json
from pathlib import Path
import unittest
from hungerrush_data import *
F=Path(__file__).with_name('fixtures')/'hungerrush-v1'
def packet(n):return json.loads((F/(n+'.json')).read_text())
def setup():return parse_shell((F/'carryout.html').read_text(),'https://bcpizza.hungerrush.com/Order/Menu/1')
def item(n,ident):return next(x for x in parse_category(packet(n+'-source'),setup()['identity'],n)['items']if x['item_id']==ident)
class DataTests(unittest.TestCase):
 def test_shell_endpoint_names_and_identity(self):
  s=setup();self.assertEqual(parse_shell((F/'carryout.html').read_text(),'https://bcpizza.hungerrush.com/Order/Menu/1#groups')['identity'],s['identity']);self.assertEqual(s['identity']['store_id'],'100666');self.assertEqual(s['identity']['business_id'],'1')
  self.assertTrue(any(x['label']=='Calzone'and x['url'].endswith('Name=Palzone')for x in s['categories']))
  self.assertTrue(any('Name=Wings%20/%20Pizza%20Rolls'in x['url']for x in s['categories']));self.assertEqual(len(s['excluded_navigation']),2);self.assertFalse(s['orderable_verified'])
 def test_observed_sammy_pickup_alias_keeps_native_store_identity(self):
  d=json.loads((F.parent/'hungerrush-multistore-v1/store7-shell.json').read_text());s=parse_shell(d['html'],d['url'])
  self.assertEqual(s['mode_selected'],'pickup');self.assertEqual(s['source_order_type'],'Web Pickup');self.assertEqual(s['identity']['business_id'],'7');self.assertEqual(s['identity']['store_id'],'198010');self.assertNotEqual(s['identity']['business_id'],s['identity']['store_id'])
 def test_category_counts_placeholders(self):
  for n,c in [('pizza',7),('beverages',9),('salads',6)]:self.assertEqual(len(parse_category(packet(n+'-source'),setup()['identity'],n)['items']),c)
  root=parse_category(packet('items-initial'),setup()['identity'],'root');self.assertEqual(root['items'],[]);self.assertEqual(len(root['placeholders']),11)
 def test_native_prices_defaults_and_controls(self):
  for n,cat,ident,count,prices,native in [('create-your-own','pizza','i1',43,[552,879,1087,1303,1087,1660,2743],'pizza-options-personal'),('water','beverages','i36',0,[100],'water-options'),('tossed-salad','salads','i25',28,[699,899],'tossed-salad-options')]:
   x=parse_detail(packet(n+'-source'),setup()['identity'],item(cat,ident));self.assertEqual([r['absolute_price_cents']for r in x['sizes']],prices);self.assertEqual(len(x['modifiers']),count)
   text=' '.join(' '.join(d['text']for d in packet(native)['dialogs']).split()).casefold()
   self.assertTrue(all(r['label'].casefold()in text for r in x['sizes']))
   self.assertTrue(all(r['additive_price_cents']is None for r in x['modifiers']));self.assertFalse(x['coverage']['numeric_additive_charges'])
   self.assertEqual(x['coverage']['observed_controls'],True)
   if ident=='i36':self.assertTrue(x['sizes'][0]['selected'])
   if ident=='i25':self.assertEqual([p['id']for p in x['preferences']],['i25_pref_gp0','i25_pref_p0']);self.assertTrue(all(any(c['value']=='None'and c['selected']for c in p['choices'])for p in x['preferences']))
   if ident=='i1':self.assertTrue(any(c['value']=='0'and c['label']=='Lite'for m in x['modifiers']for c in m['quantity_choices']))
 def test_rejected_responses(self):
  p=packet('water-source');i=item('beverages','i36');ident=setup()['identity']
  for field,value in [('status',500),('content_type','text/html'),('body','broken')]:
   q=deepcopy(p);q[field]=value
   with self.assertRaises(HungerRushError):parse_detail(q,ident,i)
  for patch in [{'Success':False},{'htmlType':2},{'html':''},{'html':json.loads(p['body'])['html'].replace('value="i36"','value="i99"',1)}]:
   q=deepcopy(p);d=json.loads(q['body']);d.update(patch);q['body']=json.dumps(d)
   with self.assertRaises(HungerRushError):parse_detail(q,ident,i)
 def test_broken_refs_unknown_controls(self):
  p=packet('create-your-own-source');i=item('pizza','i1');d=json.loads(p['body']);d['html']=d['html'].replace('data-nomods="i1_mod_m16"','data-nomods="i1_mod_missing"');p['body']=json.dumps(d)
  with self.assertRaises(HungerRushError):parse_detail(p,setup()['identity'],i)
  p=packet('water-source');d=json.loads(p['body']);d['html']+='<input type="range" id="unknown">';p['body']=json.dumps(d)
  self.assertFalse(parse_detail(p,setup()['identity'],item('beverages','i36'))['coverage']['observed_controls'])

 def test_lossless_option_groups_table_compaction_and_backward_compat(self):
  from hungerrush_capture_storage import (
   TABLE_KEY,VERSION_KEY,STORAGE_VERSION,REF_PREFIX,
   compact_hungerrush_document,expand_hungerrush_document,
  )
  sh=setup()
  units={}
  for cat,pkt_name,base_id in [('pizza','create-your-own-source','i1'),('salads','tossed-salad-source','i25'),('beverages','water-source','i36')]:
   cat_pkt=packet(cat+'-source')
   rows=parse_category(cat_pkt,sh['identity'],cat_pkt['requested_url'])['items']
   tmpl=packet(pkt_name)
   for row in rows:
    pkt=deepcopy(tmpl);body=json.loads(pkt['body'])
    body['html']=body['html'].replace(base_id,row['item_id']);body['title']='Customize '+row['name']
    pkt['body']=json.dumps(body);pkt['url']=pkt['requested_url']=f"https://bcpizza.hungerrush.com/Order/Item?Id=1&ItemId={row['item_id']}"
    units[row['item_id']]={'detail':parse_detail(pkt,sh['identity'],row)}
  raw_doc={'schema_version':1,'platform':'hungerrush','units':units}
  compacted=compact_hungerrush_document(raw_doc)
  self.assertEqual(compacted[VERSION_KEY],STORAGE_VERSION)
  self.assertTrue(all(k.startswith(REF_PREFIX)for k in compacted[TABLE_KEY]))
  # Lossless bit-for-bit roundtrip & idempotency.
  self.assertEqual(expand_hungerrush_document(compacted),raw_doc)
  self.assertEqual(compact_hungerrush_document(compacted),compacted)
  # Legacy non-deduped doc passes through expand unchanged.
  self.assertEqual(expand_hungerrush_document(raw_doc),raw_doc)
  # Measure real size reduction (>90% across 22-item pizza/salad/beverage menu).
  raw_size=len(json.dumps(raw_doc,indent=2).encode())
  comp_size=len(json.dumps(compacted,indent=2).encode())
  self.assertLess(comp_size,raw_size*0.15)
  # Dangling reference raises HungerRushError.
  broken=deepcopy(compacted)
  first_key=next(iter(broken['units']))
  broken['units'][first_key]['detail']['sizes']='og_deadbeef00'
  with self.assertRaises(HungerRushError)as err:
   expand_hungerrush_document(broken)
  self.assertEqual(err.exception.code,'missing_option_group_ref')
if __name__=='__main__':unittest.main()
