import copy
import gzip
import json
from pathlib import Path
import unittest

from heartland_browser import pickup_context, verify_sample_detail
from heartland_menu_data import HeartlandError, parse_setup, select_group, sold_out_ingredient_ids, stock_rows, storefront

FIXTURES = Path(__file__).with_name('fixtures') / 'heartland-v1'


class HeartlandMenuTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with gzip.open(FIXTURES / 'wallys-setup.json.gz', 'rt') as file:
            cls.setup = json.load(file)
        cls.native = json.loads((FIXTURES / 'wallys-native.json').read_text())

    def test_native_group_and_prices(self):
        source = parse_setup(self.setup)
        group_id = select_group(source['groups'], self.native['category_names'])
        self.assertEqual(group_id, '121997')
        ids = {item for c in source['groups'][group_id]['categories'] for item in c['item_ids']}
        self.assertEqual(len(ids), 148)
        self.assertIn('7564912', ids)
        item = source['items']['7564912']
        self.assertEqual([x['absolute_price_cents'] for x in item['sizes']], [1249, 1499])
        choices = {option['name']: option['price_delta_cents'] for g in item['option_groups'] for option in g['choices']}
        self.assertEqual(choices['Cajun'], 50)
        self.assertEqual(choices['No Side!'], -94)
        self.assertTrue(any(g['source_max_choices'] == 0 and g['max_choices'] is None
                            for g in item['option_groups']))

    def test_reject_ambiguous_group(self):
        groups = parse_setup(self.setup)['groups']
        groups['collision'] = groups['121997']
        with self.assertRaisesRegex(HeartlandError, 'served_menu_unverified'):
            select_group(groups, self.native['category_names'])

    def test_reject_missing_and_malformed_records(self):
        source = copy.deepcopy(self.setup)
        source['setup']['setupMenuItems'].pop('7564912')
        parsed = parse_setup(source)
        self.assertIn('7564912', {item for category in parsed['groups']['121997']['categories']
                                  for item in category['unresolved_item_ids']})
        source = copy.deepcopy(self.setup)
        source['setup']['setupSizes'].pop('356989')
        with self.assertRaisesRegex(HeartlandError, 'broken_setup_reference'):
            parse_setup(source)
        source = copy.deepcopy(self.setup)
        source['setup']['setupSizes'] = []
        with self.assertRaisesRegex(HeartlandError, 'unsupported_setup_schema'):
            parse_setup(source)

    def test_stock_roles_stay_separate(self):
        stock = stock_rows(json.loads((FIXTURES / 'wallys-stock.json').read_text()))
        self.assertEqual(len(stock), 6)
        self.assertEqual(stock[0], {'source_type': 1, 'source_id': '4174905', 'reported_count': 0})
        self.assertNotIn('available', stock[0])

    def test_native_stock_ambiguity_does_not_hide_reported_choice(self):
        evidence = self.native['stock_example']
        stock = stock_rows(json.loads((FIXTURES / 'wallys-stock.json').read_text()))
        sold_out = sold_out_ingredient_ids(stock)
        self.assertEqual(sold_out, {evidence['ingredient_id']})
        item = parse_setup(self.setup)['items'][evidence['item_id']]
        verify_sample_detail(item, {'price':'$6.99'}, evidence['native_detail'], sold_out=sold_out)
        with self.assertRaisesRegex(HeartlandError, 'native choice stock differs'):
            verify_sample_detail(item, {'price':'$6.99'}, evidence['native_detail'].replace('Out of stock','+$1.49'),
                                 sold_out=sold_out)

    def test_storefront_scope(self):
        self.assertEqual(storefront(self.native['url'])['subdomain'], 'wallyswayne')
        for url in ('https://online.hrpos.heartland.us/initial_data', 'https://abc.hrpos.heartland.us.test/menu',
                    'https://abc.hrpos.heartland.us/menu/other', 'https://user@abc.hrpos.heartland.us/menu'):
            with self.assertRaisesRegex(HeartlandError, 'unsupported_storefront'):
                storefront(url)

    def test_pickup_proof_and_detail(self):
        state = {'start': False, 'mode': '1', 'when': 'Today at 11:00 AM',
                 'observed_at': '2026-11-19T14:00:00Z', 'timezone': 'America/Detroit'}
        context = pickup_context(state, '2026-11-19T16:00:00Z', 'America/Detroit')
        self.assertEqual(context['accepted_at'], '2026-11-19T11:00:00-05:00')
        with self.assertRaisesRegex(HeartlandError, 'pickup_time_mismatch'):
            pickup_context(state, 'asap', 'America/Detroit')
        graph = parse_setup(self.setup)
        verify_sample_detail(graph['items']['7564912'], {'price':'$12.49'},
                             self.native['catfish']['catfish'])


if __name__ == '__main__':
    unittest.main()
