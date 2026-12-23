import unittest
from appfront_browser import native_observation, AppFrontRequestError
from appfront_contract import AppFrontError, verify_fulfillment
from scrape_appfront_menu import classify
from test_appfront_contract import context


class NativeTests(unittest.TestCase):
    def identity(self):return {'branch_id':context()['branch_id'],'name':'Riverview','address':'17800 Fort St. Riverview, MI 48193','timezone':'America/Detroit'}
    def state(self):return {'observed_at':'2026-11-17T14:00:00Z','branch_id':context()['branch_id'],'selected_mode':'Pickup',
        'text':'Riverview 17800 Fort St. Riverview, MI 48193','pickup_date':'Nov 17, 2026','times':[{'text':'10:30 am','value':'10:30 am'}]}

    def test_native_requested_slot_binding(self):
        schedule={'kind':'scheduled','requested_for':'2026-11-17T10:30:00-05:00'}
        observed=native_observation(self.state(),self.identity(),schedule)
        self.assertTrue(observed['accepted']);self.assertEqual(observed['accepted_for'],schedule['requested_for'])
        wrong=self.state();wrong['pickup_date']='Nov 18, 2026'
        self.assertFalse(native_observation(wrong,self.identity(),schedule)['accepted'])
        wrong=self.state();wrong['times'][0]['value']='11:00 am'
        self.assertFalse(native_observation(wrong,self.identity(),schedule)['accepted'])
        empty=self.state();empty['times']=[{'text':'Please Select a Time','value':''}]
        self.assertFalse(native_observation(empty,self.identity(),schedule)['accepted'])

    def test_same_bracket_and_wrong_time(self):
        c=context();c['schedule']={'kind':'scheduled','requested_for':'2026-11-17T10:30:00-05:00'}
        before=native_observation(self.state(),self.identity(),c['schedule']);after=dict(before,observed_at='2026-11-17T14:00:02Z')
        self.assertTrue(verify_fulfillment(c,before,after,started_at='2026-11-17T14:00:00Z',finished_at='2026-11-17T14:00:01Z'))
        after['accepted_for']='2026-11-17T11:00:00-05:00'
        with self.assertRaisesRegex(AppFrontError,'requested_time_mismatch'):
            verify_fulfillment(c,before,after,started_at='2026-11-17T14:00:00Z',finished_at='2026-11-17T14:00:01Z')

    def test_retry_only_transport(self):
        self.assertTrue(classify(AppFrontRequestError(503,{}),'item_detail_get')['retryable'])
        self.assertFalse(classify(AppFrontRequestError(429,{}),'item_detail_get')['retryable'])
        self.assertFalse(classify(AppFrontError('unresolved_option_join'),'item_detail_get')['retryable'])


if __name__=='__main__':unittest.main()
