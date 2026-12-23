from copy import deepcopy
from pathlib import Path
import json
import pytest
from ezordernow_data import *

F = Path(__file__).with_name('fixtures') / 'ezordernow'
URL = 'https://www.ezordernow.com/allen-park-seafood-crafty-crab-allen-park-801884'


def source():
    return json.loads((F / 'crafty-catalog.json').read_text())


def lobster(d):
    return next(i for c in d['menu_categories'] for i in c['menu_items'] if i['id'] == 1909376)


def test_bulk_nested_inventory_options_prices_defaults_and_native_examples():
    d = source()
    c = parse_catalog(d, URL, '1884', '801884')
    assert not d['menu_items'] and len(c['categories']) == 14 and len(c['items']) == 86
    assert sum(not i['option_groups'] for i in c['items']) == 45
    assert sum(len(i['option_groups']) for i in c['items']) == 138
    item = next(i for i in c['items'] if i['id'] == '1909376')
    size = next(g for g in item['option_groups'] if g['id'] == '784611')
    paid = next(o for o in size['choices'] if o['id'] == '8274233')
    assert item['price_cents'] + paid['price_delta_cents'] == 4299
    assert size['choices'][0]['is_default'] and size['choices'][0]['price_delta_cents'] == 0
    assert size['min_select'] == size['max_select'] == 1
    optional = next(g for g in item['option_groups'] if g['id'] == '784607')
    assert not optional['required'] and optional['min_select'] == 0 and optional['max_select'] is None
    assert optional['raw_rules']['limit_quantity'] == 0
    two = next(i for i in c['items'] if i['id'] == '1909439')
    assert two['option_groups'][0]['max_select'] == 2
    assert two['option_groups'][0]['min_select'] == 1
    assert all(i['quantity'] == 0 and i['status'] == 1 for i in c['items'])
    assert completion(c)['successful'] == 86 and not completion(c)['restaurant_complete']


@pytest.mark.parametrize('change', [
    lambda d: d.update(id=1885),
    lambda d: d.update(merchant_id=12345),
    lambda d: d['restaurant_custom'].update(url_name='foreign'),
    lambda d: d['menu_categories'].append(deepcopy(d['menu_categories'][0])),
    lambda d: d['menu_categories'][1]['menu_items'].append(deepcopy(lobster(d))),
    lambda d: lobster(d).update(menu_category_id=999999),
    lambda d: lobster(d).update(menu_option_labels=None),
    lambda d: lobster(d)['menu_option_labels'][0]['pivot'].update(menu_item_id=999999),
    lambda d: lobster(d)['menu_option_labels'][0]['menu_options'][0].update(menu_option_label_id=999),
    lambda d: lobster(d)['menu_option_labels'][0]['menu_options'].append(deepcopy(lobster(d)['menu_option_labels'][0]['menu_options'][0])),
    lambda d: d['menu_categories'][0].update(monday='not-json'),
    lambda d: d['menu_categories'][0].update(monday='[["99:00:00","12:00:00"]]'),
    lambda d: d['menu_categories'][0].update(monday_from='yesterday'),
    lambda d: d.update(menu_categories=[]),
    lambda d: lobster(d).update(price=True),
    lambda d: lobster(d)['menu_option_labels'][0].update(menu_option_id=999999999),
    lambda d: d.update(menu_items=[deepcopy(lobster(d))]),
    lambda d: lobster(d).update(description={'unknown': 'schema'}),
    lambda d: lobster(d)['menu_option_labels'][0]['menu_options'][0].update(is_default=True),
])
def test_rejects_malformed_scope_arrays_references_and_schedules(change):
    d = source()
    change(d)
    with pytest.raises(EzOrderNowError):
        parse_catalog(d, URL, '1884', '801884')


@pytest.mark.parametrize('change,reason', [
    (lambda g: g.update(input_type=7), 'unsupported_input_type'),
    (lambda g: g.update(modifier_type=7), 'unverified_modifier_type'),
    (lambda g: g.update(status=7), 'unverified_group_status'),
    (lambda g: g['menu_options'][0].update(price=-100), 'unverified_negative_modifier_price'),
])
def test_unrecognized_material_rules_preserve_graph_but_prevent_success(change, reason):
    d = source()
    change(lobster(d)['menu_option_labels'][0])
    c = parse_catalog(d, URL)
    i = next(i for i in c['items'] if i['id'] == '1909376')
    assert not i['options_captured'] and reason in i['unsupported_reasons']
    assert completion(c)['successful'] < 86 and not completion(c)['served_menu_complete']


def test_confirmed_optionless_and_unknown_quantity_status_are_separate():
    d = source()
    first = d['menu_categories'][0]['menu_items'][0]
    assert first['menu_option_labels'] == []
    first['status'] = 0
    c = parse_catalog(d, URL)
    i = next(i for i in c['items'] if i['id'] == str(first['id']))
    assert i['options_captured'] and i['status'] == 0 and i['quantity'] == 0
    assert c['categories'][0]['declared_schedule']['monday']['intervals'] == [['12:00:00', '22:00:00']]
    assert c['categories'][0]['declared_schedule']['monday']['legacy'] == {'from': None, 'to': None}
