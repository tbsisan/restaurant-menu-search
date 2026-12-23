import hashlib
import json
from pathlib import Path
import unittest

from bs4 import BeautifulSoup

from fromtherestaurant_contract import FoxError, FoxTarget, detail_url, pickup_context
from fromtherestaurant_data import catalog, detail

FIXTURES = Path(__file__).with_name('fixtures') / 'fromtherestaurant-v1'
LA_CORONA = FoxTarget('https://fromtherestaurant.com/la-corona-mexican-food/menu/3956-Pelham-St/',
                     'La Corona Mexican Food', '3956 Pelham Street', 'Dearborn Heights', '48125')
EL_SABOR = FoxTarget('https://fromtherestaurant.com/el-sabor-de-mi-tierra-504/menu/8928-Vernor-Hwy/',
                   'El sabor de mi tierra 504', '8928 Vernor Highway', 'Detroit', '48209')


def source(name):
    return (FIXTURES / f'{name}.html').read_text()


class FoxDataTest(unittest.TestCase):
    def test_catalog_identity_memberships_duplicates_and_blank_template(self):
        first = catalog(source('la-corona-catalog'), LA_CORONA.url, LA_CORONA)
        second = catalog(source('el-sabor-catalog'), EL_SABOR.url, EL_SABOR)
        self.assertEqual((len(first['items']), len(first['categories'])), (67, 10))
        self.assertEqual((len(second['items']), len(second['categories'])), (50, 8))
        self.assertEqual(first['items']['3']['category_ids'], ['cat_1'])
        self.assertEqual(first['items']['3']['price_cents'], 1464)
        self.assertEqual(second['items']['6']['name'], second['items']['9']['name'])
        self.assertNotEqual(second['items']['6']['item_id'], second['items']['9']['item_id'])
        self.assertIn('Wed', first['declared_business_hours'])

    def test_required_and_paid(self):
        item = catalog(source('la-corona-catalog'), LA_CORONA.url, LA_CORONA)['items']['3']
        result = detail(source('la-corona-detail'), item['detail_url'], LA_CORONA, item)
        self.assertEqual(result['option_status'], 'verified')
        tortilla, protein = result['option_groups']
        self.assertEqual((tortilla['name'], protein['name']), ('Tortilla Choice', 'Protein Choice'))
        self.assertTrue(tortilla['required'] and protein['required'])
        self.assertEqual((tortilla['min_select'], tortilla['max_select']), (1, 1))
        self.assertEqual([(x['name'],x['price_delta_cents']) for x in tortilla['choices']],
                         [('Corn', 0), ('Flour', 125)])

    def test_optionless_and_failed_documents(self):
        item = catalog(source('el-sabor-catalog'), EL_SABOR.url, EL_SABOR)['items']['1']
        result = detail(source('el-sabor-detail'), item['detail_url'], EL_SABOR, item)
        self.assertEqual(result['option_groups'], [])
        self.assertEqual(result['option_status'], 'verified')
        with self.assertRaisesRegex(FoxError, 'sign_in_required'):
            detail('<title>Sign In</title>', item['detail_url'], EL_SABOR, item)
        with self.assertRaisesRegex(FoxError, 'unavailable_document'):
            detail('<title>Item unavailable</title>', item['detail_url'], EL_SABOR, item)
        with self.assertRaisesRegex(FoxError, 'document_scope_mismatch'):
            detail(source('el-sabor-detail'), item['detail_url'].replace('iid=1','iid=3'), EL_SABOR, item)
        with self.assertRaisesRegex(FoxError, 'item_document_mismatch'):
            markup = source('el-sabor-detail').replace('iid=1','iid=3')
            detail(markup, item['detail_url'], EL_SABOR, item)

    def test_wrong_location_and_conflicting_duplicate(self):
        with self.assertRaisesRegex(FoxError, 'restaurant_identity_mismatch'):
            catalog(source('el-sabor-catalog'), LA_CORONA.url, LA_CORONA)
        page = BeautifulSoup(source('la-corona-catalog'),'html.parser')
        marker = page.select('input[name="iid"][value="3"]')[1]
        marker.find_parent('form').select_one('h4 .price').string = '$88.88'
        with self.assertRaisesRegex(FoxError, 'conflicting_catalog_item'):
            catalog(str(page), LA_CORONA.url, LA_CORONA)

    def test_read_only_scope_and_pickup(self):
        with self.assertRaisesRegex(FoxError, 'detail_location_mismatch'):
            detail_url(LA_CORONA.url, '/el-sabor-de-mi-tierra-504/item/8928-Vernor-Hwy/', '3', 'GET')
        with self.assertRaisesRegex(FoxError, 'unsupported_item_action'):
            detail_url(LA_CORONA.url, '/la-corona-mexican-food/item/3956-Pelham-St/', '3', 'POST')
        with self.assertRaisesRegex(FoxError, 'unsupported_fulfillment'):
            pickup_context(mode='delivery',timing='asap',evidence='prompt')
        with self.assertRaisesRegex(FoxError, 'pickup_time_unverified'):
            pickup_context(mode='pickup',timing='scheduled',evidence='prompt',accepted_at='2026-11-19T15:00')
        self.assertEqual(pickup_context(mode='pickup',timing='scheduled',evidence='prompt',
            accepted_at='2026-11-19T15:00-05:00',requested='2026-11-19T20:00+00:00')['timing'], 'scheduled')

    def test_verified_size_delta_and_second_merchant_group(self):
        cases = [(LA_CORONA, 'la-corona', '46', ['Soda Choice','Size']),
                 (EL_SABOR, 'el-sabor', '16', ['Protein Choice']),
                 (EL_SABOR, 'el-sabor', '14', [])]
        for target, slug, key, groups in cases:
            with self.subTest(item=key):
                row = catalog(source(slug+'-catalog'), target.url, target)['items'][key]
                parsed = detail(source('coverage-'+key), row['detail_url'], target, row)
                self.assertEqual([g['name'] for g in parsed['option_groups']],groups)
                self.assertEqual(parsed['option_status'],'verified')
                if key == '46':
                    self.assertEqual([(x['name'],x['price_delta_cents'])
                                      for x in parsed['option_groups'][1]['choices']],
                                     [('Medium',0),('Large',78)])

    def test_fixture_hashes(self):
        manifest = json.loads((FIXTURES/'manifest.json').read_text())
        for file,source in manifest['sources'].items():
            self.assertEqual(hashlib.sha256((FIXTURES/file).read_bytes()).hexdigest(),source['sha256'])
