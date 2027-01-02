"""Offline cart interactions, including the pickup-only Beirut failure."""
import json
from unittest.mock import Mock

import pytest

import scrape_clover_menu
from clover_browser_interactions import BLOCKER_PROBE_JS
from clover_fulfillment import STATE_JS
from clover_order_mode import select_order_mode


@pytest.mark.parametrize('label,scheduled,requested_mode,needs_selector', [
    ('In-store pickup', 'PICKUP', 'pickup', False),
    ('In-store pickup', 'DELIVERY', 'pickup', True),
    ('Delivery', 'PICKUP', 'pickup', True),
    ('Delivery', 'DELIVERY', 'pickup', True),
    ('In-store pickup', 'PICKUP', 'delivery', True),
    ('Delivery', 'DELIVERY', 'delivery', True),
])
def test_only_verified_pickup_skips_order_type_clicks(
        tmp_path, monkeypatch, label, scheduled, requested_mode, needs_selector):
    url = 'https://fixture.cloveronline.com/menu/all'
    merchant = {'id': 'merchant1', 'slug': 'fixture', 'services': [
        {'type': 'PICKUP', 'enabled': True, 'id': 'pk', 'orderType': {'id': 'pk-type'}},
        {'type': 'DELIVERY', 'enabled': needs_selector, 'id': 'dl', 'orderType': {'id': 'dl-type'}},
    ]}
    payload = 'af:' + json.dumps({'merchant': merchant}) + '\n'
    snapshot = {'url': url, 'flight_scripts': ['self.__next_f.push(' + json.dumps([1, payload]) + ');']}
    item = {'available': True, 'price_cents': 500, 'option_groups': [], 'name': 'Soup',
            'item_id': 'item1', 'section_id': 'main'}
    # A size variant may open a variant selector. Prefer the plain item for the temporary cart.
    variant = dict(item, item_id='oysters', name='Oysters Dozen', variant={'id':'12','name':'Dozen'})
    document = {'merchant': merchant, 'items': [variant, item]}
    monkeypatch.setattr(scrape_clover_menu, 'wait_for_catalog', lambda *a, **kw: (document, snapshot))

    address = {'address1': '123 Main St', 'city': 'Detroit', 'state': 'MI', 'zip': '48201'}
    query = '123 Main St, Detroit, MI 48201'
    state = {'url': url, 'cart_items': [], 'cart_open': False, 'labels': ['Order type ' + label],
             'scheduled': {'orderType': scheduled}, 'delivery_address': address}
    client = Mock()

    def evaluate(tab, js):
        if js == STATE_JS:
            return dict(state)
        if js == BLOCKER_PROBE_JS:
            return None
        if '.pac-item' in js:
            return [query]
        assert 'getBoundingClientRect' in js
        return {'found': True, 'visible': True}

    def click(tab, selector):
        if selector == '#item-card-item1-main':
            state.update(item_title='Soup')
        elif selector == '[data-testid="restaurant-modal-add-to-cart-button"]':
            state.update(item_title=None, cart_items=[{'id': 'item1', 'quantity': 1}])
        elif selector == '[data-testid="cart-icon"]':
            state.update(cart_open=True)
        elif selector == '[data-testid="order-type-dropdown"]':
            assert needs_selector, 'A pickup-only cart may have an inactive order-type selector'
        elif selector == '[data-testid="order-type-option-PICKUP"]':
            state.update(labels=['Order type In-store pickup'], scheduled={'orderType': 'PICKUP'})
        elif selector == '[data-testid="order-type-option-DELIVERY"]':
            state.update(labels=['Order type Delivery'], scheduled={'orderType': 'DELIVERY'}, address_open=True)
        elif selector.endswith('button[type="submit"]'):
            state.update(address_open=False)
        elif selector == 'button[aria-label="Remove Soup from order"]':
            state.update(cart_items=[])
        elif selector == 'button[aria-label="Close cart"]':
            state.update(cart_open=False)
        else:
            assert selector == '.pac-item:visible >> nth=0'

    client.evaluate.side_effect = evaluate
    client.click.side_effect = click
    with select_order_mode(client, 'tab', requested_mode, url, tmp_path / 'raw.json',
                           label='fixture', pacing=None, delivery_address=query) as receipt:
        assert receipt['verified'] and receipt['mode'] == requested_mode
        assert state['cart_open'] and len(state['cart_items']) == 1
    assert not state['cart_open'] and not state['cart_items']
    selectors = [call.args[1] for call in client.click.call_args_list if 'order-type' in call.args[1]]
    assert selectors == (['[data-testid="order-type-dropdown"]',
                          f'[data-testid="order-type-option-{requested_mode.upper()}"]'] if needs_selector else [])
    if requested_mode == 'delivery':
        client._post.assert_called_once_with('/tabs/tab/type', {'selector': '#delivery_address1_input', 'text': query})


def test_geometry_probe_respects_main_scroll_container_bounds(tmp_path, monkeypatch):
    url = 'https://fixture.cloveronline.com/menu/all'
    merchant = {'id': 'merchant1', 'slug': 'fixture', 'services': [
        {'type': 'PICKUP', 'enabled': True, 'id': 'pk', 'orderType': {'id': 'pk-type'}},
    ]}
    payload = 'af:' + json.dumps({'merchant': merchant}) + '\n'
    snapshot = {'url': url, 'flight_scripts': ['self.__next_f.push(' + json.dumps([1, payload]) + ');']}
    item = {'available': True, 'price_cents': 1300, 'option_groups': [], 'name': 'Panini',
            'item_id': 'item23', 'section_id': 'food'}
    document = {'merchant': merchant, 'items': [item]}
    monkeypatch.setattr(scrape_clover_menu, 'wait_for_catalog', lambda *a, **kw: (document, snapshot))

    geometry_scripts = []
    state = {'url': url, 'cart_items': [], 'cart_open': False,
             'labels': ['Order type In-store pickup'], 'scheduled': {'orderType': 'PICKUP'}}
    client = Mock()

    def evaluate(tab, js):
        if js == STATE_JS:
            return dict(state)
        if js == BLOCKER_PROBE_JS:
            return None
        geometry_scripts.append(js)
        return {'found': True, 'visible': True}

    def click(tab, selector):
        if selector == '#item-card-item23-food':
            state.update(item_title='Panini')
        elif selector == '[data-testid="restaurant-modal-add-to-cart-button"]':
            state.update(item_title=None, cart_items=[{'id': 'item23', 'quantity': 1}])
        elif selector == '[data-testid="cart-icon"]':
            state.update(cart_open=True)
        elif selector == 'button[aria-label="Remove Panini from order"]':
            state.update(cart_items=[])
        elif selector == 'button[aria-label="Close cart"]':
            state.update(cart_open=False)

    client.evaluate.side_effect = evaluate
    client.click.side_effect = click
    with select_order_mode(client, 'tab', 'pickup', url, tmp_path / 'raw.json', label='fixture', pacing=None):
        pass
    assert len(geometry_scripts) == 1
    assert "closest('main')" in geometry_scripts[0]
    assert 'topBound' in geometry_scripts[0] and 'bottomBound' in geometry_scripts[0]
