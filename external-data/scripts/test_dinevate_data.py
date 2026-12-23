from copy import deepcopy
from pathlib import Path
from decimal import Decimal, ROUND_FLOOR
import pytest
from dinevate_data import *
from test_dinevate_contract import URL

F = Path(__file__).with_name('fixtures') / 'dinevate'


def graph():
    return document_graph((F / 'catalog.html').read_text(), URL)


def encode(stream):
    return '<script>self.__next_f.push(' + json.dumps([1, stream]) + ')</script>'


def test_real_fixture_graph_and_native_prices():
    cat = parse_catalog(graph(), URL)
    assert len(cat['items']) == 73 and len(cat['categories']) == 10
    assert sum(len(i['option_groups']) for i in cat['items']) == 172
    assert sum(not i['option_groups'] for i in cat['items']) == 7
    item = next(i for i in cat['items'] if i['name'] == 'B.L.T.')
    groups = {g['name']: g for g in item['option_groups']}
    assert groups['Portion']['max_selected'] == 1
    assert groups['Portion']['source_limits']['max'] == 3
    half = groups['Portion']['choices'][0]
    cheese = next(c for c in groups['Extras']['choices'] if c['name'] == 'Extra Cheese')
    assert item['price_cents'] + half['price_delta_cents'] == 940
    assert item['price_cents'] + half['price_delta_cents'] + cheese['price_delta_cents'] == 1090
    assert all(c['included'] and c['is_default'] is None for c in groups['Remove Ingredients']['choices'])
    assert item['price_basis'] == 'ordering_adjusted'
    assert all(c['is_default'] is None for c in groups['Portion']['choices'])


def test_availability_only_ids_preserved_and_missing_stays_unknown():
    cat = parse_catalog(graph(), URL)
    av = strict_json((F / 'availability.json').read_text())
    result = reconcile(cat, av)
    assert len(result['availability_only_items']) == 2
    assert all(not r['available'] for r in result['availability_only_items'])
    assert not result['availability_missing_items']
    pid = av['items'].pop()['id']
    missing = reconcile(cat, av)
    assert pid in missing['availability_missing_items'] or len(missing['availability_only_items']) == 1
    av['items'].append(av['items'][0])
    with pytest.raises(DinevateError, match='duplicate_availability'):
        reconcile(cat, av)


def test_length_framing_handles_utf8_and_embedded_newlines_and_chunk_boundaries():
    text = 'hello\njalapeño'
    stream = 'a:T' + format(len(text.encode()), 'x') + ',' + text + 'b:{"description":"$a"}\n'
    html = encode(stream[:8]) + encode(stream[8:])
    records = flight_records(html)
    assert resolve_graph('$b', records)['description'] == text
    with pytest.raises(DinevateError):
        flight_records(encode('a:Tff,short'))


@pytest.mark.parametrize('stream', ['a:{}\na:{}\n', 'a:{broken}\n', 'a:{}', 'broken'])
def test_malformed_frames_fail(stream):
    with pytest.raises(DinevateError):
        flight_records(encode(stream))


@pytest.mark.parametrize('value,records', [('$a', {}), ('$a', {'a': '$a'}), ('$a', {'a': {'x': '$b'}, 'b': '$a'}), ('$L0', {}), ('$a', {'a': {'__unsupported_flight_record__': 'I['}})])
def test_unresolved_cycles_and_unsupported_reference_encodings(value, records):
    with pytest.raises(DinevateError):
        resolve_graph(value, records)


def test_wrong_location_stale_bootstrap_and_maintenance_cannot_succeed():
    with pytest.raises(DinevateError):
        document_graph((F / 'catalog.html').read_text(), URL.replace('cml9weet90001acbk2kqovmhl', 'foreign'))
    with pytest.raises(DinevateError):
        flight_records((F / 'maintenance.html').read_text())
    g = graph()
    g['menus'][0]['restaurantId'] = 'foreign'
    with pytest.raises(DinevateError):
        parse_catalog(g, URL)


def test_missing_options_not_optionless_and_unexpanded_rules_remain_partial():
    g = graph()
    i = g['menus'][0]['sections'][0]['items'][0]
    i.pop('dishOptions')
    with pytest.raises(DinevateError, match='options'):
        parse_catalog(g, URL)
    g = graph()
    i = next(i for s in g['menus'][0]['sections'] for i in s['items'] if i['name'] == 'B.L.T.')
    i['dishOptions'][0]['choices'].pop('nestedDishOptions')
    cat = parse_catalog(g, URL)
    assert next(x for x in cat['items'] if x['id'] == i['id'])['supported']
    i['dishOptions'][0]['choices']['nestedDishOptions'] = [{'conditional': 'unverified'}]
    cat = parse_catalog(g, URL)
    assert 'unverified_nested_options' in next(x for x in cat['items'] if x['id'] == i['id'])['option_groups'][0]['unsupported_reasons']


def test_conflicting_identity_unknown_quantity_and_source_price_precision():
    g = graph()
    i = g['menus'][0]['sections'][0]['items'][0]
    i['price'] = '1.001'
    with pytest.raises(DinevateError, match='price'):
        parse_catalog(g, URL)
    g = graph()
    i = next(i for s in g['menus'][0]['sections'] for i in s['items'] if i['name'] == 'B.L.T.')
    i['dishOptions'][0]['additionalInfo']['isChoiceQuantity'] = True
    cat = parse_catalog(g, URL)
    assert not next(x for x in cat['items'] if x['id'] == i['id'])['supported']


def test_price_adjustment_examples_are_crosschecks_never_reapplied():
    raw = strict_json((F / 'blt-unadjusted.json').read_text())
    adjusted = strict_json((F / 'blt-ordering.json').read_text())
    r = {c['id']: c for g in raw['dishOptions'] for c in g['choices']['list']}
    expected = {c['id']: c for g in adjusted['dishOptions'] for c in g['choices']['list']}
    for cid, c in expected.items():
        assert cents(c['price']) >= cents(r[cid]['price'])
    assert cents(next(c for c in r.values() if c['name'] == 'Half')['price']) == 799
    assert cents(next(c for c in expected.values() if c['name'] == 'Half')['price']) == 940
    cat = parse_catalog(graph(), URL)
    assert next(i for i in cat['items'] if i['name'] == 'B.L.T.')['option_groups'][0]['choices'][0]['price_delta_cents'] == 940
    proof = strict_json((F / 'price-adjustment-crosscheck.json').read_text())
    thresholds = [(Decimal(t), Decimal(v)) for t, v in proof['thresholds']]
    for example in proof['examples']:
        before = Decimal(example['raw']) * (1 + Decimal(example['adjustment_rate']) / 100)
        whole = before.to_integral_value(rounding=ROUND_FLOOR)
        rounded = whole + next((v for t, v in thresholds if before - whole < t), Decimal('.99'))
        assert rounded == Decimal(example['native_response'])


def test_observed_bootstrap_and_explicit_price_basis_conflict():
    bootstrap = '<script>(self.__next_f=self.__next_f||[]).push([0]);self.__next_f.push([2,null])</script>'
    assert flight_records(bootstrap + encode('a:{}\n')) == {'a': {}}
    with pytest.raises(DinevateError, match='price_basis'):
        parse_catalog({**graph(), 'priceBasis': 'unadjusted_source'}, URL)


def test_duplicate_json_keys_rejected():
    with pytest.raises(DinevateError):
        strict_json('{"price":1,"price":2}')


def test_observed_v2_plain_groups_requiredness_inactive_prices_and_locations():
    cat = parse_catalog(graph(), URL)
    assert all(i['supported'] for i in cat['items'])
    floats = next(i for i in cat['items'] if i['name'] == 'Floats')
    brand = next(g for g in floats['option_groups'] if g['name'] == 'Choice of brand')
    assert brand['source_limits']['min'] == 0 and brand['min_selected'] == 1
    steak = next(i for i in cat['items'] if i['name'] == 'Steak & Cheese')
    cheese = next(c for g in steak['option_groups'] for c in g['choices'] if c['name'] == 'Extra Cheese')
    assert cheese['price_delta_cents'] == 150 and cheese['size_prices']['size0'] == 1
    assert 'effective_online_visible' in steak['visibility']
    largo_url = URL.replace('cml9weet90001acbk2kqovmhl', 'cml9v9rve0002eo9n4vayisyp')
    largo = parse_catalog(strict_json((F / 'largo-graph.json').read_text()), largo_url)
    assert len(largo['items']) == 73 and all(i['supported'] for i in largo['items'])
    assert largo['restaurant']['id'] != cat['restaurant']['id']
    assert set(m['id'] for m in largo['menus']).isdisjoint(m['id'] for m in cat['menus'])
    with pytest.raises(DinevateError): canonical_url('https://www.bigzpizzamenu.com/online-order/')
