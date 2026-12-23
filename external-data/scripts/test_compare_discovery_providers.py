import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from compare_discovery_providers import classify, compare, location_evidence


class ProviderComparisonTests(unittest.TestCase):
    def test_branch_order_link_corroborates_opaque_pickup_domain(self):
        place = {'name': 'Cold Stone Creamery', 'website': 'https://www.coldstonecreamery.com/stores/22335',
                 'street': '23009 Outer Dr W', 'city': 'Allen Park', 'phone': '+13137928430'}
        target = 'https://orders.ordercoldstone.com/menu/allen-park/'
        picker = {'method': 'google_chooser', 'mode': 'Pickup', 'label': 'ordercoldstone.com', 'link_url': '/goto'}
        receipt = {'listing': place, 'evidence': ['1-first-party'], 'merchant_ordering': None,
                   'record': {'result': 'pickup_chooser', 'providers': ['ordercoldstone.com'],
                              'platforms': ['ordercoldstone.com'], 'provider_sources': {'ordercoldstone.com': [picker]}}}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root/'1-first-party'
            folder.mkdir()
            (folder/'evidence.json').write_text(json.dumps({'url': place['website']}))
            for mode, label, url, street, confirmed in [
                ('Pickup', 'ordercoldstone.com', target, '23009 Outer Drive', True),
                ('Pickup', 'ordercoldstone.com', target, '23011 Outer Drive', False),
                ('Pickup', 'ordercoldstone.com.evil.example', target, '23009 Outer Drive', False),
                ('Delivery', 'ordercoldstone.com', target, '23009 Outer Drive', False),
                ('Pickup', 'ordercoldstone.com', 'https://orders.ordercoldstone.com/', '23009 Outer Drive', False),
                ('Pickup', 'grubhub.com', 'https://www.grubhub.com/menu/allen-park', '23009 Outer Drive', False),
            ]:
                with self.subTest(mode=mode, label=label, url=url, street=street):
                    picker.update(label=label, mode=mode)
                    (folder/'page.txt').write_text(f'{street}, Allen Park MI 48101\n(313) 792-8430')
                    (folder/'snapshot.txt').write_text('- link "Order Online" [e1]:\n  - /url: ' + url)
                    groups, _, direct = location_evidence(receipt, root, set())
                    self.assertEqual(groups['provider'], {'coldstonecreamery.com'} if confirmed else set())
                    if confirmed:
                        self.assertEqual(direct['reason'], 'branch_order_link_in_pickup_chooser')
                        self.assertEqual(direct['url'], target)

    def test_direct_ordering_and_probable_leads_from_saved_evidence(self):
        place = {'id': '1', 'name': 'Brand', 'website': 'https://brand.example',
                 'street': '12 Main St', 'city': 'Taylor'}
        checkout = 'https://togo.brand.example/location/76-taylormi/detail/action/start-order'
        source = {'method': 'google_locations_chooser', 'link_url': '/goto?url=signed'}
        record = {'result': 'pickup_chooser', 'pos_url': '', 'platforms': ['brand.example'],
                  'providers': ['brand.example Business website'],
                  'provider_sources': {'brand.example': [source]}}
        receipt = {'listing': place, 'record': record}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            def evidence():
                return location_evidence(receipt, root, {'Olo'})

            for url, expected in [(checkout, 'confirmed'), ('https://brand.example/rewards', 'probable'),
                                  ('https://order.brand.example/locations', 'probable'),
                                  ('https://brand.example.unrelated.test/order/123', None)]:
                with self.subTest(url=url):
                    source['target_url'] = url
                    groups, _, channel = evidence()
                    self.assertEqual(channel and channel['status'], expected)
                    self.assertEqual(bool(groups['provider']), expected == 'confirmed')
                    self.assertEqual(bool(groups['probable']), expected == 'probable')

            record['provider_sources'] = {}  # Older receipt with a resolved chooser URL.
            record['pos_url'] = checkout
            self.assertEqual(evidence()[2]['status'], 'confirmed')
            record.update(result='no_chooser', pos_url='', platforms=[], providers=[])
            receipt['evidence'] = ['1-first-party']
            folder = root/'1-first-party'
            folder.mkdir()
            (folder/'evidence.json').write_text(json.dumps({'url': place['website']}))
            snapshot = folder/'snapshot.txt'
            snapshot.write_text('Download the app. Find a location.')
            self.assertIsNone(evidence()[2])
            snapshot.write_text('Order ahead in our app.')
            self.assertEqual(evidence()[2]['status'], 'probable')
            snapshot.write_text('- link "Order pickup" [e1]:\n  - /url: ' + checkout)
            self.assertEqual(evidence()[2]['status'], 'probable')
            (folder/'page.txt').write_text('12 Main St, Taylor, MI')
            self.assertEqual(evidence()[2]['status'], 'confirmed')
            record['platforms'] = ['Olo']
            record['provider_sources'] = {'Olo': [{'method': 'merchant_website', 'link_url': checkout}]}
            self.assertEqual(evidence()[0]['provider'], {'Olo'})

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
