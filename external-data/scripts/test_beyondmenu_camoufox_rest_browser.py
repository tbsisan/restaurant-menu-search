"""Opt-in BeyondMenu native-input checks on about:blank fixtures only.

Set BEYONDMENU_TEST_REST to the official service. No external source is visited.
"""
import json
import os
from pathlib import Path
from unittest.mock import patch
import uuid

import pytest
import requests

from camoufox_rest_client import CamoufoxRestClient
from beyondmenu_catalog import RENDERED_CATALOG_JS
from beyondmenu_fulfillment import STATE_JS
from menu_browser_interactions import InteractionError
import scrape_beyondmenu_menu as scraper


@pytest.fixture(scope='module')
def browser():
    server = os.environ.get('BEYONDMENU_TEST_REST')
    if not server:
        pytest.skip('Set BEYONDMENU_TEST_REST for local native-input fixtures')
    with patch('camoufox_rest_client.read_proxy_environment', return_value=None):
        client = CamoufoxRestClient(server, 'beyondmenu-local-tests-' + uuid.uuid4().hex[:12])
    assert client.health(), 'Official Camoufox REST is required'
    try:
        tab = client.open_tab('about:blank', 42.2, -83.2, 'America/Detroit')
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code == 429:
            pytest.skip('Browser capacity is busy; existing sessions left untouched')
        raise
    try:
        yield client, tab
    finally:
        client.close_tab(tab)


@pytest.fixture
def page(browser):
    client, tab = browser
    client._post(f'/tabs/{tab}/navigate', {'url': 'about:blank'})
    return client, tab


@pytest.mark.parametrize('html,notice', [
    ('<div class="sh-online-ordering-disabled-message">Not accepting orders</div>', True),
    ('<div role="dialog">This restaurant is not accepting orders.</div>', True),
    ('<div hidden role="dialog">Not accepting orders</div>', False),
    ('<div class="menu-description">Not accepting orders</div>', False),
    ('<div class="sh-online-ordering-disabled-message">Not accepting online orders</div>', True),
    ('<div id="cph_cartCtrl_divCartRoot"><div class="bm-error-label-text">'
     'This restaurant is not accepting online orders</div></div>', True),
    ('<div role="dialog">Sorry, this restaurant is no longer accepting orders. Try another.</div>', True),
    ('<div>Sorry, this restaurant is no longer accepting orders...</div>', True),
    ('<div hidden role="dialog">Sorry, this restaurant is no longer accepting orders.</div>', False),
    ('<div class="oocnp-root">Online ordering is closed now. Order ahead</div>', False),
    ('<div class="menu-description">Not accepting online orders</div>', False),
])
def test_disabled_ordering_needs_a_visible_store_notice(page,html,notice):
    client,tab=page
    client.evaluate(tab,'document.body.innerHTML = '+json.dumps(html))
    state=client.evaluate(tab,STATE_JS)
    assert bool(state['public_state']['ordering_notice']) is notice


def test_only_explicit_fixed_asap_in_the_open_editor_counts(page):
    client,tab=page
    html='<div id="cph_orderSettingsCtrl_updatePanel">ASAP<br>Future orders not allowed</div>'
    client.evaluate(tab,'document.body.innerHTML = '+json.dumps(html))
    assert client.evaluate(tab,STATE_JS)['fixed_asap']
    client.evaluate(tab,"document.querySelector('div').innerHTML += '<a id=\"cph_orderSettingsCtrl_asapLaterPickerCtrl_hlAsap\" data-disabled=\"true\">ASAP</a>'")
    assert not client.evaluate(tab,STATE_JS)['fixed_asap']
    client.evaluate(tab,"document.querySelector('div').innerText = 'ASAP'")
    assert not client.evaluate(tab,STATE_JS)['fixed_asap']


def install(client, tab, *, ahead=True, stuck=False, heading='Online ordering is closed now'):
    html = '''<head><style>
      body{margin:0;font:18px sans-serif;background:#f5f5f5}
      .oocnp-root{position:fixed;inset:90px;background:white;padding:40px;z-index:100}
      a{display:inline-block;padding:22px;background:#eee;margin:15px}
      .oocnp-title-close{float:right}
      #menu{padding:40px}.hidden{display:none}
    </style></head><body>
      <a class="oocnp-title-close" id="outside-close">Unrelated page control</a>
      <div class="oocnp-root">
        <a class="oocnp-title-close" href="#">Close</a>
        <div class="oocnp-header-text">__HEADING__</div>
        <div style="__AHEAD_STYLE__"><a id="cph_onlineOrderingClosedNowPopupCtrl_hlOrderAhead" href="#">I plan on ordering ahead</a></div>
      </div>
      <div id="menu"><h2 class="menu-groupheader-name">Dinner</h2>
        <div class="menu-item-link-wrapper"><span class="menu-item-link-itemname">General Tso <i class="material-icons">whatshot</i></span>
          <span class="menu-item-link-price-variant">$11.80+</span><span class="menu-item-link-spicy"></span></div>
        <section class="hidden"><h2 class="menu-groupheader-name">Lunch</h2>
          <div class="menu-item-link-wrapper"><span class="menu-item-link-itemname">Lunch dish</span>
          <span class="menu-item-link-price-variant">$9.20</span></div></section>
      </div>
    </body>'''.replace('__HEADING__', heading).replace('__AHEAD_STYLE__', '' if ahead else 'display:none')
    expression = '''(() => {
      document.documentElement.innerHTML = __HTML__;
      window.fixtureEvents=[];window.fixtureLastMove=null;
      for(const type of ['mousemove','click'])document.addEventListener(type,e=>{
        if(type==='mousemove')fixtureLastMove=performance.now();
        fixtureEvents.push({type:e.type,trusted:e.isTrusted,target:e.target.id||e.target.className,
          sinceMove:fixtureLastMove===null?null:performance.now()-fixtureLastMove});
      },true);
      document.querySelectorAll('.oocnp-root a').forEach(a=>a.addEventListener('click',e=>{
        e.preventDefault();
        if(e.isTrusted && !__STUCK__)setTimeout(()=>document.querySelector('.oocnp-root').style.display='none',250);
      }));
      return true;
    })()'''.replace('__HTML__', json.dumps(html)).replace('__STUCK__', 'true' if stuck else 'false')
    client.evaluate(tab, expression)


@pytest.mark.parametrize('ahead,action,target', [
    (True, 'order_ahead', 'cph_onlineOrderingClosedNowPopupCtrl_hlOrderAhead'),
    (False, 'close_button', 'oocnp-title-close'),
])
def test_native_dismissal_and_hidden_cards(page, ahead, action, target):
    client, tab = page
    install(client, tab, ahead=ahead)
    result = scraper.dismiss_closed_now_modal(client, tab)
    assert result['dismissed'] is True and result['action'] == action
    assert client.evaluate(tab, scraper.MODAL_STATE_JS)['visible'] is False
    events = client.evaluate(tab, 'fixtureEvents')
    clicks = [e for e in events if e['type'] == 'click']
    assert len(clicks) == 1 and clicks[0]['trusted'] and clicks[0]['target'] == target
    assert len([e for e in events if e['type'] == 'mousemove' and e['trusted']]) > 1
    assert clicks[0]['sinceMove'] >= 380
    cards = client.evaluate(tab, RENDERED_CATALOG_JS)['items']
    assert [(i['name'], i['price'], i['is_displayed']) for i in cards] == [
        ('General Tso', '$11.80+', True), ('Lunch dish', '$9.20', False)]
    folder = os.environ.get('BEYONDMENU_TEST_ARTIFACTS')
    if folder:
        output = Path(folder); output.mkdir(parents=True, exist_ok=True)
        (output/(action+'.json')).write_text(json.dumps({'dismissal':result,'events':events,'cards':cards},indent=2))
        (output/(action+'.png')).write_bytes(client.screenshot(tab))


def test_stuck_modal_is_clicked_once_without_fallback(page):
    client, tab = page
    install(client, tab, stuck=True)
    with pytest.raises(InteractionError, match='did not close'):
        scraper.dismiss_closed_now_modal(client, tab)
    assert client.evaluate(tab, scraper.MODAL_STATE_JS)['visible'] is True
    clicks = [e for e in client.evaluate(tab, 'fixtureEvents') if e['type'] == 'click']
    assert len(clicks) == 1 and clicks[0]['target'] == 'cph_onlineOrderingClosedNowPopupCtrl_hlOrderAhead'


def test_unknown_closed_now_variant_is_preserved(page):
    client, tab = page
    install(client, tab, heading='Sign in to continue')
    with pytest.raises(InteractionError, match='Unrecognized'):
        scraper.dismiss_closed_now_modal(client, tab)
    assert client.evaluate(tab, scraper.MODAL_STATE_JS)['visible'] is True
    assert not [e for e in client.evaluate(tab, 'fixtureEvents') if e['type'] == 'click']
