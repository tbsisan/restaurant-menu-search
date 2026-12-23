"""Optional Toast adapter/native-input checks on about:blank fixtures only."""
from unittest.mock import patch

import pytest
import requests

from test_menu_browser_interactions_rest import browser, page, install
import scrape_toast_menu as toast
from menu_browser_interactions import InteractionError


def client_for(page):
    owner, tab = page
    with patch('camoufox_rest_client.read_proxy_environment', return_value=None):
        client = toast.CamoufoxRestClient(owner.server, owner.user_id)
    return client, tab


def menu_fixture(client, tab, *, offscreen=False, close_button=True):
    install(client, tab, '''<head><style>
      body{margin:0;padding:80px;height:4000px} a{display:block;padding:30px;background:white}
      .main{margin-top:__MARGIN__px}
      [role=dialog]{position:fixed;inset:40px;background:white;padding:40px;z-index:10}
      button{padding:25px}
    </style></head><body><h3>Featured Items</h3>
      <a data-testid="add-to-cart-fixture-item" href="#"><h3 class="headerText">Fixture item</h3></a>
      <h3>Main</h3><div class="main"><a data-testid="add-to-cart-fixture-item" href="#">
      <h3 class="headerText">Fixture item</h3></a></div>
    </body>'''.replace('__MARGIN__', '1800' if offscreen else '0'), '''
      document.querySelectorAll('a').forEach(a=>a.onclick=e=>{
        e.preventDefault();if(!e.isTrusted)return;
        window.fixtureClickedMain=!!a.closest('.main');
        const dialog=document.createElement('div');dialog.setAttribute('role','dialog');
        dialog.className='itemModalWrapper';dialog.setAttribute('aria-labelledby','menu-item-modal-header');
        dialog.innerHTML=`__CLOSE__
          <div data-testid="modal-content"><h2 id="menu-item-modal-header">Fixture item</h2></div>
          <div data-testid="selection-list"><div class="modSectionTitle"><h3>Extras</h3></div>
          <div class="modSectionSubtitle">Optional</div><input type="checkbox" id="bacon">
          <label for="bacon">Bacon +$2.00</label></div>`;
        if(dialog.querySelector('button'))dialog.querySelector('button').onclick=e=>{if(e.isTrusted)dialog.remove()};
        document.body.append(dialog);
      });
      document.addEventListener('keydown',e=>{
        if(e.isTrusted&&e.key==='Escape')document.querySelector('.itemModalWrapper')?.remove();
      });
    '''.replace('__CLOSE__', '<button data-testid="modal-close-button">Close</button>' if close_button else ''))


def capture(client, tab, **kwargs):
    return toast.capture_item_options(client, tab, {'item_id':'fixture-item', 'section':'Main', 'name':'Fixture item'},
                                      None, 'dom', **kwargs)


def events(client, tab):
    result = client.evaluate(tab, 'fixtureEvents')
    assert result and all(event['trusted'] for event in result)
    return [event['type'] for event in result]


def test_toast_legacy_dialog_uses_native_scroll_paid_options_and_owned_cleanup(page):
    client, tab = client_for(page)
    menu_fixture(client, tab, offscreen=True)
    result = capture(client, tab)
    assert result['modal_capture_status'] == 'captured'
    assert result['option_groups'][0]['options'][0]['price'] == 2
    assert client.evaluate(tab, 'fixtureClickedMain') is True
    assert client.evaluate(tab, 'Boolean(document.querySelector("[role=dialog]"))') is False
    inputs = events(client, tab)
    assert 'wheel' in inputs and inputs.count('click') == 2


def test_toast_existing_dialog_is_preserved_without_native_input(page):
    client, tab = client_for(page)
    menu_fixture(client, tab, offscreen=True)
    client.evaluate(tab, '''(()=>{const d=document.createElement('div');d.setAttribute('role','dialog');
        d.innerHTML='<h2>User dialog</h2><button data-testid="modal-close-button">Close</button>';
        document.body.append(d);return true})()''')
    with pytest.raises(InteractionError, match='existing item dialog'):
        capture(client, tab)
    assert client.evaluate(tab, 'fixtureEvents') == []
    assert client.evaluate(tab, 'document.querySelector("[role=dialog] h2").textContent') == 'User dialog'


def test_toast_keyboard_interrupt_closes_only_the_owned_dialog(page):
    client, tab = client_for(page)
    menu_fixture(client, tab)
    def interrupted(outcome):
        assert client.evaluate(tab, 'Boolean(document.querySelector("[role=dialog]"))')
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        capture(client, tab, on_capture=interrupted)
    assert not client.evaluate(tab, 'Boolean(document.querySelector("[role=dialog]"))')
    assert events(client, tab).count('click') == 2


def test_toast_lost_click_response_cleans_up_without_reopening(page, monkeypatch):
    client, tab = client_for(page)
    menu_fixture(client, tab)
    native_click = client.click
    def lost_response(tab, selector):
        native_click(tab, selector)
        if selector.startswith('a['):
            raise requests.Timeout('fixture lost click response')
    monkeypatch.setattr(client, 'click', lost_response)
    with pytest.raises(requests.Timeout):
        capture(client, tab)
    assert not client.evaluate(tab, 'Boolean(document.querySelector("[role=dialog]"))')
    assert events(client, tab).count('click') == 2


def test_toast_escape_fallback_uses_trusted_keyboard_input(page):
    client, tab = client_for(page)
    menu_fixture(client, tab, close_button=False)
    assert capture(client, tab)['modal_capture_status'] == 'captured'
    assert not client.evaluate(tab, 'Boolean(document.querySelector("[role=dialog]"))')
    assert 'keydown' in events(client, tab)


def test_toast_replacement_dialog_is_not_claimed_or_closed(page):
    client, tab = client_for(page)
    menu_fixture(client, tab)
    def replace(outcome):
        client.evaluate(tab, '''(()=>{document.querySelector('[role=dialog]').remove();
            const d=document.createElement('div');d.setAttribute('role','dialog');d.className='itemModalWrapper';
            d.innerHTML='<div data-testid="modal-content"><h2>Other item</h2></div>';
            document.body.append(d);return true})()''')
    assert capture(client, tab, on_capture=replace)['modal_capture_status'] == 'captured'
    assert client.evaluate(tab, 'document.querySelector("[role=dialog] h2").textContent') == 'Other item'
    assert events(client, tab).count('click') == 1


def test_toast_unknown_dialog_after_open_is_preserved(page):
    client, tab = client_for(page)
    menu_fixture(client, tab)
    client.evaluate(tab, '''(()=>{document.querySelectorAll('a').forEach(a=>a.onclick=e=>{
        e.preventDefault();if(!e.isTrusted)return;
        const d=document.createElement('div');d.setAttribute('role','dialog');
        d.innerHTML='<h2>Sign in</h2><button data-testid="modal-close-button">Close</button>';
        document.body.append(d)});return true})()''')
    with pytest.raises(InteractionError, match='Unrecognized dialog'):
        capture(client, tab)
    assert client.evaluate(tab, 'document.querySelector("[role=dialog] h2").textContent') == 'Sign in'
    assert events(client, tab).count('click') == 1


def test_toast_menu_readiness_waits_for_late_cards(page):
    client, tab = client_for(page)
    install(client, tab, '<body><h3>Main</h3></body>', '''
      setTimeout(()=>{const a=document.createElement('a');a.dataset.testid='add-to-cart-late';
        a.innerHTML='<h3 class="headerText">Late item</h3>';document.body.append(a)},300);
    ''')
    result = toast.wait_for_menu(client, tab, toast.EXTRACT_MENU_JS)
    assert len(result) == 1 and result[0]['item_id'] == 'late'
    assert client.evaluate(tab, 'fixtureEvents') == []
