from copy import deepcopy
import json
from pathlib import Path
import unittest
from cashapp_data import extract_catalog
from cashapp_browser import selection_from_state
from cashapp_contract import fulfillment,completion

FIXTURES=Path(__file__).with_name('fixtures')/'cashapp'


class CashAppCoverageTests(unittest.TestCase):
    def test_observed_amo_empty_source_and_native_agree_without_absence(self):
        packet=json.loads((FIXTURES/'amo-catalog.json').read_text());native=json.loads((FIXTURES/'amo-native-empty.json').read_text())
        result=extract_catalog(packet['body']);self.assertEqual(result['counts']['items'],0)
        self.assertIn('No order items available',native['text']);self.assertTrue(result['terminal'])
        summary=completion(terminal=True,graph_valid=True,nonempty=False,fulfillment_verified=False,latest_attempt_valid=True)
        self.assertFalse(summary['complete']);self.assertFalse(summary['absence_supported'])
    def test_observed_single_mode_native_confirmation_is_closed_preview(self):
        native=json.loads((FIXTURES/'amo-native-pickup.json').read_text())
        location=json.loads(json.loads((FIXTURES/'amo-locations.json').read_text())['body'])['nearby_locations']['local_locations'][0]
        result=selection_from_state(native['settings'],native['after'])
        self.assertEqual(result,native);self.assertEqual(result['pickup_basis'],'confirmed_native_single_mode')
        self.assertTrue(result['pickup_selected']);self.assertFalse(fulfillment(location,result,observed_at=result['observed_at'])['accepted'])
        self.assertFalse(location['pickup_fulfillment_scheduling_enabled'])
        self.assertEqual(location['available_fulfillment_types'],['LOCAL_FULFILLMENT_TYPE_PICKUP'])
    def test_synthetic_implicit_mode_requires_source_single_mode_corroboration(self):
        native=json.loads((FIXTURES/'amo-native-pickup.json').read_text())
        location=json.loads(json.loads((FIXTURES/'amo-locations.json').read_text())['body'])['nearby_locations']['local_locations'][0]
        after={**native['after'],'bar':'Pickup in 30 minutes','bar_label':'Pickup in 30 minutes','observed_at':'2026-11-17T16:00:00Z'}
        result=selection_from_state(native['settings'],after)
        location['estimated_pickup_wait_time']['earliest_within_hours']=location['estimated_pickup_wait_time']['earliest']
        self.assertTrue(fulfillment(location,result,observed_at=after['observed_at'])['accepted'])
        location['available_fulfillment_types'].append('LOCAL_FULFILLMENT_TYPE_DELIVERY')
        self.assertFalse(fulfillment(location,result,observed_at=after['observed_at'])['accepted'])
    def test_unobserved_hours_combos_discounts_stay_unknown(self):
        source=json.loads(json.loads((FIXTURES/'catalog-no-cookies.json').read_text())['body'])
        item=next(e['food_item'] for e in source['catalog']['entries'].values() if 'food_item' in e)
        item['catalog_hours']={'state':'SYNTHETIC_TIMED_HOURS','raw_windows':[1]}
        item['combo_slots']=[{'synthetic':True}];item['detail']['discount_tokens']=['synthetic']
        result=extract_catalog(source)
        self.assertIn('unverified_catalog_hours',result['warnings']);self.assertIn('unsupported_combo_slots',result['warnings']);self.assertIn('unsupported_discount_semantics',result['warnings'])


if __name__=='__main__':unittest.main()
