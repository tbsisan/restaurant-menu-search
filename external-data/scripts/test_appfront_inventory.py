from copy import deepcopy
import unittest
from appfront_data import parse_catalog
from appfront_inventory import evaluate_inventory,bind_native,hours_match
from test_appfront_data import body,load
from test_appfront_contract import context


class InventoryTests(unittest.TestCase):
    def setUp(self):self.catalog=parse_catalog(body('catalog'),context())

    def test_source_id_listing_and_ordinary_gate(self):
        evaluation=evaluate_inventory(self.catalog,body('availability'),observed_at='2026-11-17T13:46:03.244Z')
        self.assertEqual((len(evaluation['ordinary_item_ids']),len(evaluation['hidden_item_ids'])),(47,29))
        self.assertEqual(evaluation['time_basis'],'actual_observation_time')
        actual={o['offer_id']for o in evaluation['offers']if o['predicted_listed']}
        fixture=load('deal-eligibility-validation');expected={fixture['unlocked_offer']['id']}|{o['id']for o in fixture['visible_promo_code_offers']}
        self.assertEqual(actual,expected)
        native=load('catalog-card-reconciliation-source')['cards']
        incomplete=bind_native(self.catalog,evaluation,native,context_verified=True)
        self.assertFalse(incomplete['discovery_complete'])
        complete=bind_native(self.catalog,evaluation,native,context_verified=True,traversal_complete=True)
        self.assertTrue(complete['discovery_complete']);self.assertTrue(complete['promotional_listing_validated'])
        self.assertTrue(complete['promotional_inventory_validated']);self.assertFalse(complete['redemption_pricing_supported'])

    def test_positive_temporary_unavailability_and_platform_unknown(self):
        import json
        availability=json.loads(body('availability'));branch=next(v for v in availability if v['branchId']==context()['branch_id'])
        item=self.catalog['products']['6a1dc06b32164f5080ee8214'];branch['temporarilyUnavailablePosItems']=[item['serving_sizes'][0]['pos_item_id']]
        evaluation=evaluate_inventory(self.catalog,availability,observed_at='2026-11-17T13:46:03Z')
        self.assertNotIn(item['item_id'],evaluation['ordinary_item_ids'])
        self.catalog['categories'][0]['unavailableForPlatforms']=['mystery']
        # Restrictions on an irrelevant branch category do not affect this scope.
        relevant=next(c for c in self.catalog['categories']if c['id']==item['category_id']);relevant['unavailableForPlatforms']=['mystery']
        evaluation=evaluate_inventory(self.catalog,availability,observed_at='2026-11-17T13:46:03Z')
        self.assertTrue(evaluation['ordinary_unresolved'])

    def test_hours_and_requested_time_distinct(self):
        c=context();rules=[{'day':2,'openHour':'10:00','closeHour':'11:00','relevantBranchesIds':[c['branch_id']],'relevantDateRanges':[]}]
        self.assertTrue(hours_match(rules,c,'2026-11-17T10:30:00-05:00')[0])
        self.assertFalse(hours_match(rules,c,'2026-11-17T11:00:00-05:00')[0])
        rules[0]['overnight']=True
        self.assertIn('unsupported_overnight_hours',hours_match(rules,c,'2026-11-17T10:30:00-05:00')[1])
        self.catalog['context']['schedule']={'kind':'scheduled','requested_for':'2026-11-17T10:30:00-05:00'}
        evaluation=evaluate_inventory(self.catalog,body('availability'),observed_at='2026-11-17T13:46:03Z')
        self.assertEqual(evaluation['time_basis'],'actual_observation_time')
        self.catalog['inventory_time_rules']['filter_by_selected_pickup_time']=True
        evaluation=evaluate_inventory(self.catalog,body('availability'),observed_at='2026-11-17T13:46:03Z')
        self.assertEqual(evaluation['time_basis'],'requested_pickup_time')


if __name__=='__main__':unittest.main()
