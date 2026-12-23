"""Receipt freshness, scope and interrupted publication tests for Heartland."""

import copy
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from heartland_browser import group_evidence, pickup_context
from heartland_capture_state import publication_data, verify_receipt
from heartland_menu_data import API_ORIGIN, HeartlandError, SOURCE_SCHEMA, parse_setup
from menu_capture_storage import atomic_json
from orchestrate_heartland_harvests import Target, metrics
from scrape_heartland_menu import capture, parser, save_source, side

FIXTURE = Path(__file__).with_name('fixtures') / 'heartland-v1'


class HeartlandLifecycleTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name) / 'menu.json'
        self.clock = datetime.now(timezone.utc)
        local = self.clock.astimezone(ZoneInfo('America/Detroit'))
        # Test a future offered slot on the next local date even when the
        # test suite runs after the restaurant's declared schedule.
        tomorrow = (local + timedelta(days=1)).replace(hour=11, minute=0, second=0, microsecond=0)
        self.args = parser().parse_args(['https://wallyswayne.hrpos.heartland.us/menu',
            '--street','5756 S Merriman','--city','Wayne','--output',str(self.out),
            '--sample-item','Catfish Dinner','--pickup-at',tomorrow.isoformat(),'--run-id','resume'])
        self.target = Target("Wally's Fish & Chicken", 'Wayne', self.args.street, self.args.url)
        data = json.loads((FIXTURE/'wallys-native.json').read_text())
        setup = json.loads(gzip.decompress((FIXTURE/'wallys-setup.json.gz').read_bytes()))
        stock = json.loads((FIXTURE/'wallys-stock.json').read_text())
        self.graph = parse_setup(setup)
        native = {'url':self.args.url, 'address':'5756 S Merriman\nWayne, MI 48184',
                  'mode':'1', 'start':False, 'timezone':self.args.timezone, 'genius':True,
                  'when':'Tomorrow at 11:00 AM', 'selected_group':'121997', 'location_id':'23953',
                  'observed_at':self.clock.isoformat(), 'categories':data['category_names'], 'cards':[
                    {'name':'Catfish Dinner','price':'$12.49','size':'for 2pc','section_id':'604763',
                     'group_id':'121997','disabled':False}]}
        group, matched = group_evidence(self.graph, native)
        context = pickup_context(native, self.args.pickup_at, self.args.timezone)
        identity = {'subdomain':'wallyswayne','url':self.args.url,'location_id':'23953'}
        common = {'identity':identity,'context':context,'group_id':group}
        self.receipt = {
            **common, 'acquisition_id':'first','schema_version':1,'source_schema':SOURCE_SCHEMA,
            'egress':{'verified':True}, 'native':native,'matched':matched,
            'service':{'order_type':1,'order_method':3},
            'started_at':(self.clock - timedelta(seconds=12)).isoformat(), 'finished_at':self.clock.isoformat(),
            'setup': {**common,'source':save_source(self.out,setup),'url':API_ORIGIN+'/initial_data','status':200,
                      'finished_at':(self.clock - timedelta(seconds=10)).isoformat()},
            'stock': {**common,'source':save_source(self.out,stock),'url':API_ORIGIN+'/itemStock','status':200,
                      'finished_at':(self.clock - timedelta(seconds=2)).isoformat()},
            'sample':{'item_id':'7564912','card':matched['7564912'],'detail_text':data['catfish']['catfish']},
        }

    def test_stock_freshness_separate_from_setup(self):
        later = self.clock + timedelta(minutes=20)
        verify_receipt(self.receipt, self.args, clock=later, require_fresh_stock=False)
        with self.assertRaisesRegex(HeartlandError, 'stale_stock_evidence'):
            verify_receipt(self.receipt, self.args, clock=later)
        wrong = copy.deepcopy(self.receipt)
        wrong['stock']['group_id'] = '116458'
        with self.assertRaisesRegex(HeartlandError, 'invalid_evidence_receipt'):
            verify_receipt(wrong, self.args, clock=self.clock)
        wrong = copy.deepcopy(self.receipt)
        wrong['service'] = {'order_type':5,'order_method':3}
        with self.assertRaisesRegex(HeartlandError, 'unsupported_schedule_mapping'):
            verify_receipt(wrong, self.args, clock=self.clock)

    def test_resume_publication_history_and_new_failure(self):
        atomic_json(side(self.out,'checkpoint'), self.receipt)
        atomic_json(side(self.out,'attempt'), {'status':'interrupted','provider':'heartland',
            'schema_version':1,'run_id':'first','target_key':'wallyswayne','requested':self.args.pickup_at})
        with patch('scrape_heartland_menu.preflight', side_effect=AssertionError('resume opened browser')):
            self.assertEqual(capture(self.args),0)
        attempt = json.loads(side(self.out,'attempt').read_text())
        self.assertTrue(attempt['replayed'])
        self.assertTrue(attempt['stock_reused'])
        result = metrics(self.out,self.target,requested=self.args.pickup_at,sample_item='Catfish Dinner')
        self.assertTrue(result['accepted'])
        self.assertFalse(result['menu_complete'])
        self.assertEqual(result['successful'],1)
        evidence = self.out.read_bytes()
        atomic_json(side(self.out,'attempt'), {**attempt,'status':'failed','failure_kind':'identity_mismatch',
                                               'run_id':'newer','stage':None})
        newer = metrics(self.out,self.target,requested=self.args.pickup_at)
        self.assertFalse(newer['accepted'])
        self.assertEqual(newer['target_failure'],{'reason':'identity_mismatch'})
        self.assertEqual(self.out.read_bytes(),evidence)

    def test_complete_requires_verified_served_scope(self):
        receipt = copy.deepcopy(self.receipt)
        graph = copy.deepcopy(self.graph)
        cat = next(row for row in graph['groups']['121997']['categories'] if row['category_id']=='604763')
        cat['item_ids'] = ['7564912']
        graph['groups']['121997']['categories'] = [cat]
        graph['items']['7564912']['option_groups'] = []
        full = publication_data(receipt,graph,[],0)['coverage']
        self.assertTrue(full['served_menu_complete'])
        self.assertFalse(full['restaurant_complete'])
        cat['item_ids'].append('9999999')
        self.assertFalse(publication_data(receipt,graph,[],0)['coverage']['served_menu_complete'])


if __name__ == '__main__':
    unittest.main()
