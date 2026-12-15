"""Resolve Toast modifier IDs independently of the displayed menu category."""
import json
import uuid

import pytest

import toast_options_api as api
from toast_test_support import inventory_snapshot


def guid():
    return str(uuid.uuid4())


def context_for(item, request_ids, *, foreign=False):
    restaurant = guid()
    query = json.dumps({'input': {'restaurantGuid': guid() if foreign else restaurant}})
    state = {
        'ROOT_QUERY': {
            'restaurantV2': {'__typename': 'Restaurant', 'shortUrl': 'sample', 'guid': restaurant},
            'paginatedMenuItems:' + query: {'menus': [{'__ref': 'Menu:1'}]},
        },
        'Menu:1': {'__typename': 'Menu', 'groups': [
            {'__typename': 'MenuGroup', 'guid': item['section_id'], 'items': [
                {'__typename': 'MenuItem', 'guid': item['item_id'], 'itemGroupGuid': value}
                for value in request_ids
            ]},
            {'__typename': 'MenuGroup', 'guid': guid(), 'items': [
                {'__typename': 'MenuItem', 'guid': item['item_id'], 'itemGroupGuid': guid()}
            ]},
        ]},
    }
    snap = inventory_snapshot([item], 'https://fixture.example/order/sample')
    return api.parse_context({**snap, 'ordering_state': json.dumps(state), 'session_id': 'test'})


def test_distinct_ordering_group_is_used_by_both_requests_only():
    item = {'item_id': guid(), 'section': 'Mains', 'section_id': guid()}
    request_id = guid()
    ctx = context_for(item, [request_id, request_id])
    details, menu = api.request_body(api.item_target(ctx, item))
    assert details['variables']['input']['itemGroupGuid'] == request_id
    assert menu['variables']['input']['menuGroupGuid'] == request_id
    assert ctx.item_groups[item['item_id']][0]['group_id'] == item['section_id']


def test_foreign_restaurant_cannot_override_displayed_group():
    item = {'item_id': guid(), 'section': 'Mains', 'section_id': guid()}
    ctx = context_for(item, [guid()], foreign=True)
    assert api.item_target(ctx, item)['group_id'] == item['section_id']


@pytest.mark.parametrize('request_ids', [[guid(), guid()], ['invalid']])
def test_invalid_or_ambiguous_request_group_fails_before_fetch(request_ids):
    item = {'item_id': guid(), 'section': 'Mains', 'section_id': guid()}
    with pytest.raises(api.OptionsCaptureError, match='item_group_missing_or_ambiguous'):
        api.item_target(context_for(item, request_ids), item)
