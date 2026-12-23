import json
from pathlib import Path
import unittest

from appfront_contract import AppFrontError, completion, detail_task, require_supported, verify_fulfillment

FIXTURES = Path(__file__).parent / 'fixtures/appfront-v1'


def context():
    return {'source_schema': 'appfront-gatsby-order-v1', 'source_origin': 'https://savvysliders.appfront.app',
            'business_id': '5f611ded7aeba00e118fc03a', 'branch_id': '62dff1df51e66238960ed48f',
            'pos_inner_menu_id': '68b7330fe331dd30e864e17b', 'serving_option_id': '5f7782c57278080df08ad469',
            'timezone': 'America/Detroit', 'order_mode': 'pickup', 'scope': 'explicit_items', 'schedule': {'kind': 'preview'}}


class ContractTests(unittest.TestCase):
    def test_fixture_hashes(self):
        import hashlib
        p = json.loads((FIXTURES / 'provenance.json').read_text())
        for name, row in p['sources'].items():
            self.assertEqual(hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest(), row['sha256'])

    def test_reject_unsupported(self):
        for values in ({'order_mode': 'delivery'}, {'source_schema': 'unknown'}, {'schema_version': True}, {'scope': 'restaurant'}):
            with self.assertRaises(AppFrontError): require_supported(**values)

    def test_scoped_identity(self):
        a = context(); b = context(); b['branch_id'] = 'other'
        self.assertNotEqual(detail_task('item', a)['key'], detail_task('item', b)['key'])

    def test_preview_never_complete(self):
        with self.assertRaisesRegex(AppFrontError, 'preview_context'):
            verify_fulfillment(context(), {}, {}, started_at='2026-11-17T13:00:00Z', finished_at='2026-11-17T13:00:01Z')
        result = completion(ordinary_ids=['a'], promotional_ids=['b'], selected_ids=['a'], successful_ids=['a'], discovery_complete=True)
        self.assertFalse(result['complete']); self.assertFalse(result['restaurant_complete'])

    def test_scopes_separate(self):
        result = completion(ordinary_ids=['a'], promotional_ids=['b'], selected_ids=['a'], successful_ids=['a'],
                            discovery_complete=True, context_verified=True, latest_attempt_valid=True)
        self.assertTrue(result['ordinary_menu_complete']); self.assertFalse(result['promotional_complete'])


if __name__ == '__main__': unittest.main()
