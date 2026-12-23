import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from mealkeyway_contract import capture_receipt, pickup_context, source_url, storefront
from menu_capture_storage import atomic_json
from orchestrate_mealkeyway_harvests import Target, metrics
from scrape_mealkeyway_menu import capture, save_source, side, validate_stage
from test_mealkeyway_menu_data import fixture

URL = ('https://order.mealkeyway.com/customer/release/index'
       '?mid=656d5559386c6c2b4b366575723872376877724d50413d3d&integrate_type=formal')


class MealKeyWayLifecycleTests(unittest.TestCase):
    def test_replay_and_staleness(self):
        now = datetime.now(timezone.utc)
        scheduled = (now + timedelta(hours=1)).isoformat()
        target = Target('Ming Sun', 'Melvindale', '18300 Allen Rd', URL)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'menu.json'
            args = argparse.Namespace(url=URL, street=target.street, city=target.city, timezone=target.timezone,
                pickup_at=scheduled, output=output, order_mode='pickup', limit_items=0, max_age_hours=24,
                require_headed=False, run_id='second')
            body = fixture('menu')
            identity = {**storefront(URL), 'address': target.street, 'city': target.city, 'timezone': target.timezone}
            context = pickup_context('pickup', scheduled, scheduled, kind='scheduled', verified=True)
            receipt = capture_receipt(identity, context, body, actual_url=source_url(identity),
                                      status=200, acquired_at=now.isoformat())
            receipt.update(started_at=now.isoformat(), native_address='18300 Allen Rd, Melvindale, MI 48122',
                           native_category_ids=['267'], native_category_labels=['Soups (6)'],
                           source=save_source(output, body), acquisition_id='first', egress={'verified': True})
            raw = Path(receipt['source']['path'])
            raw_time = raw.stat().st_mtime_ns
            atomic_json(side(output, 'checkpoint'), receipt)
            atomic_json(side(output, 'attempt'), {'status': 'interrupted'})
            self.assertEqual(capture(args), 0)
            report = json.loads(side(output, 'attempt').read_text())
            self.assertTrue(report['replayed'])
            self.assertEqual(raw_time, raw.stat().st_mtime_ns)
            current = metrics(output, target, requested=scheduled, run_id='second')
            self.assertTrue(current['menu_complete'])
            self.assertEqual(current['published_count'], 6)
            self.assertEqual(metrics(output, target, requested=scheduled, age=1e-12)['state'], 'stale')
            with self.assertRaisesRegex(ValueError, 'stale_evidence'):
                validate_stage(receipt, args, clock=now + timedelta(hours=2))
            before = side(output, 'observations').read_bytes()
            atomic_json(side(output, 'attempt'), {'status': 'interrupted'})
            args.run_id = 'third'
            self.assertEqual(capture(args), 0)
            self.assertEqual(side(output, 'observations').read_bytes(), before)
            publication = output.read_bytes()
            atomic_json(side(output, 'attempt'), {'merchant_id': target.key, 'requested': scheduled,
                         'status': 'failed', 'run_id': 'fourth', 'failure_kind': 'unsupported_menu_schema'})
            failed = metrics(output, target, requested=scheduled)
            self.assertFalse(failed['accepted'])
            self.assertFalse(failed['unproductive'])
            self.assertEqual(failed['target_failure']['reason'], 'unsupported_menu_schema')
            self.assertEqual(output.read_bytes(), publication)
            atomic_json(side(output, 'attempt'), {'merchant_id': target.key, 'requested': scheduled,
                         'status': 'failed', 'run_id': 'fifth', 'failure_kind': 'proxy_verification_error'})
            failed_route = metrics(output, target, requested=scheduled)
            self.assertTrue(failed_route['unproductive'])
            self.assertIsNone(failed_route['target_failure'])
