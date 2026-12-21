import gzip
import json
from pathlib import Path

import pytest

from chownow_contract import ChowNowError, local_time, storefront, validate_request, verify_restaurant
from chownow_menu_data import parse_menu

FIXTURES = Path(__file__).parent / 'fixtures' / 'chownow-v1'


def fixture(name):
    with gzip.open(FIXTURES / (name + '.json.gz'), 'rt') as source:
        return json.load(source)


def source():
    return fixture('menu-marketplace')['body']


def test_probe_graph_matches_saved_native_examples():
    graph = parse_menu(source())
    items = {item['item_id']: item for item in graph['items']}
    native = json.loads((FIXTURES / 'native-comparisons.json').read_text())
    assert len(items) == len(graph['eligible_item_ids']) == native['logical_products']
    assert len(graph['popular_item_ids']) == native['native_cards'] - len(items)
    assert len(graph['modifier_groups']) == 101
    assert len(graph['modifier_choices']) == 1066
    ranch = items[native['ranch']['id']]
    pizza = items[native['pizza']['id']]
    bread = items[native['breadsticks']['id']]
    assert ranch['optionless'] and ranch['options_complete'] and ranch['price_cents'] == 120
    assert pizza['price_cents'] == 2099 and len(pizza['group_ids']) == 8
    choices = graph['modifier_choices']
    pizza_groups = [graph['modifier_groups'][key] for key in pizza['group_ids']]
    pepperoni = {choices[key]['additive_price_cents'] for group in pizza_groups for key in group['choice_ids']
                 if choices[key]['name'] == 'Pepperoni'}
    assert 0 in pepperoni and 299 in pepperoni
    assert {variant['size']: variant['price_cents'] for variant in bread['variants']} == native['breadsticks']['sizes']
    assert next(v for v in bread['variants'] if v['item_id'] == bread['default_variant_id'])['size'] == 'Small'
    assert pizza['options_complete']
    assert any(group['maximum'] is None and group['limit_status'] == 'no_announced_maximum'
               for group in pizza_groups)


@pytest.mark.parametrize('mutation, match', [
    (lambda b: b['menu_categories'][0]['items'][0].update(modifier_categories=['missing']), 'conflicting item'),
    (lambda b: b['modifier_categories'][0].update(modifiers=['missing']), 'broken or duplicate modifiers'),
    (lambda b: b['modifier_categories'][0].update(min_qty=-1), 'invalid modifier bounds'),
    (lambda b: b['modifiers'][0].update(price=0.001), 'invalid price'),
    (lambda b: b['modifiers'][0].update(child_groups=['x']), 'unrecognized modifier fields'),
    (lambda b: b['menu_categories'][-1]['items'][-1].pop('modifier_categories'), 'invalid modifier_categories'),
])
def test_invalid_graph_rejected(mutation, match):
    body = source()
    mutation(body)
    with pytest.raises(ChowNowError, match=match):
        parse_menu(body)


def test_unknown_variant_and_closed_current_response_fail_explicitly():
    body = source()
    parent = next(item for category in body['menu_categories'] for item in category['items'] if item['is_meta'])
    parent['meta_item_details']['serving_size_group']['default_id'] = 'missing'
    for category in body['menu_categories']:
        for item in category['items']:
            if item['id'] == parent['id']:
                item.update(parent)
    with pytest.raises(ChowNowError, match='broken default'):
        parse_menu(body)
    with pytest.raises(ChowNowError, match='empty_preview'):
        parse_menu(fixture('menu-default')['body'])


def test_version_and_restaurant_local_time():
    packet = fixture('menu-marketplace')
    legacy = fixture('menu-unversioned-control')
    target = storefront('https://www.chownow.com/order/17390/locations/24865?cn_channel=google_cn_marketplace')
    identity = verify_restaurant(target, fixture('restaurant')['body'], street='37135 Willow Road',
                                 city='New Boston', timezone='America/Detroit')
    assert local_time('202611171115', identity['timezone']).isoformat() == '2026-11-17T11:15:00-05:00'
    validate_request(identity, {'headers': packet['request_headers'], 'url': packet['requested_url']}, '202611171115')
    with pytest.raises(ChowNowError, match='wrong_api_version_or_channel'):
        validate_request(identity, {'headers': legacy['request_headers'], 'url': legacy['requested_url']}, '202611171115')
    assert packet['body']['id'] != legacy['body']['id']
    with pytest.raises(ChowNowError, match='ambiguous_pickup_time'):
        local_time('202611010130', 'America/Detroit')


def test_required_null_maximum_is_no_announced_maximum():
    body = source()
    body['modifier_categories'][0]['max_qty'] = None
    graph = parse_menu(body)
    assert graph['modifier_groups'][body['modifier_categories'][0]['id']]['limit_status'] == 'no_announced_maximum'
    assert all(item['options_complete'] for item in graph['items'])


def test_accepted_time_fixtures_keep_breakfast_inventory_separate():
    breakfast = parse_menu(fixture('honolulu-direct-breakfast'))
    dinner = parse_menu(fixture('honolulu-direct-dinner'))
    assert len(breakfast['eligible_item_ids']) == 208
    assert len(dinner['eligible_item_ids']) == 184
    assert any('Breakfast' in category['name'] for category in breakfast['categories'])
    assert not any('Breakfast' in category['name'] for category in dinner['categories'])
    assert all(choice['is_taxable'] is None for choice in dinner['modifier_choices'].values())
    assert not any(choice['is_default'] for choice in dinner['modifier_choices'].values())
