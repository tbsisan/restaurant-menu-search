import unittest
import json
import pyarrow as pa
import shapely
from shapely.geometry import Point

from extract_overture_food_places import feature, inside, profiles
from fetch_overture_places import regional_schema


class ExtractTests(unittest.TestCase):
    def test_subset_does_not_advertise_remote_global_extent(self):
        geo = {'primary_column': 'geometry', 'columns': {'geometry': {
            'bbox': [-180, -90, 180, 90], 'encoding': 'WKB', 'crs': 'test-crs'}}}
        schema = pa.schema([('geometry', pa.binary())], metadata={b'geo': json.dumps(geo).encode()})
        result = json.loads(regional_schema(schema).metadata[b'geo'])
        self.assertNotIn('bbox', result['columns']['geometry'])
        self.assertEqual(result['columns']['geometry']['crs'], 'test-crs')
        self.assertIn('bbox', json.loads(schema.metadata[b'geo'])['columns']['geometry'])

    def test_exact_bounds_include_edges_and_reject_wrong_coordinate_order(self):
        bbox = (-83.4453, 42.0529, -83.1088, 42.3332)
        self.assertTrue(inside(Point(-83.4453, 42.0529), bbox))
        self.assertTrue(inside(Point(-83.1088, 42.3332), bbox))
        self.assertFalse(inside(Point(-83.5, 42.2), bbox))
        self.assertFalse(inside(Point(42.2, -83.2), bbox))

    def test_restaurant_profile_includes_fast_food(self):
        self.assertEqual(profiles({'taxonomy': {'hierarchy': ['food_and_drink', 'restaurant', 'pizza_restaurant']}}), (True, True))
        self.assertEqual(profiles({'taxonomy': {'hierarchy': ['food_and_drink', 'casual_eatery', 'fast_food_restaurant']}}), (True, True))

    def test_food_profile_keeps_bakeries_and_rejects_name_only_matches(self):
        self.assertEqual(profiles({'taxonomy': {'hierarchy': ['food_and_drink', 'casual_eatery', 'bakery']}}), (False, True))
        self.assertEqual(profiles({'taxonomy': {'hierarchy': ['shopping', 'food_and_beverage_store', 'seafood_market']}}), (False, True))
        self.assertEqual(profiles({'names': {'primary': 'Restaurant Supplies'}, 'taxonomy': {'hierarchy': ['shopping', 'wholesale']}}), (False, False))
        self.assertEqual(profiles({'taxonomy': None}), (False, False))

    def test_native_identity_status_and_attribution_are_preserved(self):
        row = {'id': 'stable-source-id', 'geometry': shapely.to_wkb(Point(-83.2, 42.2)),
               'operating_status': 'permanently_closed', 'sources': [{'dataset': 'meta', 'license': 'CDLA-Permissive-2.0'}]}
        result = feature(row)
        self.assertEqual(result['id'], row['id'])
        self.assertEqual(result['properties']['sources'], row['sources'])
        self.assertEqual(result['properties']['operating_status'], 'permanently_closed')
        self.assertEqual(result['geometry']['coordinates'], (-83.2, 42.2))
        self.assertIsInstance(row['geometry'], bytes)


if __name__ == '__main__':
    unittest.main()
