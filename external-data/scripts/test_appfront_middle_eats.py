import json
from pathlib import Path
import unittest
from bs4 import BeautifulSoup

from appfront_browser import native_observation
from appfront_capture_storage import read
from appfront_data import parse_catalog,parse_detail,parse_directory

D=Path(__file__).parent/'fixtures/appfront-middle-eats-v1'


class MiddleEatsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source=json.loads((D/'sources.json').read_text());s=cls.source
        cls.catalog=parse_catalog(read(s['sources']['catalog'],s['run_id'])['body'],s['context'])
        availability=json.loads(read(s['sources']['availability'],s['run_id'])['body'])
        cls.catalog['branch_availability']=next(a for a in availability if a['branchId']==s['identity']['branch_id'])

    def test_custom_domain_identity_current_native_now(self):
        s=self.source;packet=read(s['sources']['directory'],s['run_id'])
        identity=parse_directory(packet['body'],source_url=packet['requested_url'],branch_id=s['identity']['branch_id'],
            expected_name='Southgate',expected_address='15067 Eureka Road, Southgate, MI 48195')
        self.assertEqual(identity['business_id'],'649d835c32d41965f00ff292')
        self.assertEqual(identity['timezone'],'America/New_York')
        native=read(s['sources']['catalog'],s['run_id'])['native_after']
        observed=native_observation(native,identity,{'kind':'asap'})
        self.assertTrue(observed['accepted']);self.assertEqual(observed['schedule_kind'],'asap')
        self.assertEqual(self.catalog['branch_availability']['availability'],'AVAILABLE_NOW')
        html=BeautifulSoup((D/'homepage.html').read_text(),'html.parser')
        self.assertEqual(html.select_one('meta[property="og:url"]')['content'],'https://middleeats.appfront.app')

    def test_exact_pos_and_temporary_option_availability(self):
        s=self.source;packet=read(s['sources']['bowl-detail'],s['run_id'])
        detail=parse_detail(packet['body'],self.catalog,'6879386800db985f8b3c90a2')
        groups=detail['option_groups'];self.assertEqual(len(groups),9)
        self.assertEqual(sum(g['available_for_context']for g in groups),5)
        self.assertEqual(sum(o['excluded']for g in groups for o in g['options']),46)
        temporary=[o for g in groups for o in g['options']if o['temporarily_unavailable']]
        self.assertEqual([(o['option_id'],o['title'])for o in temporary],[('6af73124e92fda5aad8d9c52','Add Alfredo Sauce*')])
        self.assertFalse(temporary[0]['excluded']);self.assertFalse(temporary[0]['available_for_context'])
        native=BeautifulSoup((D/'bowl-dialog.html').read_text(),'html.parser')
        self.assertEqual(sum(len(g['active_option_ids'])for g in groups if g['available_for_context']),len(native.select('[role="radio"],[role="checkbox"]')))
        self.assertEqual(len(native.select('[aria-checked="true"]')),0)
        for index in [0,1,3,4]:self.assertFalse(groups[index]['available_for_context'])
        self.assertEqual(detail['unresolved'],['unresolved_max_selection:6','unresolved_max_selection:7','unresolved_max_selection:8'])

    def test_native_prices_and_unknowns_stay_partial(self):
        s=self.source;fries=parse_detail(read(s['sources']['fries-detail'],s['run_id'])['body'],self.catalog,'68388798f6845436bb87ebf2')
        self.assertEqual(fries['serving_sizes'][0]['base_price']['amount_cents'],0)
        size=fries['option_groups'][0]['options'];self.assertEqual([o['additive_price']['amount_cents']for o in size],[399,599,899])
        self.assertTrue(fries['option_groups'][0]['resolved_selection_limit']['max_selected']==1)
        self.assertEqual(fries['unresolved'],['unresolved_max_selection:1'])
        for name,amount in [('fries-configured','$4.98'),('bowl-configured','$12.99'),('bowl-quantity-two','$25.98')]:
            native=BeautifulSoup((D/(name+'.html')).read_text(),'html.parser')
            self.assertIn(amount,native.get_text())
        quantity=BeautifulSoup((D/'bowl-quantity-two.html').read_text(),'html.parser')
        self.assertTrue(all(e.get('value')=='2'for e in quantity.select('input[aria-label="Item Quantity"]')))
        self.assertFalse(fries['detail_supported'])


if __name__=='__main__':unittest.main()
