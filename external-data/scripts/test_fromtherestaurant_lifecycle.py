from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fromtherestaurant_contract import pickup_context
from fromtherestaurant_data import catalog, detail
from fromtherestaurant_lifecycle import coverage, prepare_work, remember, side
from menu_capture_storage import atomic_json
from menu_observation_history import digest
from orchestrate_fromtherestaurant_harvests import metrics
from scrape_fromtherestaurant_menu import capture, save_document, utc
from test_fromtherestaurant_data import LA_CORONA, source

HEALTH = {'backend': 'official-camoufox', 'headless': True}


class FixtureBrowser:
    proxy = {'host': 'fixture.invalid', 'port': 8888, 'username': 'test', 'password': 'test'}
    route_verified = True
    egress_evidence = {'verified': True}
    server = 'http://127.0.0.1:9999'

    def __init__(self, *, pickup=True, transient=False, changed=False):
        self.pickup = pickup
        self.transient = transient
        self.changed = changed
        self.catalog_reads = 0
        self.detail_requests = 0
        self.closed = False

    def open_tab(self, *_):
        return 'local-fixture'

    def evaluate(self, _tab, js, **_kwargs):
        if 'const selected' in js:
            return {'mode':'Pickup' if self.pickup else '', 'timing':'ASAP', 'scheduled':[]}
        if '/menu/' in js:
            self.catalog_reads += 1
            html = source('la-corona-catalog')
            if self.changed and self.catalog_reads > 1:
                html = html.replace('3 Tacos with', 'Three Tacos with')
            return {'url': LA_CORONA.url, 'status': 200, 'type':'basic', 'html':html}
        self.detail_requests += 1
        if self.transient and self.detail_requests == 1:
            return {'status': 503}
        return {'url': LA_CORONA.url.replace('/menu/', '/item/')+'?iid=3', 'status': 200, 'type':'basic',
                'html':source('la-corona-detail')}

    def close_session(self):
        self.closed = True


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output = Path(self.tmp.name) / 'menu.json'

    def work(self, client, **options):
        with patch('scrape_fromtherestaurant_menu.requests.get', return_value=Mock(json=lambda:HEALTH)):
            return capture(LA_CORONA, self.output, client, proxy_kind='static', item_id='3',
                           request_delay=0, retry_delay=0, **options)

    def state(self, **kwargs):
        return metrics(self.output, LA_CORONA, requested=None, **kwargs)

    def test_interrupted_stage_reused_across_fresh_worker_and_old_failure(self):
        client = FixtureBrowser(transient=True)
        def interrupt_after_receipt(*args):
            remember(*args)
            raise KeyboardInterrupt
        with patch('scrape_fromtherestaurant_menu.remember', side_effect=interrupt_after_receipt):
            self.assertEqual(self.work(client, run_id='first'), 130)
        self.assertEqual(client.detail_requests,2)
        self.assertEqual(self.state()['successful'],1)
        self.assertFalse(self.output.exists())
        restored = FixtureBrowser()
        self.assertEqual(self.work(restored, run_id='resumed'),0)
        self.assertEqual(restored.detail_requests,0)
        self.assertTrue(restored.closed)
        self.assertEqual(restored.catalog_reads,2)
        status = self.state(run_id='resumed')
        self.assertTrue(status['accepted'])
        self.assertTrue(status['batch_complete'])
        self.assertFalse(status['menu_complete'])
        published = self.output.read_bytes()
        preview = FixtureBrowser(pickup=False)
        self.assertEqual(self.work(preview, run_id='newer-preview'),2)
        self.assertFalse(self.state()['accepted'])
        self.assertEqual(self.output.read_bytes(),published)

    def test_catalog_bookend_change_and_stale_detail(self):
        client = FixtureBrowser(changed=True)
        self.assertEqual(self.work(client,run_id='changed'),2)
        self.assertEqual(self.state()['failure_kind'],'catalog_changed_during_capture')
        self.assertFalse(self.output.exists())
        work_path = side(self.output,'checkpoint')
        state = json.loads(work_path.read_text())
        work = next(iter(state['streams'].values()))
        work['receipts']['3']['acquired_at'] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        atomic_json(work_path, state)
        self.assertEqual(self.state()['successful'],0)
        client = FixtureBrowser()
        self.assertEqual(self.work(client, run_id='fresh'),0)
        self.assertEqual(client.detail_requests,1)
        self.assertEqual(self.state(age=1e-10)['state'],'stale')

    def test_defer_disappeared_item_in_committed_batch(self):
        data = source('la-corona-catalog')
        snapshot = catalog(data, LA_CORONA.url, LA_CORONA)
        context = pickup_context(mode='pickup',timing='asap',evidence='fixture')
        ref = save_document(self.output,data)
        state, stream, _receipts, batch = prepare_work(self.output, LA_CORONA, context, snapshot,
            ref, item_id=None, limit=20, mean=1, age=1, seed=55)
        self.assertGreaterEqual(len(batch),2)
        lost = batch[0]
        reduced = deepcopy(snapshot)
        for category in reduced['categories'].values():
            if lost in category['item_ids']:
                category['item_ids'].remove(lost)
        del reduced['items'][lost]
        _, resumed, accepted, pending = prepare_work(self.output,LA_CORONA,context,reduced,
            ref,item_id=None,limit=20,mean=1,age=1,seed='different worker')
        self.assertEqual(resumed['selected'],stream['selected'])
        self.assertIn(lost,resumed['deferred'])
        self.assertNotIn(lost,pending)
        self.assertEqual(coverage(resumed,reduced['items'],accepted)['deferred'],1)
