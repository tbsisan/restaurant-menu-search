"""Exercise Clover from tab open through verified publication without network or saved files."""
from argparse import Namespace
import json
import time
from unittest.mock import Mock

import pytest

import scrape_clover_menu as scraper
from clover_browser_interactions import BLOCKER_PROBE_JS
from clover_capture_storage import capture_complete, read_clover_capture
from clover_fulfillment import FulfillmentError, STATE_JS
from parse_clover_menu import parse_structured_capture


MENU_URL = 'https://fixture.cloveronline.com/menu/all'


def pickup_script(enabled):
    merchant = {
        'id': 'merchant1', 'slug': 'fixture', 'name': 'Fixture', 'defaultCurrency': 'USD',
        'services': [{'type': 'PICKUP', 'enabled': enabled, 'id': 'pk', 'orderType': {'id': 'pk-type'}}],
    }
    menu = {
        'items': [{'id': 'soup', 'name': 'Soup', 'price': 500, 'available': True,
                   'priceType': 'FIXED', 'itemType': 'REGULAR', 'options': [],
                   'itemUrl': MENU_URL + '/soup-soup', 'categoryIds': ['main'],
                   'modifierGroupIds': ['extras']}],
        'categories': {'main': {'id': 'main', 'name': 'Main', 'sortOrder': 0, 'items': ['soup']}},
        'modifierGroups': {'extras': {'id': 'extras', 'name': '', 'minRequired': 0, 'maxAllowed': 1}},
        'modifiers': [{'id': 'bread', 'name': 'Bread', 'price': 100, 'available': True,
                       'groupId': 'extras', 'sortOrder': 0}],
    }
    record = 'af:' + json.dumps({'merchant': merchant, 'merchantId': 'merchant1', 'menu': menu}) + '\n'
    return 'self.__next_f.push(' + json.dumps([1, record]) + ');'


@pytest.mark.parametrize('delay, enabled', [
    pytest.param(0, True, id='immediate'),
    pytest.param(19, True, id='after-old-deadline'),
    pytest.param(0, False, id='visible-menu-pickup-disabled'),
])
def test_pickup_after_legacy_redirect(tmp_path, monkeypatch, delay, enabled):
    """The redirect and payload depend on elapsed time, independent of polling cadence."""
    elapsed = 0
    source = 'https://www.clover.com/online-ordering/fixture'
    output = tmp_path / 'pickup.json'
    state = {'url': MENU_URL, 'cart_items': [], 'cart_open': False, 'labels': []}
    script = pickup_script(enabled)

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def evaluate(tab, expression, **kwargs):
        if expression == scraper.SNAPSHOT_JS:
            if elapsed < delay:
                return {'url': source if elapsed < delay / 2 else MENU_URL, 'flight_scripts': [], 'cards': []}
            return {'url': MENU_URL, 'flight_scripts': [script], 'fulfillment_state': dict(state),
                    'cards': [{'href': '/menu/all/soup-soup', 'name': 'Soup', 'price': '$5.00'}]}
        if expression == STATE_JS:
            return dict(state)
        if expression == BLOCKER_PROBE_JS:
            return None
        assert 'getBoundingClientRect' in expression
        return {'found': True, 'visible': True}

    def click(tab, selector):
        if selector == '#item-card-soup-main':
            state.update(item_title='Soup')
        elif selector == '[data-testid="restaurant-modal-add-to-cart-button"]':
            state.update(item_title=None, cart_items=[{'id': 'soup', 'quantity': 1}])
        elif selector == '[data-testid="cart-icon"]':
            state.update(cart_open=True, labels=['Order type In-store pickup'], scheduled={'orderType': 'PICKUP'})
        elif selector == 'button[aria-label="Remove Soup from order"]':
            state.update(cart_items=[])
        elif selector == 'button[aria-label="Close cart"]':
            state.update(cart_open=False, labels=[])
        else:
            pytest.fail(f'Unexpected click in a pickup-only cart with no interactive dropdown: {selector}')

    proxy = {'host': 'proxy.test', 'port': 8000, 'username': 'fixture', 'password': 'fixture'}
    client = Mock(proxy=proxy, route_verified=True)
    client.open_tab.return_value = 'owned'
    client.evaluate.side_effect = evaluate
    client.click.side_effect = click
    monkeypatch.setattr(time, 'monotonic', lambda: elapsed)
    monkeypatch.setattr(time, 'sleep', advance)
    monkeypatch.setattr(scraper, 'CamoufoxRestClient', lambda *args: client)
    args = Namespace(server='http://fixture', user='test', url=source, output=output,
                     no_options=False, order_mode='pickup', latitude=42.2, longitude=-83.2,
                     timezone='America/Detroit')
    if not enabled:
        with pytest.raises(FulfillmentError, match='pickup service is not enabled'):
            scraper.scrape(args)
        report = json.loads((tmp_path / 'pickup.json.attempts.json').read_text())
        assert [a['kind'] for a in report['attempts']] == ['fulfillment_unverified']
        assert not output.exists()
        client.click.assert_not_called()
        client.close_tab.assert_called_once_with('owned')
        return

    scraper.scrape(args)
    capture = read_clover_capture(output, source_url=source)
    assert capture_complete(capture, source_url=source, mode='pickup')
    parsed = parse_structured_capture(capture)
    item = parsed['menu_sections'][0]['items'][0]
    assert item['base_price_cents'] == 500
    assert item['options'][0]['options'][0]['price_cents'] == 100
    assert not state['cart_open'] and not state['cart_items']
    client.open_tab.assert_called_once()
    client.close_tab.assert_called_once_with('owned')
