import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from compare_discovery_providers import classify, compare


class ProviderComparisonTests(unittest.TestCase):
    def test_chooser_labels(self):
        cases = {
            'Toast Online Ordering No': ('provider', 'Toast'),
            'Toast Local No fee Ready in 10 min': ('provider', 'Toast'),
            'Order Clover May offer pickup': ('provider', 'Clover'),
            'order.online': ('provider', 'DoorDash'),
            'www.subway.com Business website': ('other_channel', 'subway.com'),
            'smart.link': ('unattributed', 'smart.link'),
        }
        for label, expected in cases.items():
            with self.subTest(label=label):
                self.assertEqual(classify(label, set()), expected)

    def test_branch_counting_and_confirmations(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            receipts = root / 'results'
            receipts.mkdir()
            history = root / 'history.jsonl'
            history.write_text(json.dumps({'platforms': ['Caviar', 'DoorDash', 'ActiveMenus', 'TakeoutStar'],
                                           'result': 'pickup_chooser'}))
            confirmations = []
            for branch, outcome, labels in [
                ('1', 'pickup_chooser', ['Caviar', 'DoorDash', 'foodtecsolutions.com',
                                         'Five Star Food Express', 'takeoutstar.com']),
                ('2', 'no_chooser', []),
                ('3', 'permanently_closed', ['DoorDash']),
            ]:
                address = f'{branch} Main St'
                place = {'name': 'Test Pizza', 'id': branch, 'address': address}
                record = {'platforms': labels, 'providers': labels, 'result': outcome}
                (receipts / f'{branch}.json').write_text(json.dumps({'listing': place, 'record': record}))
                confirmations.append({
                    'listing_id': branch, 'restaurant': place['name'], 'address': address,
                    'provider': 'FoodTec Solutions', 'ordering_url': 'https://test.foodtecsolutions.com/',
                    'source_url': 'https://merchant.example/order/',
                })
            confirmation_file = root / 'confirmations.json'
            confirmation_file.write_text(json.dumps(confirmations))
            output = root / 'reports'
            old, new, _, _ = compare(history, root, output, confirmation_file)
            self.assertEqual(old, {'DoorDash': 1, 'ActiveMenus': 1})
            self.assertEqual(new, {'DoorDash': 1, 'FoodTec Solutions': 2, 'ActiveMenus': 1})
            rows = [json.loads(line) for line in (output / 'maps-cleaned.jsonl').read_text().splitlines()]
            self.assertEqual([r['listing_id'] for r in rows], ['1', '2'])
            self.assertEqual(rows[1]['captured_providers'], [])
            self.assertEqual(rows[1]['providers'], ['FoodTec Solutions'])
            self.assertIn('| FoodTec Solutions | — | — | 2 | 100.0% |', (output / 'comparison.md').read_text())
