import gzip
import json
import unittest
from pathlib import Path

from mealkeyway_contract import MealKeywayError
from mealkeyway_menu_data import parse_menu, parse_popularity

FIXTURES = Path(__file__).parent / 'fixtures' / 'mealkeyway-v1'


def fixture(kind):
    return json.loads(gzip.decompress((FIXTURES / f'ming-sun-{kind}.json.gz').read_bytes()))


class MealKeywayMenuTests(unittest.TestCase):
    def test_native_parity(self):
        source = fixture('menu')
        menu = parse_menu(source)
        self.assertEqual((len(menu['categories']), len(menu['items']), len(menu['catalog_item_ids'])), (16, 255, 200))
        orange = next(row for row in menu['items'].values() if row['name'] == '(L)Orange Chicken')
        combo, category = orange['memberships'][0]['groups']
        self.assertEqual([combo['name'], category['name']], ['Choose Rice', 'Option'])
        self.assertEqual([row['additive_price_cents'] for row in combo['choices']], [0, 250, 300, 300])
        self.assertEqual([row['additive_price_cents'] for row in category['choices']], [0, 0, 250, 300, 300])
        self.assertTrue(all(menu['items'][row['item_id']]['hidden'] for row in combo['choices']))
        soup = next(row for row in menu['items'].values() if row['name'] == 'Wonton Soup')
        self.assertIsNone(soup['base_price_cents'])
        self.assertEqual([(size['name'], size['price_cents']) for size in soup['absolute_size_prices']],
                         [('Small', 510), ('Large', 900)])
        self.assertEqual(len(parse_popularity(fixture('popularity'), menu)), 17)

    def test_bad_source(self):
        with self.assertRaisesRegex(MealKeywayError, 'unsupported_menu_schema'):
            parse_menu({'successful': False})
        source = fixture('menu')
        source['menuCategories'][0]['saleItems'][0]['comboSections'][0]['comboSectionSaleItems'][0]['saleItemId'] = 900000
        with self.assertRaisesRegex(MealKeywayError, 'broken'):
            parse_menu(source)

    def test_conflicting_item(self):
        source = fixture('menu')
        item = source['menuCategories'][0]['saleItems'][0]
        source['menuCategories'][1]['saleItems'].append({**item, 'basePrice': 99})
        with self.assertRaisesRegex(MealKeywayError, 'conflicting'):
            parse_menu(source)

    def test_mandarin_native_rules(self):
        source = json.loads(gzip.decompress((FIXTURES / 'mandarin-kitchen-menu.json.gz').read_bytes()))
        native = json.loads((FIXTURES / 'mandarin-kitchen-native.json').read_text())
        menu = parse_menu(source)
        combo = menu['items']['1892']['memberships'][0]
        group = combo['groups'][0]
        self.assertEqual((group['min'], group['max']), (2, 2))
        self.assertTrue(combo['options_complete'])
        self.assertEqual({v['additive_price_cents'] for v in group['choices']}, {0})
        self.assertIn('Add 1 to cart\n$15.25', native['combo-selected'][0])
        pepper = menu['items']['1840']['memberships'][0]
        group = pepper['groups'][0]
        self.assertEqual((group['source_max'], group['max']), (0, None))
        self.assertEqual(group['choices'][0]['additive_price_cents'], 100)
        self.assertIn('Add 1 to cart\n$10.85', native['pepper-selected'][0])
        self.assertFalse(pepper['options_complete'])
