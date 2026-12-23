import json
from pathlib import Path
import unittest
from hungerrush_contract import *
F=Path(__file__).with_name('fixtures')/'hungerrush-v1'
class ContractTests(unittest.TestCase):
 def test_fixture_hashes(self):
  import hashlib
  for r in json.loads((F/'provenance.json').read_text())['files']:
   self.assertEqual(hashlib.sha256((F/r['fixture']).read_bytes()).hexdigest(),r['sha256'])
 def test_url_and_capability_rejection(self):
  for url in ['https://example.com','https://bcpizza.hungerrush.com.evil/','https://bcpizza.hungerrush.com/Order/AddItem']:
   with self.assertRaises(HungerRushError):canonical_url(url)
  for kwargs in [{'mode':'delivery'},{'capability':'full_price'},{'source_schema':'unknown'}]:
   with self.assertRaises(HungerRushError):require_supported(**kwargs)
 def test_partial_never_full_price(self):
  x=completion_summary(catalog_complete=True,inventory_keys=['a'],successful_keys=['a'],latest_attempt_valid=True,context_verified=False,selected_keys=['a'])
  self.assertTrue(x['scoped_partial_complete']);self.assertFalse(x['full_price_complete']);self.assertFalse(x['orderable_verified'])
  x=completion_summary(catalog_complete=True,inventory_keys=['a'],successful_keys=['a'],latest_attempt_valid=False,context_verified=True)
  self.assertFalse(x['complete'])
if __name__=='__main__':unittest.main()
