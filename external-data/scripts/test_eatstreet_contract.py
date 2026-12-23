import copy
import json
from pathlib import Path
import unittest
from eatstreet_contract import *

FIX = Path(__file__).with_name('fixtures') / 'eatstreet-v1'
CONTEXT = {'source_schema': SOURCE_SCHEMA, 'source_url': 'https://eatstreet.com/detroit-mi/restaurants/fish-station-south-fort-st',
           'slug': 'fish-station-south-fort-st', 'restaurant_id': '87133', 'order_mode': 'pickup',
           'timezone': 'America/New_York', 'query': {'isWhiteLabelContext': False},
           'capture_date': datetime.now(ZoneInfo('America/New_York')).date().isoformat(),
           'inventory_scope': 'served_bulk_catalog', 'schedule': {'kind': 'asap'}}

def fixture(name): return json.loads((FIX / name).read_text())

def injected_native(context):
    """Explicit offline test state, never live acceptance evidence."""
    order={'restaurant_id':87133,'delivery_method':'free','time_type':'Now','pickup_minutes':20,
           'future_date':None,'future_time':None,'products_count':0}
    option={'text':'ASAP','value':'20','selected':True,'disabled':False}
    if context['schedule']['kind']=='scheduled':
        when=instant(context['schedule']['requested_for']).astimezone(ZoneInfo(context['timezone']))
        order.update(time_type='Future',pickup_minutes=None,future_date=when.strftime('%a %m/%d/%Y'),future_time=when.strftime('%I:%M %p').lstrip('0'))
        option.update(text=order['future_time'],value=order['future_time'])
    return {'injected_test':True,'url':'https://eatstreet.com/checkout/order','order_state':order,
        'inputs':[{'id':'radio-pickup','checked':True},{'tag':'SELECT','html':'class="timeSelection"','disabled':False,'options':[option]}],
        'time_component':{'time_valid':True}}

class ContractTests(unittest.TestCase):
    def test_native_time_requires_controls_order_and_validity_with_inactive_fields_preserved(self):
        state=injected_native(CONTEXT);self.assertEqual(native_schedule(CONTEXT,state),{'kind':'asap'})
        state['order_state'].update(future_date='Tue 11/17/2026',future_time='3:00 PM')
        self.assertEqual(native_schedule(CONTEXT,state),{'kind':'asap'})
        for mutate in (lambda s:s['order_state'].update(time_type='Future'),lambda s:s['order_state'].update(pickup_minutes=40),
                       lambda s:s['inputs'][0].update(checked=False),lambda s:s['time_component'].update(time_valid=False),
                       lambda s:s.update(time_component=None),
                       lambda s:s['inputs'][1]['options'][0].update(disabled=True)):
            wrong=copy.deepcopy(state);mutate(wrong);self.assertIsNone(native_schedule(CONTEXT,wrong))
        scheduled=copy.deepcopy(CONTEXT);scheduled['schedule']={'kind':'scheduled','requested_for':'2026-11-17T15:00:00-05:00'}
        self.assertEqual(native_schedule(scheduled,injected_native(scheduled)),scheduled['schedule'])
    def test_shapes_and_hash_pinned_fixtures(self):
        import hashlib
        for x in fixture('provenance.json')['files']:
            self.assertEqual(hashlib.sha256((Path(__file__).resolve().parents[2]/x['path']).read_bytes()).hexdigest(), x['sha256'])
        validate_context(CONTEXT)
        for name, kind, item in [('restaurant-preview.json','restaurant',None), ('menu-marketplace.json','menu',None), ('coleslaw-options.json','options','36056938')]:
            response_body(fixture(name), endpoint(CONTEXT,kind,item),kind)

    def test_http_200_error_and_envelope_failures(self):
        w = fixture('coleslaw-options.json'); url = endpoint(CONTEXT,'options','36056938')
        for field, value, code in [('body','{"error":"closed"}','source_application_error'), ('body','{}','unsupported_payload_shape'),
                                  ('body','[NaN]','malformed_source_json'), ('status',403,'source_http_error'),
                                  ('content_type','text/html','source_content_type'),('url','https://example.org/','response_destination_mismatch')]:
            x = dict(w); x[field] = value
            with self.assertRaises(EatStreetError) as e: response_body(x,url,'options')
            self.assertEqual(e.exception.code,code)

    def test_unsupported_and_preview(self):
        with self.assertRaises(EatStreetError): require_supported('delivery')
        with self.assertRaises(EatStreetError): require_supported(schema='v3')
        with self.assertRaises(EatStreetError): canonical_url('https://eatstreet.com/fish-station-south-fort-st')
        with self.assertRaises(EatStreetError): verify_fulfillment(CONTEXT, {'accepted': False}, {}, started_at='2026-11-17T10:00:00+00:00',finished_at='2026-11-17T10:00:01+00:00')

if __name__ == '__main__': unittest.main()
