"""Optional native-input integration, using only about:blank fixture pages.

Set MENU_INTERACTIONS_TEST_REST to an idle official Camoufox REST service.
No marketplace or external website is visited.
"""
import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import patch
import uuid

import pytest

from grubhub_options import capture_options_dom
from grubhub_options_api import _ensure_seed_visible
from menu_browser_interactions import InteractionError
import spike_doordash_network_capture as dd
import scrape_ubereats_menu as uber
import ubereats_capture as uber_capture


@pytest.fixture(scope='module')
def browser():
    base = os.environ.get('MENU_INTERACTIONS_TEST_REST')
    if not base:
        pytest.skip('Set MENU_INTERACTIONS_TEST_REST for local native-input fixtures')
    script = Path(__file__).resolve().parents[2] / '.agents/skills/grubhub-menu-scraper-v2/scripts/scrape_grubhub_menu.py'
    spec = importlib.util.spec_from_file_location('gh_interaction_fixture', script)
    gh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gh)
    # Fixture pages need no route and must not accidentally navigate to an
    # external IP-echo endpoint through inherited proxy environment settings.
    with patch('camoufox_rest_client.read_proxy_environment', return_value=None):
        client = gh.CamoufoxRestClient(base, 'interaction-tests-' + uuid.uuid4().hex[:12])
    assert client.health(), 'Official Camoufox backend is required'
    tab = client._post('/tabs', {'url': 'about:blank', 'locale': 'en-US',
                               'timezoneId': 'America/Detroit'})['tabId']
    try:
        yield client, tab
    finally:
        client.close_tab(tab)
        client.close_session()


@pytest.fixture
def page(browser):
    client, tab = browser
    client._post(f'/tabs/{tab}/navigate', {'url': 'about:blank'})
    return client, tab


def install(client, tab, html, behavior=''):
    client.evaluate(tab, '''(() => {
      document.documentElement.innerHTML = __FIXTURE_HTML__;
      window.fixtureEvents=[];
      for(const type of ['click','wheel','keydown'])
        document.addEventListener(type,e=>fixtureEvents.push({type:e.type,trusted:e.isTrusted}),true);
      __FIXTURE_BEHAVIOR__
      return true;
    })()'''.replace('__FIXTURE_HTML__', json.dumps(html)).replace('__FIXTURE_BEHAVIOR__', behavior))


def test_ubereats_native_wheel_stall_and_keyboard_guards(page):
    client, tab = page
    install(client, tab, '''<body style="height:150vh">
      <input><div role="dialog">Example</div>
      <li data-testid="store-desktop-catalog-section-carousel">
        <div data-testid="store-item-7"><span data-testid="rich-text">Egg Roll</span></div>
      </li></body>''', '''
      document.addEventListener("wheel",e=>e.preventDefault(),{passive:false});
    ''')
    def safe():
        return client.evaluate(tab, uber.SCROLL_STATE_JS)['page_down_safe']
    assert not safe()
    client.evaluate(tab, """document.querySelector('[role="dialog"]').remove(); document.querySelector('input').focus()""")
    assert not safe()
    client.evaluate(tab, """document.activeElement.blur(); document.body.style.overflow='hidden'""")
    assert not safe()
    client.evaluate(tab, """document.body.style.overflow=''""")
    assert safe()
    result = uber.scroll_until_stable(client, tab, max_passes=6)
    trace = result['progress']['scroll_trace']
    assert trace[1]['scroll_y'] == 0 and trace[2]['scroll_y'] > 0
    assert [r['extraction']['scroll_input'] for r in trace[:3]] == ['none', 'wheel_down', 'page_down']
    assert client.evaluate(tab, "fixtureEvents.some(e=>e.type==='keydown' && e.trusted)")


def test_ubereats_vote_count_and_rank_from_rendered_card(page):
    client, tab = page
    install(client, tab, '''<body><li data-testid="store-desktop-catalog-section-carousel">
      <div data-testid="store-item-7">
        <div>#2 Most liked</div><span data-testid="rich-text">Egg Roll</span>
        <span data-testid="rich-text">$2.65</span>
        <span data-testid="rich-text">84%&nbsp;(1,558+)</span><div>Popular</div>
      </div>
    </li></body>''')
    card, = client.evaluate(tab, uber.EXTRACT_RATINGS_JS)
    assert card['like_percent'] == 84 and card['like_review_count'] == 1558
    assert card['like_review_count_text'] == '1,558+'
    assert card['featured_rank'] == 2 and card['is_popular']


def test_grubhub_jsonld_and_best_seller_badge_from_rendered_card(page):
    from test_grubhub_menu import gh
    client, tab = page
    install(client, tab, '''<head>
      <script type="application/ld+json">invalid</script>
      <script type="application/ld+json">{"@graph":[
        {"@type":"Product","aggregateRating":{"ratingValue":5,"ratingCount":17}},
        {"@type":"Restaurant","aggregateRating":{"ratingValue":"4.3","ratingCount":"1224","reviewCount":290}}
      ]}</script>
    </head><body>
      <li role="tab">Appetizers</li>
      <article class="restaurant-menu-item">
        <button class="restaurant-menu-item__button" impressionid="42">
          <h3>Egg Roll</h3><div>Best Seller</div><div>$2.60</div>
        </button>
      </article>
    </body>''')
    header = client.evaluate(tab, gh.CATEGORY_TABS_JS)
    assert header['tabs'] == ['Appetizers']
    assert header['rating'] == {'ratingValue':'4.3', 'ratingCount':'1224', 'reviewCount':290}
    card, = client.evaluate(tab, gh.EXTRACT_JS)
    assert card['id'] == '42' and card['is_best_seller'] and not card['is_popular']


def test_doordash_blocker_and_category_use_verified_native_input(page):
    client, tab = page
    install(client, tab, '''<head><style>
      body{margin:0;height:4000px} h2{margin:1800px 0 0}
      #blocker{position:fixed;inset:0;background:white;z-index:10;padding:100px}
      button{padding:20px}
    </style></head><body>
      <div id="blocker" data-testid="LAYER-MANAGER-MODAL">
        This store is currently closed <button>Browse menu</button>
      </div><h2>Bowls</h2></body>''', '''
      document.querySelector('button').onclick=e=>{if(e.isTrusted)document.querySelector('#blocker').remove()};
    ''')
    assert dd.dismiss_interstitials(client, tab) == 'closed-store modal'
    state = dd.browse_to_menu_section(client, tab, 'Bowls')
    assert state and state['found'] and state['visible']
    events = client.evaluate(tab, 'fixtureEvents')
    assert any(e['type'] == 'click' for e in events)
    assert any(e['type'] == 'wheel' for e in events)
    assert all(e['trusted'] for e in events)


def test_grubhub_seed_scroll_and_owned_option_dialog_cleanup(page):
    client, tab = page
    install(client, tab, '''<head><style>
      body{margin:0;height:4000px} #item{margin-top:1600px;padding:25px}
      #scheduler{position:fixed;inset:0;z-index:10;background:white;padding:80px}
      [data-testid="emi-container"]{position:fixed;inset:50px;background:white;z-index:5}
    </style></head><body>
      <div id="scheduler"><button data-testid="close-cart-edit-modal">Close schedule</button></div>
      <button id="item" class="restaurant-menu-item__button" impressionid="123">Torta</button>
    </body>''', '''
      document.querySelector('[data-testid="close-cart-edit-modal"]').onclick=e=>{
        if(e.isTrusted)document.querySelector('#scheduler').remove();
      };
      document.querySelector('#item').onclick=e=>{
        if(!e.isTrusted)return;
        const dialog=document.createElement('div');dialog.dataset.testid='emi-container';
        dialog.innerHTML='<h1>Torta</h1><span data-testid="emi-single-item-price">$10</span><div data-testid="emi-footer"></div>';
        document.body.append(dialog);
      };
      document.addEventListener('keydown',e=>{
        if(e.isTrusted&&e.key==='Escape')document.querySelector('[data-testid="emi-container"]')?.remove();
      });
    ''')
    assert client.dismiss_modal(tab)
    _ensure_seed_visible(client, tab, 'button[impressionid="123"]')
    result = capture_options_dom(client, tab, {'id': '123', 'name': 'Torta'})
    assert result['status'] == 'confirmed_optionless'
    assert not client.evaluate(tab, '!!document.querySelector(\'[data-testid="emi-container"]\')')
    events = client.evaluate(tab, 'fixtureEvents')
    assert {'click', 'wheel', 'keydown'} <= {e['type'] for e in events}
    assert all(e['trusted'] for e in events)


def test_grubhub_existing_dialog_is_preserved_without_input(page):
    client, tab = page
    install(client, tab, '<body><div data-testid="emi-container"><h1>User dialog</h1></div></body>')
    with pytest.raises(InteractionError, match='existing item dialog'):
        capture_options_dom(client, tab, {'id': '123', 'name': 'Torta'})
    assert client.evaluate(tab, 'document.querySelector(\'[data-testid="emi-container"]\').innerText') == 'User dialog'
    assert client.evaluate(tab, 'fixtureEvents') == []


def test_ubereats_closes_modal_then_acknowledges_cookie_with_native_clicks(page):
    client,tab=page
    install(client,tab,'''<head><style>
      #modal{position:fixed;inset:0;background:white;z-index:10;padding:100px}
      #cookie{position:fixed;bottom:0;left:0;background:white;padding:30px}
      button{padding:20px}
    </style></head><body>
      <div id="modal" data-baseweb="modal"><h2>Order settings</h2>
        <button data-testid="baseui-modal-close" aria-label="Close">Close</button></div>
      <div id="cookie"><button data-tracking-name="cookie-preferences-sloo-opt-in">Got it</button></div>
    </body>''','''
      document.querySelector('#modal button').onclick=e=>{if(e.isTrusted)document.querySelector('#modal').remove()};
      document.querySelector('#cookie button').onclick=e=>{if(e.isTrusted)document.querySelector('#cookie').remove()};
    ''')
    uber.close_known_modals(client,tab)
    assert not client.evaluate(tab,'!!document.querySelector("#modal,#cookie")')
    events=client.evaluate(tab,'fixtureEvents')
    assert len([e for e in events if e['type']=='click'])==2
    assert all(e['trusted'] for e in events)


def test_ubereats_dismisses_corner_notice_while_pickup_is_clear(page):
    client,tab=page
    install(client,tab,'''<head><style>
      #privacy-cookie-banners-root{position:fixed;bottom:0;right:0;background:white;padding:30px}
      button{padding:20px}
    </style></head><body>
      <button data-testid="modality-option-PICKUP">Pickup</button>
      <div id="privacy-cookie-banners-root" role="dialog">
        <button data-tracking-name="cookie-preferences-sloo-opt-out">Opt out</button>
        <button data-tracking-name="cookie-preferences-sloo-opt-in">Got it</button>
      </div>
    </body>''','''
      document.querySelector('#privacy-cookie-banners-root').onclick=e=>{
        if(e.isTrusted && e.target.innerText==='Opt out')e.currentTarget.remove();
      };
    ''')
    assert client.evaluate(tab,uber.COOKIE_NOTICE_STATE_JS)['passive']
    uber.close_known_modals(client,tab)
    assert client.evaluate(tab,uber.COOKIE_NOTICE_STATE_JS)=={'present':False}
    uber.close_known_modals(client,tab)
    clicks=[e for e in client.evaluate(tab,'fixtureEvents') if e['type']=='click']
    assert len(clicks)==1 and clicks[0]['trusted']


def test_ubereats_mode_control_uses_native_scroll_click_and_verified_settling(page):
    client,tab=page
    install(client,tab,'''<head><style>
      body{height:4000px;margin:0} #controls{padding-top:1600px}
      [role="radio"]{display:inline-block;padding:30px;background:#eee}
    </style></head><body><div id="controls">
      <div role="radio" data-testid="modality-option-DELIVERY" aria-checked="true">Delivery</div>
      <div role="radio" data-testid="modality-option-PICKUP" aria-checked="false">Pickup</div>
    </div></body>''','''
      for(const control of document.querySelectorAll('[role="radio"]'))control.onclick=e=>{
        if(!e.isTrusted)return;
        for(const other of document.querySelectorAll('[role="radio"]'))other.setAttribute('aria-checked',String(other===control));
      };
    ''')
    state=uber_capture.select_mode(client,tab,'pickup',uber.close_known_modals)
    assert state['selected']==['PICKUP']
    events=client.evaluate(tab,'fixtureEvents')
    assert {'click','wheel'}<={e['type'] for e in events}
    assert all(e['trusted'] for e in events)


def test_ubereats_ignores_page_close_buttons_and_preserves_existing_item_dialog(page):
    client,tab=page
    install(client,tab,'<body><button aria-label="Close">Close a page widget</button></body>')
    uber.close_known_modals(client,tab)
    assert client.evaluate(tab,'fixtureEvents')==[]
    install(client,tab,'''<body><div data-baseweb="modal"><h1>Torta</h1>
      <button data-testid="baseui-modal-close" aria-label="Close">Close</button>
      <button data-testid="add-to-cart-button">Add 1 to order</button>
    </div></body>''')
    with pytest.raises(InteractionError,match='unowned dialog'):
        uber.close_known_modals(client,tab)
    assert client.evaluate(tab,'!!document.querySelector("[data-testid=add-to-cart-button]")')
    assert client.evaluate(tab,'fixtureEvents')==[]


def test_ubereats_persistent_corner_notice_is_rechecked_without_second_click(page, monkeypatch):
    client, tab = page
    monkeypatch.setattr(client, "_deferred_cookie_tab", None, raising=False)
    monkeypatch.setattr(client, "_cookie_recovery", None, raising=False)
    install(client, tab, '''<head><style>
      #privacy-cookie-banners-root{position:fixed;bottom:0;right:0;background:white;padding:30px}
      button{padding:20px}
    </style></head><body>
      <button data-testid="modality-option-PICKUP">Pickup</button>
      <div id="privacy-cookie-banners-root" role="dialog">
        <button data-tracking-name="cookie-preferences-sloo-opt-out">Opt out</button>
        <button data-tracking-name="cookie-preferences-sloo-opt-in">Got it</button>
      </div>
    </body>''')
    uber.close_known_modals(client, tab)
    assert client._cookie_recovery == {"reason": "notice_persisted", "notice": "deferred"}
    uber.close_known_modals(client, tab)
    client.evaluate(tab, "document.querySelector('#privacy-cookie-banners-root').style.inset='0'")
    with pytest.raises(InteractionError, match="became blocking"):
        uber.close_known_modals(client, tab)
    clicks = [e for e in client.evaluate(tab, 'fixtureEvents') if e['type'] == 'click']
    assert len(clicks) == 1 and clicks[0]['trusted']


def test_grubhub_category_expansion_bound_to_category_footer(page):
    from grubhub_category_recovery import TABS
    client, tab = page
    install(client, tab, '''<body>
      <input name="orderMethod" type="radio" value="PICKUP" checked>
      <li role="tab" id="menuNavCategory123">Snacks</li>
      <div data-testid="Item1-123" impressionid="Snacks">
        <article class="restaurant-menu-item">Chips <button>View more items</button></article>
      </div>
      <div data-testid="restaurant-menu-section-footer-123">
        <button onclick="this.textContent='Expanded'"><span>View more items</span></button>
      </div>
      <button>View more items</button>
      <a href="https://example.invalid/">View more items</a></body>''')
    state = client.evaluate(tab, TABS)
    more, = state['more']
    assert more == 'restaurant-menu-section-footer-123' and state['mode'] == 'PICKUP'
    client.click(tab, f'[data-testid="{more}"] button:has-text("View more items")')
    assert client.evaluate(tab, TABS)['more'] == []


def test_grubhub_menu_refusal_ignores_hidden_and_item_notices(page):
    from grubhub_order_mode import ORDER_MODE_STATE_JS
    client, tab = page
    install(client, tab, """<body>
      <article><p>This menu isn't available right now</p></article>
      <h3 hidden>This menu isn’t available right now</h3>
      <div data-testid="restaurant-order-settings">Closed</div></body>""")
    state = client.evaluate(tab, ORDER_MODE_STATE_JS)
    assert state["order_settings_closed"] and not state["menu_unavailable_banner"]
    client.evaluate(tab, "document.querySelector('h3').hidden = false")
    assert client.evaluate(tab, ORDER_MODE_STATE_JS)["menu_unavailable_banner"]


def test_native_first_scroll_mounts_lazy_menu(page):
    client, tab = page
    install(client, tab, '''<body style="height:145vh"><h2>Soup</h2>
        <div id="menu" style="margin-top:75vh"></div></body>''', '''
        window.addEventListener('scroll', () => {
          if (scrollY > 0 && fixtureEvents.some(e => e.type === 'wheel' && e.trusted)) {
            document.getElementById('menu').innerHTML =
              '<div data-testid="store-item-17"><span data-testid="rich-text">Chili</span></div>';
          }
        });
    ''')
    result = uber.scroll_until_stable(client, tab, max_passes=8)
    frames = result['progress']['scroll_trace']
    assert frames[0]['observed_item_count'] == 0 and frames[1]['motion'] == 'initial_nudge'
    assert [item['item_id'] for item in result['items']] == ['17']
    assert result['progress']['stop_reason'] == 'bottom_stable'


def test_native_scroll_stall_restarts_with_only_the_reloaded_cards(page, monkeypatch):
    import menu_browser_interactions as ui
    client, tab = page
    # This local fixture has no external route. Only the current blank tab
    # can be refreshed, and only for this test.
    assert client.evaluate(tab, 'location.href') == 'about:blank'
    monkeypatch.setattr(client, 'route_verified', True)
    def menu(item):
        return f'''<body style="height:140vh">
            <div data-testid="store-item-{item}"><span data-testid="rich-text">Soup</span></div>
            </body>'''
    install(client, tab, menu('old'), '''
        window.preventMovement = true;
        for (const type of ["wheel", "keydown"])
          document.addEventListener(type, e=>e.preventDefault(), {passive:false});
    ''')

    def restore():
        assert client.evaluate(tab, "location.href === 'about:blank' && !window.preventMovement")
        install(client, tab, menu('new'))

    result = uber.scroll_until_stable(
        client, tab, max_passes=10, reload_on_stall=lambda: ui.reload_stalled_menu(
            client, tab, matches_url=lambda url: url == 'about:blank', restore=restore))
    recovery = result['progress']['scroll_reload']
    assert recovery['inputs'] == ['wheel_down', 'page_down', 'wheel_down']
    assert recovery['outcome'] == 'bottom_reached'
    assert [c['item_id'] for c in result['items']] == ['new']
