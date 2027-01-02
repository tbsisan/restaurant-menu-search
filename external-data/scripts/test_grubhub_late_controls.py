"""Yoshi Grubhub regressions. MENU_INTERACTIONS_TEST_REST enables about:blank fixtures."""
import json
import os
from unittest.mock import patch
import uuid

import pytest

import grubhub_order_mode as modes
import grubhub_category_recovery as recovery
from test_grubhub_menu import gh


@pytest.fixture(scope='module')
def browser():
    base = os.environ.get('MENU_INTERACTIONS_TEST_REST')
    if not base:
        pytest.skip('Set MENU_INTERACTIONS_TEST_REST for local native-input fixtures')
    with patch('camoufox_rest_client.read_proxy_environment', return_value=None):
        client = gh.CamoufoxRestClient(base, 'gh-controls-' + uuid.uuid4().hex[:12])
    assert client.health()
    tab = client._post('/tabs', {'url':'about:blank', 'locale':'en-US',
                                'timezoneId':'America/Detroit'})['tabId']
    try:
        yield client, tab
    finally:
        client.close_tab(tab)
        client.close_session()


@pytest.fixture
def page(browser):
    client, tab = browser
    client._post(f'/tabs/{tab}/navigate', {'url':'about:blank'})
    return client, tab


def install(client, tab, html, behavior=''):
    client.evaluate(tab, '''(() => {
        document.documentElement.innerHTML = FIXTURE;
        window.fixtureEvents=[];
        for(const type of ['click','wheel'])
            document.addEventListener(type,e=>fixtureEvents.push({type:e.type,trusted:e.isTrusted}),true);
        BEHAVIOR
        return true;
    })()'''.replace('FIXTURE', json.dumps(html)).replace('BEHAVIOR', behavior))


@pytest.fixture
def branch_page(page, monkeypatch):
    client, tab = page
    evaluate = client.evaluate
    def fixture_branch(tab, script):
        state = evaluate(tab, script)
        if script == modes.ORDER_MODE_STATE_JS:
            # Only the branch identity is synthetic on about:blank.
            state["restaurant_id"] = "12"
        return state
    monkeypatch.setattr(client, "evaluate", fixture_branch)
    return client, tab


def test_delivery_address_prompt_switches_to_a_verified_pickup_radio(branch_page):
    client, tab = branch_page
    install(client, tab, """
        <body>
          <p>See if this restaurant delivers to you.</p>
          <button>Switch to pickup</button>
          <button data-testid="switch-to-pickup-btn"><span>Switch to pickup</span></button>
        </body>
    """, """
        document.querySelector('[data-testid="switch-to-pickup-btn"]').onclick = e => {
          if(e.isTrusted) document.body.innerHTML =
            '<input type="radio" checked name="orderMethod" value="PICKUP">';
        };
    """)
    result = modes.select_order_mode(client, tab, "pickup", expected_restaurant_id="12")
    assert result["ui_verified"] and result["address_switch_attempted"]
    assert result["mode_evidence"] == "native_radio"
    assert client.evaluate(tab, 'window.fixtureEvents.filter(e=>e.type==="click")') == [
        {"type": "click", "trusted": True}
    ]


def test_address_prompt_is_detected_offscreen_even_with_stale_pickup_radio(page):
    client, tab = page
    button = '<button data-testid="switch-to-pickup-btn">Switch to pickup</button>'
    for markup, present in [
        ('<div hidden>' + button + '</div>', False),
        ('<div role="dialog">' + button + '</div>', False),
        ('<article>' + button + '</article>', False),
        ('<button>Switch to pickup</button>', False),
        (button.replace('pickup</', 'delivery</'), False),
        (button + button, True),
        (button.replace('<button ', '<button disabled '), True),
        ('<div style="position:absolute;top:5000px">' + button + '</div>', True),
    ]:
        install(client, tab, '<body><input name="orderMethod" type="radio" value="PICKUP" checked>'
                '<article class="restaurant-menu-item"><h3>Drink</h3>$6.65+</article>' + markup + '</body>')
        state = client.evaluate(tab, modes.ORDER_MODE_STATE_JS)
        assert state["selected"] == "PICKUP" and not state["address_pickup_actionable"]
        assert state["delivery_address_prompt"] is present
        assert client.evaluate(tab, gh.EXTRACT_JS)[0]["delivery_address_prompt"] is present
        for js in (gh.SCROLL_STATE_JS, recovery.TABS):
            assert client.evaluate(tab, js)["delivery_address_prompt"] is present


def test_mid_scroll_reset_returns_to_header_before_switching(page, monkeypatch):
    import grubhub_branch_recovery as branch

    client, tab = page
    url = "https://www.grubhub.com/restaurant/test/12"
    install(client, tab, """
        <nav><div data-testid="dropdown-toggle"><div role="button">
          <span data-testid="tag">123 Main St</span>
        </div></div></nav>
        <button data-testid="switch-to-pickup-btn">Switch to pickup</button>
        <div style="height:8000px"></div>
    """, """
        document.querySelector('button').onclick = e => {
          if (!e.isTrusted) return;
          window.pickupAt = performance.timeOrigin + performance.now();
          e.currentTarget.outerHTML = '<input type="radio" name="orderMethod" value="PICKUP" checked>';
        };
    """)
    assert client.evaluate(tab, gh.SCROLL_STATE_JS)["address_present"] is True
    client.evaluate(tab, "document.querySelector('nav span').innerText='Enter an address'")
    client.press(tab, "End")
    assert modes.poll_until(lambda: client.evaluate(tab, "window.scrollY > 1000"), timeout_s=3).ready
    before = client.evaluate(tab, modes.ORDER_MODE_STATE_JS)
    assert before["delivery_address_prompt"] and not before["address_pickup_actionable"]
    assert before["address_present"] is False
    read = client.evaluate

    def evaluate(tab, script):
        # No navigation on this fixture. Supply only the branch and the
        # restaurant response timing corresponding to the trusted click.
        if script == "location.href":
            return url
        state = read(tab, script)
        if script == modes.ORDER_MODE_STATE_JS:
            state["restaurant_id"] = "12"
            if at := read(tab, "window.pickupAt || null"):
                state.update(last_request_mode="PICKUP", request_matches_restaurant=True, request_started_ms=at)
        return state

    monkeypatch.setattr(client, "evaluate", evaluate)
    monkeypatch.setattr(client, "proxy", {"host": "fixture"})
    monkeypatch.setattr(client, "route_verified", True)
    result = branch.recover_pickup_reset(
        client, tab, url, "123 Main St", (42.3, -83.2),
        lambda: modes.select_order_mode(client, tab, "pickup", expected_restaurant_id="12"),
        modes.ControlFailure("Switch to pickup", "pickup_mode_mismatch", before))
    assert result["address_switch_attempted"] and result["last_restaurant_request_mode"] == "PICKUP"
    assert read(tab, "window.scrollY") == 0
    assert read(tab, "fixtureEvents.filter(e=>e.type==='click').map(e=>e.trusted)") == [True]


@pytest.mark.parametrize("button", ["Switch to delivery", "Switch to Delivery"])
def test_delivery_only_switch_is_limited_to_the_visible_prompt(branch_page, button):
    client, tab = branch_page
    install(client, tab, """
        <body>
          <button>Switch to delivery</button>
          <div role="dialog" data-testid="modal-backdrop">
            <button>Close</button>
            <h2>This location is delivery-only</h2>
            <button id="switch"><span>DELIVERY_BUTTON</span></button>
            <button>Find pickup nearby</button>
          </div>
        </body>
    """.replace("DELIVERY_BUTTON", button), """
        document.querySelector('#switch').onclick=e=>{
          if (e.isTrusted) document.querySelector('[role="dialog"]').remove();
        };
    """)
    with pytest.raises(modes.PickupUnavailable) as error:
        modes.select_order_mode(client, tab, "pickup", expected_restaurant_id="12")
    assert error.value.diagnostics["delivery_prompt_dismissed"]
    assert client.evaluate(tab, 'window.fixtureEvents.filter(e=>e.type==="click")') == [
        {"type": "click", "trusted": True}
    ]


def test_late_schedule_then_settings_before_native_pickup(page):
    client, tab = page
    install(client, tab, """
        <body>
        <label data-testid="order-method-radio-option-DELIVERY">
          <input type="radio" name="orderMethod" value="DELIVERY" checked>Delivery</label>
        <label data-testid="order-method-radio-option-PICKUP">
          <input type="radio" name="orderMethod" value="PICKUP">Pickup Closed</label>
        <div role="dialog" hidden id="modal" style="position:fixed;inset:0;background:white">
          <button data-testid="close-cart-edit-modal">Close</button></div>
        </body>
    """, """
        const modal = document.querySelector('#modal');
        const close = modal.querySelector('button');
        window.steps = [];
        setTimeout(() => { modal.hidden = false; }, 400);
        close.onclick = e => {
          if (!e.isTrusted) return;
          if (!steps.length) {
            steps.push('schedule');
            // Leave a short clear interval before the second panel appears.
            modal.hidden=true;
            setTimeout(()=>{modal.hidden=false},400);
            modal.dataset.testid='cart-edit-modal';
            close.insertAdjacentHTML('afterend','<button data-testid="whenfor-launcher">Time</button>');
          } else {
            steps.push('settings');
            modal.remove();
          }
        };
        document.querySelector('[value="PICKUP"]').onchange=e=>{
          if (e.isTrusted) steps.push('pickup');
        };
    """)
    assert modes.select_order_mode(client, tab, 'pickup')['selected_mode'] == 'pickup'
    assert client.evaluate(tab, 'window.steps') == ['schedule','settings','pickup']


@pytest.mark.parametrize('cover', ['disabled', 'overlay', 'duplicate'])
def test_radio_presence_alone_does_not_authorize_a_click(page, cover):
    client, tab = page
    radio = """<label data-testid="order-method-radio-option-PICKUP">
        <input type="radio" name="orderMethod" value="PICKUP">Pickup</label>"""
    html = {'disabled': radio.replace('type="radio"', 'disabled type="radio"'),
            'overlay': radio+'<div style="position:fixed;inset:0"></div>',
            'duplicate': radio+radio}[cover]
    install(client, tab, '<body>'+html+'</body>')
    state = client.evaluate(tab, modes.ORDER_MODE_STATE_JS)
    assert 'PICKUP' in state['offered'] and 'PICKUP' not in state['actionable']


def test_seed_recovers_after_card_replacement_near_sticky_header(page):
    from grubhub_options_api import _ensure_seed_visible
    client, tab = page
    install(client, tab, """
        <body style="height:4000px;margin:0">
          <button style="position:absolute;top:1098px;height:150px;width:300px"
                  impressionid="310704541048">OREO PIE</button>
          <div style="position:fixed;inset:0 0 auto;height:150px;background:white"></div>
        </body>
    """, """
        window.scrollTo(0,1000);
        const original=document.querySelector('button');
        setTimeout(()=>original.remove(),300);
        setTimeout(()=>{
            const replacement=original.cloneNode(true);
            replacement.onclick=e=>{window.opened=e.isTrusted};
            document.body.append(replacement);
        },750);
    """)
    selector = 'button[impressionid="310704541048"]'
    _ensure_seed_visible(client, tab, selector)
    assert client.evaluate(tab, 'document.querySelector("button").getBoundingClientRect().top') > 150
    client.click(tab, selector)
    assert client.evaluate(tab, 'window.opened')
    events = client.evaluate(tab, 'fixtureEvents')
    assert any(event['type'] == 'wheel' for event in events)
    assert all(event['trusted'] for event in events)


def test_pickup_request_survives_busy_initial_page_load(page, monkeypatch):
    """Allen Park's pickup request appeared at resource 305 on a fresh visit."""
    client, tab = page
    install(client, tab, '<body></body>', """
        window.limit=250;
        window.historyEntries=[];
        performance.getEntriesByType=()=>historyEntries;
        performance.setResourceTimingBufferSize=n=>{window.limit=n};
    """)

    def load_resources(self, tab, timeout_ms):
        self.evaluate(tab, """(() => {
            historyEntries=Array(304).fill({name:'https://example.invalid/picture',startTime:1});
            historyEntries.push({name:'https://api-gtm.grubhub.com/restaurants/1700655?locationMode=PICKUP',startTime:2});
            historyEntries.length=Math.min(historyEntries.length,window.limit);
        })()""")

    monkeypatch.setattr(gh.BaseCamoufoxRestClient, 'wait', load_resources)
    client.wait(tab)
    state = client.evaluate(tab, modes.ORDER_MODE_STATE_JS)
    assert state['restaurant_requests'] == 1
    assert state['last_request_mode'] == 'PICKUP'


def test_detail_request_survives_full_resource_history(page, monkeypatch):
    """Model the observed 250-entry reset during the cold opening."""
    import grubhub_options_api as api

    client, tab = page
    install(client, tab, """
        <body><button class="restaurant-menu-item__button" impressionid="1"
        style="position:absolute;top:40%;height:100px;width:200px">Pie</button></body>
    """, """
        window.limit=250;
        window.historyEntries=Array(249).fill({name:'https://example.invalid/picture',startTime:1});
        performance.getEntriesByType=()=>historyEntries;
        performance.setResourceTimingBufferSize=n=>{window.limit=n};
        const button=document.querySelector('button');
        button.onclick=e=>{
            if (!e.isTrusted) return;
            historyEntries.push({name:'https://api-gtm.grubhub.com/restaurants/2/menu_items/1?version=4&locationMode=PICKUP',startTime:2});
            if (historyEntries.length>=window.limit) historyEntries.length=0;
            button.insertAdjacentHTML('afterend','<div data-testid="emi-container">Pie</div>');
        };
        document.addEventListener('keydown',e=>{
            if(e.isTrusted&&e.key==='Escape')document.querySelector('[data-testid="emi-container"]')?.remove();
        });
        window.fetch=async()=>({ok:true,status:200,text:async()=>'{}'});
    """)
    build = api.fetch_expression
    def fixture_request(*args, **kwargs):
        return (build(*args, **kwargs).replace('location.hostname', '"www.grubhub.com"')
                .replace('location.pathname', '"/restaurant/fixture/2"'))

    monkeypatch.setattr(api, 'fetch_expression', fixture_request)
    monkeypatch.setattr(client, '_grubhub_order_mode', 'pickup', raising=False)
    monkeypatch.setattr(client, '_grubhub_request_since', 0, raising=False)
    monkeypatch.setattr(client, '_grubhub_api_templates', {}, raising=False)
    response = api._read_response(client, tab, {'id':'1'})
    assert response['request_context']['locationMode'] == 'PICKUP'
    assert client.evaluate(tab, 'historyEntries.length') == 250
    assert not client.evaluate(tab, api.ITEM_DIALOG_OPEN_JS)


NO_PREORDERS = """
    <div role="dialog" id="notice" style="position:fixed;inset:0;background:white">
      <h2>Your order settings</h2>
      <p>This restaurant is not taking preorders right now.</p>
      <button data-testid="apply-when-for" onclick="this.closest('#notice').remove()">
        <span>Ok, got it</span>
      </button>
    </div>
"""


def test_preorder_notice_is_not_a_time_choice_or_generic_confirmation(page):
    client, tab = page
    install(client, tab, "<button>Ok, got it</button>" + NO_PREORDERS)
    state = client.evaluate(tab, modes.ORDER_MODE_STATE_JS)
    assert state["blocked"] and state["no_preorders"] and not state["schedule_apply_visible"]
    assert client.dismiss_modal(tab)
    assert not client.evaluate(tab, "!!document.querySelector('#notice')")
    install(client, tab, NO_PREORDERS.replace("This restaurant is not taking preorders right now.",
                                             "Confirm your order settings."))
    assert not client.dismiss_modal(tab, preorder_notice_only=True)
    assert client.evaluate(tab, "!!document.querySelector('#notice')")


def test_store_info_link_and_disabled_switch_are_distinct(page):
    import grubhub_branch_recovery as branch

    client, tab = page
    info = '<a href="#store-info">23009 W Outer Dr</a><section id="store-info">Map</section>'
    for controls, present in [
        ('', False),
        ('<button disabled>Switch location</button>', True),
        ('<button aria-disabled="true">Switch location</button>', True),
        ('<button>Switch location</button>' * 2, True),
    ]:
        install(client, tab, '<body>' + info + controls + '</body>')
        state = client.evaluate(tab, branch.STATE_JS)
        assert state['switch_present'] is present
        assert not state['switchable']


@pytest.mark.parametrize("notice", ["none", "already_visible", "late", "delivery_only"])
def test_switch_location_uses_the_exact_visible_store_button(page, monkeypatch, notice):
    import grubhub_branch_recovery as branch

    client, tab = page
    delivery = """
        <nav><button data-testid="nav-sign-in">Sign in</button></nav>
        <div role="dialog" data-testid="modal-backdrop" style="position:fixed;inset:0">
          <h2>This location is delivery-only</h2>
          <button onclick="if(event.isTrusted) this.parentElement.remove()">Switch to Delivery</button>
          <button>Find pickup nearby</button>
        </div>
        <main hidden>
          <input type="radio" name="orderMethod" value="DELIVERY" checked>
          <input type="radio" name="orderMethod" value="PICKUP" id="pickup">
          <button data-testid="order-method-radio-option-PICKUP"
                  onclick="if(event.isTrusted) document.getElementById('pickup').checked=true">Pickup</button>
        </main>
    """
    install(client, tab, """
        <button onclick="document.querySelector('section').hidden=false">
          <span>Switch location</span>
        </button>
        <section role="dialog" data-testid="menu-redirect-select-store-modal" hidden>
          <div data-testid="location-row-112">
            <div>123 Main Street</div>
            <button data-testid="select-location-112" onclick="document.body.dataset.picked='112'">Select</button>
          </div>
          <div data-testid="location-row-12">
            <div>123 Main Street</div>
            <button data-testid="select-location-12" onclick="
                document.body.dataset.picked='12'; this.closest('section').hidden=true;
                if(document.querySelector('main')) document.querySelector('main').hidden=false">Select</button>
          </div>
        </section>
    """ + {"already_visible": NO_PREORDERS, "delivery_only": delivery}.get(notice, ""))
    read = client.evaluate
    click = client.click
    switches = []

    def intercept(tab, selector, **kwargs):
        if selector == branch.SWITCH:
            switches.append(selector)
            if notice == "late" and len(switches) == 1:
                read(tab, "document.body.insertAdjacentHTML('beforeend'," + json.dumps(NO_PREORDERS) + ")")
        return click(tab, selector, **kwargs)

    monkeypatch.setattr(client, "click", intercept)
    def evaluate(tab, script):
        if script in ("location.href", branch.STATE_JS, modes.ORDER_MODE_STATE_JS):
            store = read(tab, "document.body.dataset.picked || '99'")
            url = "https://www.grubhub.com/restaurant/test/" + store
            if script == "location.href":
                return url
            if script == branch.STATE_JS:
                return dict(read(tab, script), url=url)
            if notice == "delivery_only":
                state = read(tab, script)
                return dict(state, restaurant_id=store, request_matches_restaurant=True,
                            last_request_mode=state["selected"], request_started_ms=read(tab, "Date.now()"))
            return dict(restaurant_id=store, selected="PICKUP", last_request_mode="PICKUP",
                        request_matches_restaurant=True, request_started_ms=read(tab, "Date.now()"))
        return read(tab, script)

    monkeypatch.setattr(client, "evaluate", evaluate)
    # Local about:blank fixture. No target navigation or proxy is used.
    monkeypatch.setattr(client, "route_verified", True)
    monkeypatch.setattr(client, "proxy", {"host": "fixture"})

    def pickup():
        if notice == "delivery_only":
            return modes.select_order_mode(client, tab, "pickup", expected_restaurant_id="12")
        return dict(ui_verified=True, selected_mode="pickup")

    result = branch.recover_pickup_branch(
        client, tab, "https://www.grubhub.com/restaurant/test/12", "123 Main St", (42.3, -83.2), pickup,
        modes.ControlFailure("Redirect", "grubhub_branch_mismatch", dict(restaurant_id="99")))
    assert result["branch_recovery"] == "switch_location"
    assert read(tab, "document.body.dataset.picked") == "12"
    assert len(switches) == (2 if notice == "late" else 1)
    if notice == "delivery_only":
        assert read(tab, "document.getElementById('pickup').checked")
        assert result["last_restaurant_request_mode"] == "PICKUP"
    count = {"none": 2, "delivery_only": 4}.get(notice, 3)
    assert read(tab, "fixtureEvents.filter(e=>e.type==='click').map(e=>e.trusted)") == [True] * count


def test_public_address_uses_exact_signed_out_suggestion(page, monkeypatch):
    import grubhub_branch_recovery as branch

    client, tab = page
    install(client, tab, """
        <nav>
          <button data-testid="nav-sign-in">Sign in</button>
          <div data-testid="dropdown-toggle">
            <div role="button" onclick="document.querySelector('input').hidden=false">
              <svg><use xlink:href="#position"></use></svg><span data-testid="tag">Location</span>
            </div>
          </div>
          <div data-testid="ghs-address-single-line-typeahead">
            <input placeholder="Enter an address" hidden>
            <div id="suggestions" hidden>
              <a role="option" onclick="document.body.dataset.picked='wrong'"><div>15 Main Street, Dearborn, MI</div></a>
              <a role="option" onclick="document.body.dataset.picked='right';document.querySelector('input').hidden=true">
                <div>5 Main Street, Dearborn, MI</div>
              </a>
            </div>
          </div>
        </nav>
    """, """
        document.querySelector('input').addEventListener('input',e=>{
            if(e.target.value==='5 Main St, Dearborn, MI')document.querySelector('#suggestions').hidden=false;
        });
    """)
    monkeypatch.setattr(branch, "public_address", lambda _: ("5 Main St", "Dearborn"))
    assert branch._set_public_pin(client, tab, (42.3, -83.2), lambda: client.evaluate(tab, branch.STATE_JS))
    assert client.evaluate(tab, "document.body.dataset.picked") == "right"
    assert client.evaluate(tab, "fixtureEvents.filter(e=>e.type==='click').every(e=>e.trusted)")
