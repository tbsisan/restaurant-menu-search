import copy
import gzip
import json
from pathlib import Path

import pytest

from owner_contract import OwnerError, verify_fulfillment
from owner_menu_data import choose_location, decode_astro, location_listing, normalize_graph, parse_menu, unpack

FIXTURES = Path(__file__).parent / 'fixtures' / 'owner-v1'


def fixture(name):
    with gzip.open(FIXTURES / (name + '.json.gz'), 'rt') as source:
        return json.load(source)


def menu_source(name):
    source = fixture(name)
    return unpack(source)[2]['allBrandMenusByLocation'][0]['menus'][0]


def parsed(name):
    source = fixture(name)
    return parse_menu(source, location=location_listing(unpack(source)[1])[0])


def test_mi_pueblo_location_matching_and_taco_native_prices():
    source = fixture('mi-pueblo')
    rows = location_listing(unpack(source)[1])
    assert len(rows) == 4
    assert choose_location(rows, address='7278 Dix Street', city='Detroit')['location_id'] == 'rZYplXUwBCkY'
    wrong = choose_location(rows, address='7271 Dix St', city='Detroit')
    with pytest.raises(OwnerError, match='selected location absent'):
        parse_menu(source, location=wrong)
    menu = parsed('mi-pueblo')
    assert len(menu['items']) == len(menu['eligible_item_ids']) == 111
    assert sum(len(category['item_ids']) for category in menu['categories']) == 112
    taco = next(row for row in menu['items'] if row['name'] == 'Taco Dinner')
    assert taco['price_cents'] == 990 and taco['display_price_cents'] == 990
    assert taco['options_complete']
    groups = [menu['modifier_groups'][key] for key in taco['group_ids']]
    assert [group['minimum'] for group in groups] == [1, 1, 1, 0]
    assert [group['maximum'] for group in groups] == [1, 1, 1, None]
    choices = [menu['modifier_choices'][key] for key in groups[1]['choice_ids']]
    assert any(choice['additive_price_cents'] == 0 for choice in choices)
    assert next(choice for choice in choices if choice['name'].startswith('Cabeza'))['additive_price_cents'] == 150
    optionless = next(item for item in menu['items'] if item['name'] == 'Chicharrones')
    assert optionless['group_ids'] == [] and optionless['options_complete']


def test_pizza_nested_groups_and_declared_weekday_restriction():
    menu = parsed('pizza-connect')
    assert len(menu['items']) == 121
    assert len(menu['modifier_groups']) == 229
    assert len(menu['modifier_choices']) == 1037
    grinder = next(item for item in menu['items'] if item['name'] == 'BBQ Chicken Grinder')
    assert grinder['price_cents'] == 799 and grinder['options_complete']
    size, combo, *_ = [menu['modifier_groups'][key] for key in grinder['group_ids']]
    half, whole = [menu['modifier_choices'][key] for key in size['choice_ids']]
    assert (half['additive_price_cents'], whole['additive_price_cents']) == (0, 400)
    extra = menu['modifier_groups'][whole['child_group_ids'][0]]
    assert menu['modifier_choices'][extra['choice_ids'][0]]['additive_price_cents'] == 300
    drink, = menu['modifier_choices'][combo['choice_ids'][0]]['child_group_ids']
    assert menu['modifier_groups'][drink]['minimum'] == 1
    deal = next(cat for cat in menu['categories'] if cat['name'] == 'Monday - Thursday Deal')
    assert deal['declared_hours']['thursday']['open'] and not deal['declared_hours']['friday']['open']
    taco_pizza = next(row for row in menu['items'] if row['name'] == 'Taco Pizza')
    assert taco_pizza['price_cents'] == 0 and taco_pizza['display_price_cents'] == 1199
    assert taco_pizza['options_complete'] and all(row['options_complete'] for row in menu['items'])
    topping_group = next(menu['modifier_groups'][key] for key in taco_pizza['group_ids']
                         if menu['modifier_groups'][key]['name'] == 'Toppings')
    pepperoni = menu['modifier_choices'][topping_group['choice_ids'][0]]
    portions = pepperoni['topping_portions']
    assert portions['price_mode'] == 'replaces_choice_charge'
    assert pepperoni['additive_price_cents'] == 199
    assert [row['price_cents'] for row in portions['choices']] == [199, 100, 100]


def test_unknown_tags_and_incomplete_price_rules():
    with pytest.raises(OwnerError, match='unsupported Astro tag'):
        decode_astro([99, {}])
    with pytest.raises(OwnerError, match='malformed Astro'):
        decode_astro([False, None])
    source = menu_source('mi-pueblo')
    item = source['items'][0]
    assert not item['modifierSets']
    item['variationGroups'] = [{'newFormat': 'unknown'}]
    assert not normalize_graph(source)['items'][0]['options_complete']


def test_duplicate_missing_and_recursive_references_are_rejected():
    source = menu_source('mi-pueblo')
    duplicate = copy.deepcopy(source)
    duplicate['items'].append(duplicate['items'][0])
    with pytest.raises(OwnerError, match='duplicate source ID'):
        normalize_graph(duplicate)
    missing = copy.deepcopy(source)
    missing['items'][0]['modifierSets'] = ['missing']
    with pytest.raises(OwnerError, match='broken or duplicate reference'):
        normalize_graph(missing)
    group = source['modifierSets'][0]
    target = next(choice for choice in source['modifiers'] if choice['id'] == group['modifiers'][0])
    target['modifierSets'] = [group['id']]
    with pytest.raises(OwnerError, match='recursive modifier group cycle'):
        normalize_graph(source)


def test_exact_pickup_and_explicit_source_limits():
    identity = parsed('pizza-connect')['identity']
    time = '2026-11-19T13:00:00-05:00'
    observed = {'mode': 'pickup', 'kind': 'scheduled', 'accepted_at': time,
                'location_id': identity['location_id'], 'street_address': identity['street_address']}
    assert verify_fulfillment(observed, identity, time)['time_specific_inventory_verified'] is False
    with pytest.raises(OwnerError, match='pickup_time_mismatch'):
        verify_fulfillment(observed, identity, '2026-11-19T13:15:00-05:00')
    with pytest.raises(OwnerError, match='unsupported_order_mode'):
        verify_fulfillment(dict(observed, mode='delivery'), identity)


def test_joes_catering_extras_do_not_count_as_pickup_inventory():
    menu = parsed('joes-west-hollywood')
    assert len(menu['items']) == len(menu['eligible_item_ids']) == 105
    extras = set(menu['unscoped_location_item_ids'])
    assert {row['item_id'] for row in menu['unlisted_items']} == extras and all(row['name'] and row['price_cents'] for row in menu['unlisted_items'])
    assert len(extras) == 17 and not extras.intersection(menu['eligible_item_ids'])
    knots = next(item for item in menu['items'] if item['name'] == 'Garlic Knots (6)')
    assert knots['group_ids'] == [] and knots['options_complete'] and knots['price_cents'] == 450
