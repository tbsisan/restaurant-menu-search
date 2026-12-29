"""Native controls observed during breakfast discovery, replayed on about:blank."""
import json

import doordash_pickup_lookahead as dd
import grubhub_order_mode as gh
import ubereats_menu_navigation as ue
from test_menu_browser_interactions_rest import browser, install, page


def test_doordash_mosaic_schedule_ignores_hidden_duplicate_controls(page):
    client, tab = page
    query = {"queryKey": ["storepageFeed", "42", "FULFILLMENT_METHOD_PICKUP"],
             "state": {"data": {"page_metadata": {"selected_fulfillment_method": "FULFILLMENT_METHOD_PICKUP"}}}}
    props = {"initialReactQueryState": {"queries": [query]}}
    row = "2:" + json.dumps([[None, None, None, {"platformProps": props}]]) + "\n"
    script = "self.__next_f.push(" + json.dumps([1, row]) + ")"
    install(client, tab, """
        <body><span data-testid="store-name">Test Grill</span>
        <div hidden data-testid="scheduling-container">
          <div role="button" data-testid="pickup-section" aria-pressed="true">Pickup</div>
          <div role="button" data-testid="delivery-section" aria-pressed="true">Delivery</div>
        </div>
        <div data-testid="scheduling-container">
          <div role="button" data-testid="delivery-section" aria-label="Delivery, Schedule"
               aria-pressed="false">Delivery<br>Schedule</div>
          <div role="button" data-testid="pickup-section" aria-label="Pickup, Schedule"
               aria-pressed="true">Pickup<br>Schedule</div>
        </div><script>""" + script + "</script></body>")
    assert client.evaluate(tab, f"({dd._PICKUP_READY})()") == "pickup"
    assert client.evaluate(tab, f"({dd._DELIVERY_READY})()") is False
    info = client.evaluate(tab, f"({dd._STOREFRONT})('42')")
    assert info["name"] == "Test Grill" and info["mode"] == "pickup"
    assert len(info["controls"]) == 2


def test_grubhub_pickup_only_dialog_and_request(page, monkeypatch):
    client, tab = page
    install(client, tab, '''
        <body><div data-testid="single-order-method-available-header">Pickup only<br>10 min</div>
        <span data-testid="modal-backdrop" role="dialog">
            <h2>This location is pickup-only</h2>
            <button><span>Switch to pickup</span></button>
            <button>Find delivery nearby</button>
        </span></body>
    ''', '''
        window.fixtureRequests = [{name:"https://api-gtm.grubhub.com/restaurants/123?locationMode=DELIVERY"}];
        document.querySelector('button').onclick = event => {
            if (!event.isTrusted) return;
            document.querySelector('[role=dialog]').remove();
            window.fixtureRequests.push({name:"https://api-gtm.grubhub.com/restaurants/123?locationMode=PICKUP"});
        };
    ''')
    # Substitute only the URL and resource timing entries on the offline page.
    probe = (gh.ORDER_MODE_STATE_JS
             .replace('location.hostname', '"www.grubhub.com"')
             .replace('location.pathname', '"/restaurant/fixture/123"')
             .replace("performance.getEntriesByType('resource')", 'window.fixtureRequests'))
    monkeypatch.setattr(gh, 'ORDER_MODE_STATE_JS', probe)
    before = client.evaluate(tab, probe)
    assert before['pickup_switch'] and before['pickup_header']
    assert before['last_request_mode'] == 'DELIVERY'
    result = gh.select_order_mode(client, tab, 'pickup')
    assert result['mode_evidence'] == 'pickup_only_header_and_request'
    assert result['last_restaurant_request_mode'] == 'PICKUP'


def test_ubereats_standalone_menu_switcher_and_popover_links(page):
    client, tab = page
    install(client, tab, '''
        <body><button id="menu-switcher" aria-haspopup="true">
          <div>BRUNCH</div><p>8:00 AM – 3:00 PM</p></button>
        <div data-baseweb="popover" hidden><ul>
          <li><div><a href="#brunch"><div>BRUNCH</div><p>8:00 AM – 3:00 PM</p></a></div></li>
          <li><div><a href="#bakery"><div>BAKERY</div><p>8:00 AM – 3:00 PM</p></a></div></li>
        </ul></div></body>
    ''', '''
        const picker = document.querySelector('#menu-switcher');
        const panel = document.querySelector('[data-baseweb=popover]');
        picker.onclick = event => { if (event.isTrusted) panel.hidden = false; };
        panel.querySelectorAll('a').forEach(link => link.onclick = event => {
            event.preventDefault();
            if (!event.isTrusted) return;
            picker.innerHTML = link.innerHTML;
            panel.hidden = true;
        });
    ''')
    menus = [{'uuid': name.lower(), 'title': name} for name in ('BRUNCH', 'BAKERY')]

    def probe(wanted=None):
        return client.evaluate(tab, ue.PICKER_JS.replace('MENU_ARGS', json.dumps([menus, wanted])))

    assert probe()['current'] == 'brunch'
    for wanted in (None, menus[1]):
        control = probe(wanted)
        assert control['visible']
        client.click(tab, control['selector'])
    assert probe()['current'] == 'bakery'
