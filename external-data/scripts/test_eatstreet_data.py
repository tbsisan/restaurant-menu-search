import copy
import json
import unittest
from pathlib import Path
from eatstreet_contract import *
from eatstreet_data import *
from test_eatstreet_contract import CONTEXT, fixture

def catalog():
    r=parse_restaurant(json.loads(fixture('restaurant-preview.json')['body']),CONTEXT['source_url'],'87133')
    return parse_catalog(json.loads(fixture('menu-marketplace.json')['body']),r)

class DataTests(unittest.TestCase):
    def test_catalog_retains_flags_hours_and_no_inferred_optionless(self):
        c=catalog(); self.assertEqual((len(c['categories']),len(c['items'])),(9,51))
        self.assertEqual(len({i['id'] for i in c['items']}),51)
        self.assertTrue(all(i['detail_status']=='unexpanded' for i in c['items']))
        pop=[x for x in c['categories'] if int(x['id'])<0]
        self.assertEqual(pop[0]['item_ids'],[]);self.assertTrue(pop[0]['metadata_only'])
        i=c['items'][0];self.assertEqual(i['stipulations'][0]['criteria'],'25');self.assertEqual(i['number_allowed_per_order'],0)
        self.assertNotEqual(c['categories'][0]['declared_hours'],c['restaurant']['declared_hours']['pickupHours'])

    def test_native_rules_and_totals(self):
        items={i['id']:i for i in catalog()['items']}
        details={pid:parse_options(json.loads(fixture(name)['body']),items[pid]) for pid,name in
                 [('36056899','fish-dinners-options.json'),('36056909','whole-wings-options.json'),('36056918','cake-options.json'),('36056938','coleslaw-options.json')]}
        for pid,gid in [('36056899','45100197'),('36056909','45100214'),('36056918','45100231')]:
            g=next(g for g in details[pid]['groups'] if g['id']==gid)
            self.assertEqual(g['min_permitted'],0);self.assertTrue(g['options'][0]['interpretation']['required'])
            self.assertEqual(g['options'][0]['interpretation']['default_value_ids'],[])
        self.assertEqual(details['36056938']['detail_status'],'source_confirmed_optionless')
        self.assertEqual(selection_total(items['36056899'],details['36056899'],['541566319']),2298)
        self.assertEqual(selection_total(items['36056909'],details['36056909'],['541566467','541566456','541566458']),2496)
        sauce=details['36056909']['groups'][0]['options'][0]
        self.assertEqual([v['name'] for v in sauce['values']],['No','Yes'])
        self.assertEqual(sauce['interpretation']['default_value_ids'],['541566457'])
        self.assertEqual(details['36056909']['groups'][0]['max_count'],10)

    def test_malformed_and_relationship_failures(self):
        c=catalog();p=c['items'][0];source=json.loads(fixture('fish-dinners-options.json')['body'])
        mutations=[lambda x:x[0].pop('options'),lambda x:x[0].update(productId=999),
                   lambda x:x[0]['options'][0].update(optionGroupId=999),
                   lambda x:x[0]['options'][0]['values'][0].update(optionId=999),
                   lambda x:x.append(dict(x[0],name='conflict')),
                   lambda x:x[0]['options'][0]['values'][0].update(price=0.001)]
        for m in mutations:
            x=copy.deepcopy(source);m(x)
            with self.assertRaises(EatStreetError):parse_options(x,p)
        with self.assertRaises(EatStreetError):parse_options(None,p)
        source[0]['options'][0]['type']='DROPDOWN'
        result=parse_options(source,p);self.assertFalse(result['supported']);self.assertEqual(result['detail_status'],'unsupported')

    def test_live_popular_shelf_does_not_duplicate_products(self):
        wrapper=json.loads((Path(__file__).with_name('fixtures')/'eatstreet-coverage-v2/live-popular-menu.json').read_text())
        c=parse_catalog(response_body(wrapper,endpoint(CONTEXT,'menu'),'menu'),catalog()['restaurant'])
        self.assertEqual(len(c['items']),51)
        shelf=next(c for c in c['categories'] if c.get('role')=='popular_items_shelf')
        self.assertEqual(len(shelf['item_ids']),5);self.assertTrue(shelf['metadata_only'])
        self.assertTrue(all(shelf['id'] not in p['category_ids'] for p in c['items']))

    def test_additional_api_formats_remain_source_only(self):
        base=Path(__file__).with_name('fixtures')/'eatstreet-coverage-v2'
        for slug,pid,count in [('amar-pizza','17183812',117),('potbelly-sandwich-shop-allen-park-fairline-dr','35641810',118)]:
            r=json.loads(json.loads((base/(slug+'-restaurant.json')).read_text())['body'])
            m=json.loads(json.loads((base/(slug+'-menu.json')).read_text())['body'])
            c=parse_catalog(m,parse_restaurant(r,'https://eatstreet.com/detroit-mi/restaurants/'+slug))
            self.assertEqual(len(c['items']),count)
            self.assertTrue(all(x.get('declared_hours') is None for x in c['categories']))
            p=next(x for x in c['items'] if x['id']==pid)
            rows=json.loads(json.loads((base/(slug+'-options.json')).read_text())['body']);d=parse_options(rows,p)
            if slug=='amar-pizza':
                self.assertTrue(d['supported']);self.assertEqual(selection_total(p,d,['330550383']),1624)
                self.assertEqual(d['groups'][0]['options'][0]['interpretation']['default_value_ids'],['330550382'])
                self.assertFalse(d['groups'][0]['interpretation']['required'])
                self.assertIn('native_comparison',d['groups'][0]['options'][0]['interpretation']['provenance'])
            else:
                self.assertTrue(d['supported'])
                bundle=next(x for x in c['items'] if x['source_product_type']==3)
                self.assertIn('unsupported_product_type',parse_options([],bundle)['unsupported_rules'])

    def test_native_bundle_empty_options_remains_unsupported(self):
        base=Path(__file__).with_name('fixtures')/'eatstreet-coverage-v2'
        raw=json.loads(json.loads((base/'potbelly-product.json').read_text())['body'])
        r=json.loads(json.loads((base/'potbelly-sandwich-shop-allen-park-fairline-dr-restaurant.json').read_text())['body'])
        menu=json.loads(json.loads((base/'potbelly-sandwich-shop-allen-park-fairline-dr-menu.json').read_text())['body'])
        c=parse_catalog(menu,parse_restaurant(r,'https://eatstreet.com/detroit-mi/restaurants/potbelly-sandwich-shop-allen-park-fairline-dr'))
        p=next(x for x in c['items'] if x['id']=='24632227')
        rows=json.loads(json.loads((base/'potbelly-options.json').read_text())['body']);self.assertEqual(rows,[])
        d=parse_options(rows,p);self.assertFalse(d['supported']);self.assertNotEqual(d['detail_status'],'source_confirmed_optionless')
        self.assertEqual([len(s['items']) for s in raw['bundle']['bundleSteps']],[4,7])
        native=json.loads((base/'potbelly-bundle-ready-proper-route.json').read_text())
        self.assertIn('Step 1 Step 2',native['text']);self.assertIn('Farmhouse Salad',native['text'])

if __name__=='__main__':unittest.main()
