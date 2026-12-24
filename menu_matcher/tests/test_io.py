import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from menu_matcher.adapters import load_menu
from menu_matcher.engine import Item, match_menus, option_text
from menu_matcher.jev import Jev
from menu_matcher.storage import save_run


class IOTests(unittest.TestCase):
    def test_popularity_does_not_hide_regular_native_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'menu.json'
            rows=[{'id':'1','name':'Fries','price':'$2','category':'Most Ordered'},
                  {'id':'1','name':'Fries','price':'$2','category':'Sides'}]
            for order in (rows,list(reversed(rows))):
                p.write_text(json.dumps(order))
                items=load_menu(p,'r','dd')
                r=match_menus([Item('a','r','pos','Fries')],items)
                self.assertEqual(len(r['matches']),1)
                self.assertEqual(len(r['popularity_observations']),1)

    def test_combined_section_memberships_keep_one_regular_item_and_shelf_evidence(self):
        for primary in ('Most Ordered', 'Pizza'):
            with self.subTest(primary=primary), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'menu.json'
                path.write_text(json.dumps({'items': [{
                    'item_id': '1', 'name': 'Margherita Pizza', 'card_price': '$12.00',
                    'section': primary, 'sections': ['Most Ordered', 'Pizza'],
                }]}))
                menu = load_menu(path, 'restaurant', 'doordash')
                self.assertEqual([(item.id, item.category) for item in menu],
                                 [('1', 'Pizza'), ('1', 'Most Ordered')])
                report = match_menus([Item('a', 'restaurant', 'pos', 'Margherita Pizza')], menu)
                self.assertEqual([row['right_id'] for row in report['matches']], ['1'])
                self.assertEqual([row['linked_item_ids'] for row in report['popularity_observations']], [['1']])
                other_listing = Item('2', 'restaurant', 'doordash', 'Margherita Pizza',
                                     category='Other Pizzas', price_cents=1200)
                report = match_menus([Item('a', 'restaurant', 'pos', 'Margherita Pizza')],
                                     [*menu, other_listing])
                self.assertEqual([row['linked_item_ids'] for row in report['popularity_observations']], [['1']])

    def test_import_preserves_duplicates_without_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'menu.json';p.write_text(json.dumps([{'name':'Fries','price':'$2.50+'}]*2))
            items=load_menu(p,'r','a')
            self.assertEqual(len(items),2);self.assertEqual(items[0].price_cents,250)
            self.assertNotEqual(items[0].id,items[1].id)
    def test_grubhub_price_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'menu.json';p.write_text(json.dumps({'menu':{'sections':[{'name':'Lunch','items':[
                {'platform_item_id':'1','name':'Burrito','price_text':'$15.99'},
                {'platform_item_id':'2','name':'Hummus','price_text':'$14.19+'},
                {'platform_item_id':'3','name':'Catering','price_text':'Ask'}]}]}}))
            self.assertEqual([(i.price_cents,i.price_basis) for i in load_menu(p,'r','grubhub')],
                             [(1599,'base'),(1419,'required_minimum'),(None,'base')])
    def test_conflicting_duplicate_native_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'menu.json';p.write_text(json.dumps([{'id':'1','name':'Fries','price':'$2'},{'id':'1','name':'Fries','price':'$3'}]))
            with self.assertRaises(ValueError):load_menu(p,'r','a')
    def test_cross_sells_not_modifiers(self):
        self.assertEqual(option_text([{'type':'item','name':'Drinks','options':[{'name':'Coke'}]}]),'')
    def test_sqlite_idempotent(self):
        report=match_menus([Item('a','r','s1','Pizza')],[Item('b','r','s2','Pizza')])
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'links.db';a=save_run(p,report);b=save_run(p,report)
            self.assertEqual(a,b)
            with sqlite3.connect(p) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM matcher_runs').fetchone()[0],1)
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
    def test_cache_and_evidence_invalidation(self):
        class Response:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self):return json.dumps({'model':'test','usage':{},'answers':{k:{'type':'noul','noul':.99} for k in ['same_item_0','same_variant_0']}}).encode()
        with tempfile.TemporaryDirectory() as tmp, patch('menu_matcher.jev.api_key',return_value='fake'),patch('urllib.request.urlopen',return_value=Response()) as call:
            j=Jev(Path(tmp)/'cache.db');a=Item('a','r','s1','Pizza');b=Item('b','r','s2','Pizza')
            j(a,[b]);j(a,[b]);self.assertEqual(call.call_count,1)
            b.description='Large portion';j(a,[b]);self.assertEqual(call.call_count,2)
            b.price_cents=1299;j(a,[b]);self.assertEqual(call.call_count,3)
            b.source='doordash';j(a,[b]);self.assertEqual(call.call_count,4)
            payload=json.loads(call.call_args.args[0].data)
            self.assertEqual(payload['state']['candidates'][0]['price_cents'],1299)
            self.assertEqual(payload['state']['candidates'][0]['source'],'doordash')
            self.assertEqual(payload['state']['left']['price_cents'],None)
            ref={'comparisons':[{'restaurant':{'mean_price_ratio':1.2}}]}
            j.judge_with_price_reference(a,[b],ref);self.assertEqual(call.call_count,5)
            j.judge_with_price_reference(a,[b],ref);self.assertEqual(call.call_count,5)
            ref['comparisons'][0]['restaurant']['mean_price_ratio']=1.3
            j.judge_with_price_reference(a,[b],ref);self.assertEqual(call.call_count,6)
            self.assertEqual(json.loads(call.call_args.args[0].data)['state']['price_reference'],ref)
    def test_failed_partial_judgment_does_not_accept(self):
        a=Item('a','r','s1','Chickn Shwarma');bs=[Item('b','r','s2','Chicken Shawarma'),Item('c','r','s2','Chicken Schwarma')]
        def bad(*args):return {'b':{'same_item':.99,'same_variant':.99},'c':{'same_item':'bad','same_variant':.99}}
        r=match_menus([a],bs,bad)
        self.assertFalse(r['matches']);self.assertTrue(all('jev' not in p for p in r['candidates']))
