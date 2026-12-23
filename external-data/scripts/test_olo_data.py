from copy import deepcopy
import json
from pathlib import Path

import pytest

from olo_data import OloError, parse_catalog, parse_detail

FIXTURES = Path(__file__).with_name('fixtures') / 'olo'


def source(name):
    return json.loads((FIXTURES / name).read_text())


def catalog(packet=None):
    return parse_catalog(packet or source('catalog.json'), slug='logans-roadhouse-372', vendor_id='73003')


def test_observed_catalog_and_recursive_graph():
    cat = catalog()
    assert len(cat['categories']) == 22
    assert len(cat['items']) == 238
    assert len(cat['most_ordered']) == 10
    assert sum(product['disabled'] for product in cat['items']) == 8
    assert sum(product['group_ids'] == [] for product in cat['items']) == 125
    products = {product['id']: product for product in cat['items']}
    assert products['55611604']['price_cents'] == 2069
    detail = parse_detail(products['55611604'], source('sirloin-options.json'), '73003')
    assert len(detail['root_group_ids']) == 7
    assert len(detail['groups']) == 38
    assert len(detail['choices']) == 250
    wedges = [choice for choice in detail['choices'] if 'Wedge Salad' in choice['name'] and choice['price_delta_cents'] == 229]
    assert len(wedges) == 2 and wedges[0]['child_group_ids'] != wedges[1]['child_group_ids']
    rolls = products['115890862']
    assert rolls['price_cents'] == 299 and parse_detail(rolls, [], '73003')['groups'] == []
    with pytest.raises(OloError, match='missing_option_evidence'):
        parse_detail({**rolls, 'group_ids': None}, [], '73003')


def test_catalog_rejects_wrong_handoff_and_vendor():
    packet = source('catalog.json')
    packet['key'][2]['queryParams']['handoffMode'] = 'Delivery'
    with pytest.raises(OloError, match='unsupported_handoff'):
        catalog(packet)
    with pytest.raises(OloError, match='wrong_vendor'):
        parse_catalog(source('catalog.json'), slug='logans-roadhouse-372', vendor_id='1')


@pytest.mark.parametrize('damage, expected', [
    ('missing', 'unresolved_option_group'), ('wrong_vendor', 'wrong_query_scope'),
    ('conflict', 'conflicting_duplicate_row'), ('cycle', 'option_graph_cycle_or_depth'),
])
def test_recursive_graph_rejects_invalid_evidence(damage, expected):
    product = next(p for p in catalog()['items'] if p['id'] == '55611604')
    packets = source('sirloin-options.json')
    if damage == 'missing':
        packets.pop()
    elif damage == 'wrong_vendor':
        packets[1]['key'][1] = '42'
    elif damage == 'conflict':
        packets.append(deepcopy(packets[0]))
        packets[-1]['data']['optionGroups'][0]['description'] = 'Changed'
    elif damage == 'cycle':
        group = packets[0]['data']['optionGroups'][0]
        cid = group['choices'][0]
        choice = next(c for c in packets[0]['data']['choices'] if c['id'] == cid)
        choice['optionGroups'] = [group['id']]
    with pytest.raises(OloError, match=expected):
        parse_detail(product, packets, '73003')


def test_identical_public_query_overlap_is_deduplicated_but_nested_hint_must_resolve():
    product = next(p for p in catalog()['items'] if p['id'] == '55611604')
    options = source('sirloin-options.json')
    assert parse_detail(product, [*options, deepcopy(options[0])], '73003') == parse_detail(product, options, '73003')
    group = next(g for g in options[0]['data']['optionGroups'] if g.get('hasNestedGroups') is True)
    for choice in options[0]['data']['choices']:
        if choice['id'] in group['choices']:
            choice.pop('optionGroups', None)
    with pytest.raises(OloError, match='declared_nested_groups_missing'):
        parse_detail(product, options, '73003')


def test_native_coverage_price_arithmetic_and_distinct_walker_identity():
    from olo_browser import verify_native

    evidence = source('native-broadened.json')
    product = next(p for p in catalog()['items'] if p['id'] == '55611604')
    salad = evidence['southgate']
    detail = parse_detail(product, source('sirloin-options.json'), '73003')
    prices = {c['name']: c['price_delta_cents'] for c in detail['choices']}
    assert salad['paid']['checked']
    assert salad['paid']['configured_cents'] == product['price_cents'] + prices['Texas Spicy']
    assert salad['nested_native_total_cents'] == product['price_cents'] + sum(prices[n] for n in salad['nested_checked_labels'])
    defaults = {c['name'] for c in detail['choices'] if c['default']}
    assert 'Made In-House Ranch' in set(salad['nested_checked_labels']) & defaults
    assert set(salad['native_disabled_choices']) <= {c['name'] for c in detail['choices'] if c['disabled']}

    walker = evidence['walker']
    cat = parse_catalog(walker['catalog'], slug='logans-roadhouse-393', vendor_id='73024')
    rolls, = cat['items']
    verify_native(walker['native'], {'source_url': 'https://orders.logansroadhouse.com/menu/logans-roadhouse-393?handoff=counterpickup'},
                  cat['vendor'], rolls['id'])
    assert rolls['price_cents'] == walker['baseline_price_cents'] == 299
    assert rolls['id'] != '115890862' and rolls['group_ids'] == []
