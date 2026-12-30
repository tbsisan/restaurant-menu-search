"""Run Toast DOM regressions on about:blank with MENU_INTERACTIONS_TEST_REST."""
import json
import os
import uuid
from unittest.mock import patch

import pytest

import scrape_toast_menu as toast
from toast_discovery import coverage
from toast_test_support import inventory_snapshot


@pytest.fixture(scope='module')
def browser():
    server = os.getenv('MENU_INTERACTIONS_TEST_REST')
    if not server:
        pytest.skip('Set MENU_INTERACTIONS_TEST_REST for local Toast DOM fixtures')
    with patch('camoufox_rest_client.read_proxy_environment', return_value=None):
        client = toast.CamoufoxRestClient(server, 'toast-cards-' + uuid.uuid4().hex)
    assert client.health()
    try:
        tab = client._post('/tabs', {'url': 'about:blank'})['tabId']
        yield client, tab
    finally:
        client.close_session(strict=True)


def test_mixed_cards_preserve_categories_and_open_only_the_regular_item(browser):
    client, tab = browser
    source = 'https://order.toasttab.com/online/sample?diningOption=takeout'
    branded = 'https://fixture.example/order/sample?diningOption=takeout'
    data = inventory_snapshot([
        {'section': 'Featured Items', 'item_id': 'one', 'name': 'Plate'},
        {'section': 'Main', 'item_id': 'one', 'name': 'Plate'},
        {'section': 'Main', 'item_id': 'two', 'name': 'Special'},
    ], branded)
    group = data['headings'][0]['section_id']
    # Scripts set through innerHTML are inert. No target or asset is fetched.
    html = f'''<head><script src="https://assets.toasttab.com/app.js"></script>
      <script type="application/ld+json">{data['jsonld'][0]}</script></head>
      <body><div data-testid="fulfillment-panel">Only accepting scheduled orders</div>
      <h3>Featured Items</h3>
      <a data-testid="add-to-cart-one"><h3 class="headerText">Plate</h3></a>
      <h3 id="menuGroup-{group}-heading">Main</h3>
      <ul><li data-testid="menu-item-card">
        <h3><span class="headerText">Plate</span></h3>
        <span data-testid="item-content-description">Rice and salad</span>
        <span class="price">$12.50</span>
        <button data-testid="add-to-cart-one" aria-haspopup="dialog">Details</button>
        <button data-testid="quick-add-button">Quick add</button>
      </li><li data-testid="menu-item-card">
        <h3><span class="headerText">Special</span></h3>
        <button data-testid="add-to-cart-two" aria-haspopup="dialog">Details</button>
      </li></ul></body>'''
    client.evaluate(tab, f'''(() => {{
      document.documentElement.innerHTML = {json.dumps(html)};
      window.clicked = [];
      document.body.onclick = e => clicked.push([e.target.tagName, e.target.dataset.testid]);
    }})()''')
    expression = toast.DISCOVERY_SNAPSHOT_JS.replace('source_url:location.href', 'source_url:'+json.dumps(branded))
    snapshot = client.evaluate(tab, expression)
    assert [h['name'] for h in snapshot['headings']] == ['Featured Items', 'Main']
    assert snapshot['cards'] == client.evaluate(tab, toast.EXTRACT_MENU_JS)
    assert snapshot['cards'][1] == {
        'item_id': 'one', 'section': 'Main', 'section_id': group, 'name': 'Plate',
        'description': 'Rice and salad', 'price': '$12.50',
    }
    assert snapshot['cards'][2]['price'] is None
    assert coverage(snapshot, source, branded)['complete']
    target = toast.prepare_item_target(client, tab, 'one', 'Main')
    assert target['name'] == 'Plate'
    client.click(tab, target['selector'])
    assert client.evaluate(tab, 'clicked') == [['BUTTON', 'add-to-cart-one']]
    client.evaluate(tab, "document.querySelector('a').remove()")
    assert toast.toast_order_page_signature(client, tab)['hasItemCard']
    client.evaluate(tab, "document.querySelector('button').removeAttribute('aria-haspopup')")
    assert toast.prepare_item_target(client, tab, 'one', 'Main') is None


def test_unrelated_buttons_are_not_toast_items(browser):
    client, tab = browser
    client.evaluate(tab, """document.body.innerHTML = '<button data-testid="add-to-cart-unrelated"></button>'
        + '<li data-testid="menu-item-card"><button data-testid="quick-add-button"></button></li>'""")
    assert client.evaluate(tab, toast.EXTRACT_MENU_JS) == []
    assert not toast.toast_order_page_signature(client, tab)['hasItemCard']


def test_branded_page_can_start_loading_before_toast_assets_arrive():
    source = 'https://order.toasttab.com/online/sample'
    branded = 'https://fixture.example/order/sample'
    signatures = iter([{'readyState': 'loading', 'hasToastAsset': False},
                       {'readyState': 'interactive', 'hasToastAsset': True,
                        'hasFulfillmentPanel': True, 'hasItemCard': True}])

    class Client:
        def evaluate(self, tab, expr):
            if expr == toast.TOAST_ORDER_PAGE_SIGNATURE_JS:
                return next(signatures)
            return branded if expr == 'location.href' else {'url': branded}

    result = toast.verify_or_wait_branded_target(Client(), 'tab', source, poll_s=.001)
    assert result['redirect'] == 'verified_toast_branded_domain'
    assert result['url'] == branded


def test_omitted_h3_group_uses_section_id_and_parent_h2(browser):
    client, tab = browser
    bev_id = '4fbc756b-09e9-44ff-9b0d-6917326e137f'
    scr_id = '82bbf1d6-49b3-4165-9b6e-062090f0d8dd'
    html = f'''<body>
      <h3>Offers &amp; Savings</h3>
      <div id="menu-1ed0ac1f-bdfc-4c47-9a61-d36081270945">
        <div class="menu"><h2>Beverages</h2>
          <section id="menuGroup-{bev_id}">
            <ul><li data-testid="menu-item-card">
              <h3><span class="headerText">Coffee</span></h3>
              <span class="price">$3.50</span>
              <button data-testid="add-to-cart-coffee-1" aria-haspopup="dialog">Details</button>
            </li></ul>
          </section>
        </div>
      </div>
      <div id="menu-ede15655-f57c-4496-902f-09dcc907f6ea">
        <div class="menu"><h2>Breakfast</h2>
          <section id="menuGroup-{scr_id}">
            <h3 id="menuGroup-{scr_id}-heading">Scrambles</h3>
            <ul><li data-testid="menu-item-card">
              <h3><span class="headerText">Country Breakfast</span></h3>
              <span class="price">$12.00</span>
              <button data-testid="add-to-cart-scram-1" aria-haspopup="dialog">Details</button>
            </li></ul>
          </section>
        </div>
      </div></body>'''
    client.evaluate(tab, f'document.documentElement.innerHTML = {json.dumps(html)};')
    inv = client.evaluate(tab, toast.MENU_INVENTORY_JS)
    assert inv['headings'] == [
        {'name': 'Offers & Savings', 'section_id': None},
        {'name': 'Beverages', 'section_id': bev_id},
        {'name': 'Scrambles', 'section_id': scr_id},
    ]
    assert [(c['item_id'], c['section'], c['section_id']) for c in inv['cards']] == [
        ('coffee-1', 'Beverages', bev_id),
        ('scram-1', 'Scrambles', scr_id),
    ]


def test_toast_app_snapshot_projects_native_menu_and_current_pickup_only(browser):
    client, tab = browser
    url = 'https://toast.app/r/cafe/order'
    guid = '2173debc-ace4-491d-b139-518cdfef7a67'
    menu = '17f7d00b-b4b4-42a1-af81-f15301c62618'
    group = '8eda353a-b1bb-4c04-ad81-5bb423c68bb8'
    item = '09e80602-4cd6-4e13-a17d-868d77c35d74'
    query = 'paginatedMenuItems:' + json.dumps({'input': {
        'restaurantGuid': guid, 'offset': 0, 'respectAvailability': True}})
    state = {'ROOT_QUERY': {
        'restaurantV2(cafe)': {'__typename': 'Restaurant', 'guid': guid, 'shortUrl': 'cafe',
                               'name': 'Cafe', 'location': {'address1': '15 Main St', 'phone': 'omitted'}},
        query: {'menus': [{'__ref': 'Menu:' + menu}], 'count': 1, 'totalCount': 1},
    }, 'Menu:' + menu: {'__typename': 'Menu', 'id': menu, 'name': 'Lunch', 'groups': [
        {'guid': group, 'name': 'Soups', 'items': [
            {'guid': item, 'name': 'Soup', 'outOfStock': True, 'unused': 'omitted'}]}]}}
    html = f'''<button class="toggle-option" aria-pressed="true">Pickup</button>
        <button data-testid="pickup-summary">Pickup from Main Street</button>
        <h3 id="menuGroup-{group}-heading">Soups</h3>
        <li data-testid="menu-item-card"><span class="headerText">Soup</span>
        <span class="price">$3.99</span><button data-testid="add-to-cart-{item}"></button></li>'''
    # Only inject synthetic data into the local blank document.
    expression = '((location, window) => ' + toast.DISCOVERY_SNAPSHOT_JS + ')(' + json.dumps(
        {'href': url, 'hostname': 'toast.app'}) + ',' + json.dumps({'__OO_STATE__': state}) + ')'
    client.evaluate(tab, 'document.documentElement.innerHTML = ' + json.dumps(html))
    snapshot = client.evaluate(tab, expression)
    assert coverage(snapshot, url, url)['complete']
    assert snapshot['restaurants'] == [{'guid': guid, 'short_url': 'cafe', 'name': 'Cafe',
                                        'address': {'streetAddress': '15 Main St'}}]
    assert snapshot['cards'][0]['price'] == '$3.99'
    assert 'omitted' not in json.dumps(snapshot)
    client.evaluate(tab, "document.querySelector('button.toggle-option').textContent = 'Delivery'")
    assert not client.evaluate(tab, expression)['toast_app']['pickup']
