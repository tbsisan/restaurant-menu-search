from copy import deepcopy
import json
import unittest

from appfront_contract import AppFrontError
from appfront_data import (decode_source, parse_catalog, parse_detail, parse_directory,
                           page_context, price, excluded, reconcile_native)
from test_appfront_contract import FIXTURES, context


def load(name): return json.loads((FIXTURES / (name + '.json')).read_text())
def body(name): return load(name)['body']


class DataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.catalog = parse_catalog(body('catalog'), context())

    def test_directory(self):
        d = parse_directory(body('shared-data'), source_url=context()['source_origin'], branch_id=context()['branch_id'],
                            expected_name='Riverview', expected_address='17800 Fort St. Riverview, MI 48193')
        self.assertEqual(d['pos_inner_menu_id'], context()['pos_inner_menu_id'])
        with self.assertRaisesRegex(AppFrontError, 'branch_identity_mismatch'):
            parse_directory(body('shared-data'), source_url=context()['source_origin'], branch_id=context()['branch_id'], expected_name='wrong')

    def test_inventory_and_unexpanded_options(self):
        c = self.catalog
        self.assertEqual((len(c['products']), len(c['ordinary_item_ids']), len(c['hidden_item_ids'])), (640,47,29))
        self.assertFalse(c['coverage']['discovery_complete'])
        self.assertTrue(all(p['options_status'] == 'unexpanded' for p in c['products'].values()))
        native = load('catalog-card-reconciliation-source')
        r = reconcile_native(c, native['cards'], observed_at=native['finishedAt'], page_before=native['pageBefore'], page_after=native['pageAfter'])
        self.assertTrue(r['ordinary_matches']); self.assertEqual(r['promotion_card_count'], 8)

    def test_four_source_native_comparisons(self):
        details = []
        for name, groups, options, amount in [('toast',0,0,99), ('fries',2,6,0), ('box2',35,160,1299), ('wings',4,27,0)]:
            payload = body(name+'-source'); ident = page_context(payload)['itemData']['menuItemId']
            detail = parse_detail(payload,self.catalog,ident); details.append(detail)
            self.assertEqual(len(detail['option_groups']),groups)
            self.assertEqual(sum(len(g['options']) for g in detail['option_groups']),options)
            self.assertEqual(detail['serving_sizes'][0]['base_price']['amount_cents'],amount)
        toast, fries, box, wings = details
        self.assertTrue(toast['detail_supported']); self.assertEqual(toast['options_status'],'verified_optionless')
        self.assertEqual([o['additive_price']['amount_cents'] for o in fries['option_groups'][0]['options']],[299,499])
        self.assertTrue(fries['detail_supported']);self.assertTrue(all(g['resolved_selection_limit']['max_selected']==1 for g in fries['option_groups']))
        rib = next(g for g in box['option_groups'] if g['title']=='1st Slider Toppings - Rib-Eye Steakhouse')
        self.assertEqual([o['title'] for o in rib['options'] if o['default']],['White American Cheese','Mayo'])
        sauce = next(g for g in wings['option_groups'] if g['title']=='Choose Sauce 10PC')
        self.assertEqual(sauce['raw_limits']['maxNumOfMarkedOptions'],-1)
        self.assertFalse(wings['detail_supported'])
        self.assertIn('max. 2', (FIXTURES/'wings-10pc.txt').read_text())

    def test_offers_locks_links_and_duplicate_titles(self):
        offers = [x for x in self.catalog['offers'] if x['branch_candidate']]
        self.assertEqual(len(offers),14)
        validation=load('deal-eligibility-validation')
        visible_ids={validation['unlocked_offer']['id']} | {x['id'] for x in validation['visible_promo_code_offers']}
        visible=[x for x in offers if x['offer_id'] in visible_ids]
        self.assertEqual(len(visible),8)
        self.assertEqual(sum(x['lock']['requires_promo_code'] is True for x in visible),7)
        self.assertTrue(all(x['lock']['promo_codes'] is None for x in visible))
        unlocked=next(x for x in visible if x['lock']['is_locked'] is False)
        self.assertIn('Combo Box', unlocked['description']); self.assertIsNone(unlocked['lock']['requires_promo_code'])
        nuggets=[x for x in visible if x['title']=='Free 5 Pc. Nuggets']
        self.assertEqual(len(nuggets),2);self.assertNotEqual(nuggets[0]['offer_id'],nuggets[1]['offer_id'])
        for offer in nuggets: self.assertIn('67a670993017346b9512617a', [i for r in offer['product_links'] for i in r['item_ids']])
        self.assertEqual(self.catalog['products']['67a670993017346b9512617a']['visibility'],'hidden')

    def test_errors_and_unresolved_source_mapping(self):
        for text in ['{"id":1,"id":2}', '{bad', '{"a":NaN}']:
            with self.assertRaises(AppFrontError): decode_source(text)
        payload=page_context(body('fries-source')); payload['itemData']['orderItemComponents'][0]['componentOptions'].pop()
        with self.assertRaisesRegex(AppFrontError,'unresolved_option_join'):
            parse_detail({'result':{'pageContext':payload}}, self.catalog,payload['itemData']['menuItemId'])
        payload=page_context(body('box2-source'));g=next(x for x in payload['itemData']['orderItemComponents'] if x['parentOptionIds']);g['parentOptionIds']=['missing']
        with self.assertRaisesRegex(AppFrontError,'unresolved_conditional_parent'):
            parse_detail({'result':{'pageContext':payload}}, self.catalog,payload['itemData']['menuItemId'])
        self.assertTrue(any(x['unresolved'] for x in self.catalog['offers']))

    def test_exact_pos_exclusions_and_prices(self):
        row={'price':2,'posInnerMenuSpecificPrices':[{'posInnerMenuId':'b','price':4.99}],
             'posInnerMenuAvailability':{'type':None,'availabilityType':'EXCLUDED','posInnerMenuIds':['','b']}}
        self.assertTrue(excluded(row,'b'));self.assertFalse(excluded(row,'a'))
        self.assertEqual(price(row,'b')['amount_cents'],499);self.assertEqual(price(row,'a')['amount_cents'],200)


if __name__=='__main__': unittest.main()
