"""BeyondMenu transport/safety and blocker contracts; no live requests."""
import argparse
import json
from unittest.mock import Mock

import pytest
import requests

import camoufox_rest_client as transport
from menu_browser_interactions import InteractionError
import scrape_beyondmenu_menu as scraper
from beyondmenu_discovery import DOCUMENT_JS, RENDERED_CATALOG_JS
from test_beyondmenu_catalog import document, snapshot
from test_beyondmenu_fulfillment import receipt


PROXY = {'host': 'proxy.test', 'port': 8000, 'username': 'fixture', 'password': 'fixture'}
ABSENT = {'present': False, 'visible': False}
CLOSED = {'present': True, 'visible': False}
OPEN = {'present': True, 'visible': True, 'heading': 'Online ordering is closed now',
        'has_order_ahead': True, 'has_close': True}


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    monkeypatch.setattr(scraper.time, 'sleep', lambda _: None)
    monkeypatch.setattr('menu_browser_interactions.time.sleep', lambda _: None)
    # This module checks transport/cleanup; mode UI/source agreement has its
    # own tests and proxied end-to-end validation.
    monkeypatch.setattr(scraper,'select_order_mode',lambda *a,**k:receipt())
    monkeypatch.setattr(scraper,'verify_server_context',lambda *a,**k:{'state':{}})
    monkeypatch.setattr('beyondmenu_discovery.guarded_expression',lambda expression,receipt:expression)
    monkeypatch.setattr('beyondmenu_discovery.verify_context',lambda *a,**k:None)


def args(tmp_path):
    return argparse.Namespace(server='http://fixture-service', user='owned-profile',
        url='https://www.beyondmenu.com/33250/wyandotte/fixture.aspx',
        latitude=42.2, longitude=-83.2, timezone='America/Detroit', output=tmp_path/'pickup/capture.json',no_options=True)


def capture_client(monkeypatch, *, proxy=PROXY):
    client = Mock(proxy=proxy, route_verified=True)
    client.health.return_value = True
    client.open_tab.return_value = 'owned'
    monkeypatch.setattr(scraper, 'CamoufoxRestClient', lambda *a: client)
    return client


@pytest.mark.parametrize('state', [ABSENT, CLOSED])
def test_no_visible_blocker_produces_no_input(state):
    client = Mock(); client.evaluate.return_value = state
    assert scraper.dismiss_closed_now_modal(client, 'owned') == {'seen': False}
    client.click.assert_not_called()


@pytest.mark.parametrize('ahead, action, selector', [
    (True, 'order_ahead', '.oocnp-root #cph_onlineOrderingClosedNowPopupCtrl_hlOrderAhead'),
    (False, 'close_button', '.oocnp-root .oocnp-title-close'),
])
def test_native_dismissal_waits_until_modal_is_hidden(ahead, action, selector):
    client = Mock()
    state = {**OPEN, 'has_order_ahead': ahead}
    client.evaluate.side_effect = [state, state, state, CLOSED]
    result = scraper.dismiss_closed_now_modal(client, 'owned')
    assert result == {'seen': True, 'heading': OPEN['heading'], 'action': action,
                      'dismissed': True, 'order_ahead_offered': ahead}
    client.click.assert_called_once_with('owned', selector)
    client.press.assert_not_called()


def test_click_failure_never_falls_back_to_second_control():
    client = Mock(); client.evaluate.return_value = OPEN
    client.click.side_effect = requests.ConnectionError('fixture')
    with pytest.raises(requests.ConnectionError): scraper.dismiss_closed_now_modal(client, 'owned')
    assert client.click.call_count == 1


def test_changed_controls_without_root_disappearance_is_not_success():
    client = Mock()
    client.evaluate.side_effect = [OPEN, OPEN] + [{**OPEN, 'has_order_ahead': False}] * 20
    with pytest.raises(InteractionError, match='did not close'):
        scraper.dismiss_closed_now_modal(client, 'owned')
    assert client.click.call_count == 1


@pytest.mark.parametrize('state', [None, {}, {'present': True, 'visible': 'false'},
    {**OPEN, 'present': False}, {**OPEN, 'heading': 'Sign in to continue'},
    {**OPEN, 'has_order_ahead': 1}, {**OPEN, 'has_order_ahead': False, 'has_close': False}])
def test_unreadable_or_unknown_dialog_never_generates_input(state):
    client = Mock(); client.evaluate.return_value = state
    with pytest.raises(InteractionError): scraper.dismiss_closed_now_modal(client, 'owned')
    client.click.assert_not_called()


def test_proxy_required_before_health_or_target(tmp_path, monkeypatch):
    client = capture_client(monkeypatch, proxy=None)
    with pytest.raises(RuntimeError, match='home/direct'):
        scraper.scrape(args(tmp_path))
    client.health.assert_not_called(); client.open_tab.assert_not_called()
    assert not args(tmp_path).output.exists()


def test_wrong_backend_is_rejected_before_target(tmp_path, monkeypatch):
    client = capture_client(monkeypatch); client.health.return_value = False
    with pytest.raises(RuntimeError, match='official-camoufox'):
        scraper.scrape(args(tmp_path))
    client.open_tab.assert_not_called()
    assert not list(tmp_path.rglob('capture.json'))


def test_unverified_open_cannot_read_menu_or_publish(tmp_path, monkeypatch):
    client = capture_client(monkeypatch); client.route_verified = False
    with pytest.raises(transport.ProxyVerificationError): scraper.scrape(args(tmp_path))
    client.evaluate.assert_not_called()
    client.close_tab.assert_called_once_with('owned'); client.close_session.assert_not_called()
    assert not list(tmp_path.rglob('capture.json'))


def test_stuck_blocker_stops_capture_and_closes_only_its_tab(tmp_path, monkeypatch):
    client = capture_client(monkeypatch); client.evaluate.return_value = OPEN
    with pytest.raises(InteractionError, match='did not close'): scraper.scrape(args(tmp_path))
    assert all(c.args[1] == scraper.MODAL_STATE_JS for c in client.evaluate.call_args_list)
    client.click.assert_called_once(); client.close_tab.assert_called_once_with('owned')
    client.close_session.assert_not_called()
    assert not list(tmp_path.rglob('capture.json'))


def test_failed_mode_selection_stops_before_catalog_and_preserves_main(tmp_path,monkeypatch):
    from beyondmenu_fulfillment import FulfillmentError
    client=capture_client(monkeypatch);client.evaluate.return_value=ABSENT
    options=args(tmp_path);options.output.parent.mkdir();options.output.write_text(json.dumps({'schema_version':4,'result':[snapshot()['items'][0]],'source_url':options.url,'order_mode':'pickup','order_mode_verified':True,'fulfillment':receipt()}))
    original=options.output.read_bytes()
    def fail(*a,**kw):raise FulfillmentError('Context not verified')
    monkeypatch.setattr(scraper,'select_order_mode',fail)
    with pytest.raises(FulfillmentError):scraper.scrape(options)
    assert options.output.read_bytes()==original
    assert client.evaluate.call_count==1
    client.close_tab.assert_called_once_with('owned')


def test_late_blocker_input_timeout_during_catalog_is_not_retried_as_data_read(tmp_path,monkeypatch):
    client=capture_client(monkeypatch);seen={'modal_reads':0,'documents':0}
    def evaluate(tab,expr,**kwargs):
        if expr==scraper.MODAL_STATE_JS:
            seen['modal_reads']+=1
            return ABSENT if seen['modal_reads']==1 else OPEN
        if expr==DOCUMENT_JS:
            seen['documents']+=1;return document()
        raise AssertionError('No rendered read after unverified blocker input')
    client.evaluate.side_effect=evaluate;client.click.side_effect=requests.Timeout('native input unverified')
    with pytest.raises(InteractionError):scraper.scrape(args(tmp_path))
    assert seen['documents']==1 and client.click.call_count==1
    assert not args(tmp_path).output.exists()


@pytest.mark.parametrize('failure', [requests.ConnectionError('fixture'), KeyboardInterrupt()])
def test_extraction_failure_or_interrupt_cleans_up_without_publishing(tmp_path, monkeypatch, failure):
    client = capture_client(monkeypatch); client.evaluate.side_effect = [ABSENT, failure, failure]
    with pytest.raises(type(failure)): scraper.scrape(args(tmp_path))
    client.close_tab.assert_called_once_with('owned'); client.close_session.assert_not_called()
    assert not list(tmp_path.rglob('capture.json'))


@pytest.mark.parametrize('extracted', [None, [], {}, {'items': []}, {'items': [None]}, {'items': [{}]}])
def test_empty_or_invalid_extraction_cannot_appear_successful(tmp_path, monkeypatch, extracted):
    client = capture_client(monkeypatch)
    client.evaluate.side_effect = [ABSENT, extracted, args(tmp_path).url]
    with pytest.raises(ValueError): scraper.scrape(args(tmp_path))
    client.close_tab.assert_called_once_with('owned')
    assert not args(tmp_path).output.exists()


def test_shared_egress_precedes_target_and_raw_card_shape_is_preserved(tmp_path, monkeypatch):
    options = args(tmp_path)
    client = transport.CamoufoxRestClient(options.server, options.user, PROXY,
                                         direct_egress_resolver=lambda: '198.51.100.1')
    monkeypatch.setattr(scraper, 'CamoufoxRestClient', lambda *a: client)
    monkeypatch.setattr(client, 'health', lambda: True)
    calls = []
    def post(path, body, **kwargs):
        calls.append((path, body))
        if path == '/tabs':
            assert body['url'] == transport.EGRESS_URLS[0] and body['proxy'] == PROXY
            return {'tabId': 'owned'}
        if path.endswith('/navigate'):
            assert calls[-2][1].get('expression') == 'document.body.innerText.trim()'
            return {}
        expression = body.get('expression')
        if expression == 'document.body.innerText.trim()': return {'result': '203.0.113.2'}
        if expression == scraper.MODAL_STATE_JS: return {'result': ABSENT}
        if expression == DOCUMENT_JS: return {'result': document()}
        if expression == RENDERED_CATALOG_JS: return {'result': snapshot()}
        raise AssertionError('Unexpected fixture operation')
    monkeypatch.setattr(client, '_post', post)
    close = Mock(); monkeypatch.setattr(client, 'close_tab', close)
    close_session = Mock(); monkeypatch.setattr(client, 'close_session', close_session)
    scraper.scrape(options)
    capture = json.loads(options.output.read_text())
    assert capture['capture_backend'] == 'official-camoufox' and capture['proxy_verified'] is True
    assert capture['result'][0] == {**snapshot()['items'][0], 'price_amount': '7.49', 'price_is_starting': True}
    assert capture['catalog_complete'] is True and capture['complete'] is False
    assert capture['hidden_item_count'] == 1 and capture['displayed_item_count'] == 1
    assert capture['hidden_sections'] == ['Lunch'] and capture['hidden_items_note']['status'] == 'UNCONFIRMED'
    assert capture['options_captured'] is False and capture['order_mode'] == 'pickup'
    assert capture['order_mode_verified'] is True
    assert calls[2] == ('/tabs/owned/navigate', {'url': options.url})
    close.assert_called_once_with('owned'); close_session.assert_not_called()


def test_shared_egress_failure_does_not_retry_or_navigate(tmp_path, monkeypatch):
    options = args(tmp_path)
    client = transport.CamoufoxRestClient(options.server, options.user, PROXY,
                                         direct_egress_resolver=lambda: '198.51.100.1')
    monkeypatch.setattr(scraper, 'CamoufoxRestClient', lambda *a: client)
    monkeypatch.setattr(client, 'health', lambda: True)
    post = Mock(side_effect=[{'tabId': 'owned'}, {'result': '198.51.100.1'}])
    monkeypatch.setattr(client, '_post', post)
    close = Mock(); monkeypatch.setattr(client, 'close_tab', close)
    with pytest.raises(transport.ProxyVerificationError): scraper.scrape(options)
    assert post.call_count == 2
    close.assert_called_once_with('owned')
    assert not list(tmp_path.rglob('capture.json'))
