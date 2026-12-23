from pathlib import Path
import hashlib,json,unittest
from hungerrush_data import parse_shell,parse_category,parse_detail
from hungerrush_harvest_targets import discover_targets
F=Path(__file__).with_name('fixtures')/'hungerrush-sammy-v1'
class SammyTests(unittest.TestCase):
 def test_independent_store_styles_and_native_source_base_prices(self):
  proof=json.loads((F/'setup.json').read_text());setup=parse_shell(proof['native']['html'],proof['native']['url']);identity=setup['identity'];self.assertEqual((identity['site_id'],identity['business_id'],identity['store_id']),('sammyspizza','7','198010'));self.assertEqual(proof['context']['source_order_type'],'Web Pickup');self.assertFalse(proof['context']['orderable_verified'])
  packet=json.loads((F/'category.json').read_text());cat=parse_category(packet,identity,packet['requested_url']);self.assertEqual(len(cat['items']),21);item=next(i for i in cat['items']if i['item_id']=='i3');detail=parse_detail(json.loads((F/'detail.json').read_text()),identity,item)
  self.assertEqual(len(detail['sizes']),10);self.assertEqual(len(detail['modifiers']),42);self.assertEqual([r['absolute_price_cents']for r in detail['sizes']],[799,999,1199,799,1199,1899,3599,1199,1099,1298]);self.assertFalse(any(r['selected']for r in detail['sizes']));self.assertFalse(detail['show_modifier_prices']);self.assertTrue(all(m['additive_price_cents']is None for m in detail['modifiers']))
  for row in json.loads((F/'provenance.json').read_text())['fixtures']:self.assertEqual(hashlib.sha256((F/row['fixture']).read_bytes()).hexdigest(),row['sha256'])
 def test_verified_supplement_exposes_store_url_without_root_alias(self):
  root=Path(__file__).resolve().parents[2];targets=discover_targets([root/'external-data/menu-scraping/provider-discovery-state.jsonl',root/'external-data/menu-scraping/hungerrush-target-supplements.json']);sammy=[t for t in targets if 'sammyspizza'in t.ordering_url];self.assertEqual(len(sammy),1);self.assertTrue(sammy[0].ordering_url.endswith('/Order/Menu/7'));self.assertEqual(sammy[0].expected_store_id,'198010')
if __name__=='__main__':unittest.main()
