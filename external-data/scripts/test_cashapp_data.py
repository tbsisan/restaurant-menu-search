import copy
import json
from pathlib import Path
import unittest
from cashapp_data import extract_catalog, decode_source, decode_packet
from cashapp_contract import CashAppError

FIXTURES = Path(__file__).with_name('fixtures') / 'cashapp'


class CashAppDataTests(unittest.TestCase):
    def setUp(self):
        self.packet = json.loads((FIXTURES / 'catalog-no-cookies.json').read_text())
        self.source = json.loads(self.packet['body'])
        self.result = extract_catalog(self.source)

    def item(self, name):
        return next(i for i in self.result['items'].values() if i['title'] == name)

    def raw(self, name):
        return next(e['food_item'] for e in self.source['catalog']['entries'].values()
            if e.get('food_item', {}).get('detail', {}).get('name') == name)

    def rejected(self, code):
        with self.assertRaises(CashAppError) as e: extract_catalog(self.source)
        self.assertEqual(e.exception.code, code)

    def test_fixture_counts_and_native_soup(self):
        self.assertEqual(self.result['counts'], {'categories': 10, 'items': 51, 'entries': 51, 'variations': 61})
        soup = self.item('Lemon Rice Soup Cup')
        self.assertEqual([(v['name'], v['price_money']['amount']) for v in soup['variants']], [('Cup', 399), ('Bowl', 499)])
        self.assertTrue(all(v['price_kind'] == 'complete' and v['default'] is None for v in soup['variants']))
        self.assertFalse(self.result['warnings'])

    def test_cake_empty_is_known(self):
        cake = self.item('Carrot Cake')
        self.assertEqual(cake['options_state'], 'empty')
        self.assertEqual(cake['price_money'], {'amount': 399, 'currency_code': 'USD'})

    def test_wings_native_variants(self):
        wings = self.item('Chicken Wings')
        self.assertEqual([v['price_money']['amount'] for v in wings['variants']], [799, 999, 1399])
        self.assertEqual(wings['modifier_groups'][0]['max_selections'], 2)
        self.assertEqual(wings['variants'][2]['name'], '12 PC')

    def test_philly_nested_additive(self):
        philly = self.item('Philly Steak'); combo = philly['modifier_groups'][0]['choices'][0]
        self.assertEqual(combo['price_money']['amount'], 499)
        self.assertEqual(combo['price_kind'], 'additive')
        self.assertEqual([g['name'] for g in combo['nested_groups']], ['Sub Fries with', 'Drinks'])
        self.assertEqual(combo['nested_groups'][0]['choices'][0]['price_money']['amount'], 150)
        self.assertTrue(philly['modifier_groups'][2]['allow_quantities'])

    def test_missing_options_is_not_empty(self):
        del self.raw('Carrot Cake')['modifier_list_configs']; self.rejected('missing_options')

    def test_missing_option_reference(self):
        self.source['catalog']['option_values'].clear(); self.rejected('missing_option_reference')

    def test_conflicting_reference(self):
        next(iter(self.source['catalog']['modifier_lists'].values()))['token'] = 'CALIL_wrong'
        self.rejected('conflicting_reference')

    def test_cycle(self):
        config = self.raw('Philly Steak')['modifier_list_configs'][0]
        group = self.source['catalog']['modifier_lists'][config['modifier_list_token']]
        group['select_from_list']['modifiers'][0]['nested_modifier_lists'] = [{
            'token': group['token'], 'name': 'cycle', 'min_selections': 0, 'max_selections': 1,
            'allow_quantities': False, 'modifiers': []}]
        self.rejected('modifier_cycle')

    def test_unknown_group(self):
        group = next(iter(self.source['catalog']['modifier_lists'].values()))
        group['future_renderer'] = {};self.rejected('unsupported_group_type')

    def test_unknown_option_renderer(self):
        self.raw('Chicken Wings')['detail']['item_options_configs'][0]['renderer'] = 'NEW'
        self.rejected('unsupported_option_renderer')

    def test_positive_defaults_preserved(self):
        group = next(iter(self.source['catalog']['modifier_lists'].values()))
        group['select_from_list']['modifiers'][0]['selected_by_default'] = True
        result = extract_catalog(self.source)
        self.assertTrue(any(c['selected_by_default'] for i in result['items'].values() for g in i['modifier_groups'] for c in g['choices']))

    def test_invalid_money(self):
        self.raw('Carrot Cake')['variations'][0]['price']['amount'] = 3.99
        self.rejected('invalid_money')

    def test_malformed(self):
        for value in ['nope', '{}', '[]', '{"catalog":{},{"x":1}}']:
            with self.assertRaises(CashAppError): extract_catalog(value)
        with self.assertRaises(CashAppError): decode_source('{"catalog":{},"catalog":{}}')

    def test_non_json(self):
        self.packet['content_type'] = 'application/x-protobuf'
        with self.assertRaises(CashAppError): decode_packet(self.packet)

    def test_unknown_availability_and_nonterminal_are_partial(self):
        self.raw('Carrot Cake')['availability'] = 'NEW_STATE'
        self.source['catalog']['page_info'] = {'has_more': True, 'page_cursor': 'opaque'}
        result = extract_catalog(self.source)
        self.assertFalse(result['terminal']); self.assertIn('unsupported_pagination_cursor', result['warnings'])

    def test_changes_at_not_revision(self):
        self.source['catalog']['changes_at'] += 100
        self.assertEqual(self.result['graph_signature'], extract_catalog(self.source)['graph_signature'])

    def test_parse_cashapp_menu_worker_capture_and_load_menu(self):
        import sys
        import tempfile
        root = Path(__file__).resolve().parents[2]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from parse_cashapp_menu import parse_cashapp_document
        from menu_matcher.adapters import load_menu
        from menu_matcher.engine import option_text

        worker_capture = {
            'schema_version': 1,
            'platform': 'cashapp',
            'source_schema': 'cashapp-local-catalog-v1',
            'source_url': 'https://cash.app/$banginburgermore',
            'status': 'complete',
            'complete': True,
            'context': {'order_mode': 'pickup'},
            'fulfillment': {'status': 'verified_pickup', 'order_mode': 'pickup'},
            'coverage': self.result['counts'],
            'menu_sections': self.result['menu_sections'],
        }
        parsed = parse_cashapp_document(worker_capture, response_path='synthetic.json')
        self.assertIn('option_groups_table', parsed)
        self.assertNotIn('items', parsed)
        self.assertEqual(parsed['counts']['categories'], 10)
        self.assertEqual(parsed['counts']['items'], 51)
        self.assertLess(len(parsed['option_groups_table']), parsed['counts']['option_group_refs'])

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / 'parsed.json'
            out_path.write_text(json.dumps(parsed), encoding='utf-8')
            loaded = load_menu(out_path, 'bangin-burger', 'cashapp')
        self.assertEqual(len(loaded), 51)
        self.assertTrue(all(item.fulfillment == 'pickup' for item in loaded))
        self.assertTrue(all(item.price_cents is not None and item.price_cents > 0 for item in loaded))

        by_name = {item.name: item for item in loaded}
        self.assertEqual(by_name['Carrot Cake'].price_cents, 399)
        self.assertEqual(by_name['Carrot Cake'].options, [])
        soup = by_name['Lemon Rice Soup Cup']
        self.assertEqual(soup.price_cents, 399)
        self.assertIn('Bowl', option_text(soup.options))
        philly = by_name['Philly Steak']
        philly_opt_text = option_text(philly.options)
        self.assertIn('Sub Fries with', philly_opt_text)
        self.assertIn('Drinks', philly_opt_text)

        # Also verify raw packet input and legacy DOM input work.
        from_packet = parse_cashapp_document(self.packet)
        self.assertEqual(from_packet['counts']['items'], 51)
        legacy = parse_cashapp_document({'result': [{'section': 'Mains', 'name': 'Burger', 'price': '$8.99'}]})
        self.assertEqual(len(legacy['menu_sections']), 1)
        self.assertEqual(legacy['menu_sections'][0]['items'][0]['title'], 'Burger')


if __name__ == '__main__': unittest.main()
