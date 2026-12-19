"""Same-tab navigation interruptions during an observed Toast page challenge."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import menu_browser_interactions as browser
import toast_discovery
from test_toast_graphql_integration import URL, setup_run, toast
from toast_test_support import inventory_snapshot


PENDING = {'url': URL, 'title': 'Just a moment...'}


def failure(code):
    response = requests.Response()
    response.status_code = code
    return requests.HTTPError('sensitive endpoint', response=response)


@pytest.fixture
def clock(monkeypatch):
    now = 0

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(browser.time, 'monotonic', lambda: now)
    monkeypatch.setattr(browser.time, 'sleep', sleep)
    return browser.time.monotonic


def test_modern_greek_target_interruption_resumes_without_recovery(tmp_path, monkeypatch, clock, capsys):
    # The failed evening run spent six seconds polling, then a transport
    # failure ended target verification. Replay that order with saved details.
    args, items, clients, _ = setup_run(tmp_path, monkeypatch)
    factory = toast.CamoufoxRestClient

    def interrupted(*params):
        client = factory(*params)
        normal = client.evaluate.side_effect

        def read(tab, js, **kwargs):
            if js == toast.PAGE_IDENTITY_JS:
                assert tab == 'tab'
                if clock() < 6:
                    return PENDING
                if clock() == 6:
                    raise failure(502)
            return normal(tab, js, **kwargs)

        client.evaluate.side_effect = read
        return client

    monkeypatch.setattr(toast, 'CamoufoxRestClient', interrupted)
    toast.scrape(args)
    attempts = json.loads(Path(str(args.output) + '.attempts.json').read_text())
    target = attempts['stages']['target']['attempts']
    assert len(target) == 1 and target[0]['outcome'] == 'success'
    assert sorted(clients[0].api_items) == sorted(row['item_id'] for row in items)
    clients[0].refresh.assert_not_called()
    clients[0].current_tab.assert_not_called()
    clients[0].open_tab.assert_called_once()
    diagnostic = capsys.readouterr().err
    assert '502' in diagnostic and 'sensitive endpoint' not in diagnostic


def test_persistent_transport_loss_cannot_reset_wait_or_imply_clearance(clock):
    client = Mock()
    client.evaluate.side_effect = [PENDING] + [requests.Timeout()] * 61
    result = toast.verify_or_wait_branded_target(client, 'tab', URL)
    assert result == {'status': 'challenge_timeout', 'reason': 'just a moment'}
    assert clock() == browser.PAGE_CHALLENGE_TIMEOUT_S
    client.refresh.assert_not_called()


def test_missing_tab_returns_to_recovery_without_waiting(clock):
    client = Mock()
    client.evaluate.side_effect = [PENDING, failure(404)]
    result = toast.verify_or_wait_branded_target(client, 'tab', URL)
    assert result['status'] == 'unreachable' and result['http_status'] == 404
    assert clock() == 0


def test_without_challenge_first_read_failure_still_goes_to_recovery(clock):
    client = Mock()
    client.evaluate.side_effect = failure(502)
    assert toast.verify_or_wait_branded_target(client, 'tab', URL)['status'] == 'unreachable'
    assert client.evaluate.call_count == 1


@pytest.mark.parametrize('match', [True, False])
def test_interrupted_signature_requires_rechecking_restaurant_and_signature(clock, match):
    client = Mock()
    source = URL.replace('malekalkabob.com/order/', 'order.toasttab.com/online/')
    branded = URL
    redirects = [PENDING, {'url': branded}, requests.ConnectionError(),
                 {'url': branded if match else 'https://example.test/order/wrong'}]
    if match:
        redirects.append({'hasItemCard': True, 'hasToastAsset': True, 'hasFulfillmentPanel': True})
    client.evaluate.side_effect = redirects
    result = toast.verify_or_wait_branded_target(client, 'tab', source)
    assert result['status'] == ('match' if match else 'mismatch')
    assert client.evaluate.call_args_list[3].args == ('tab', toast.PAGE_IDENTITY_JS)


def test_snapshot_transport_gap_waits_for_new_complete_inventory(tmp_path, clock):
    client = Mock()
    full = inventory_snapshot([{'item_id': 'one', 'section': 'Main', 'name': 'One', 'price': '$5'}], URL)
    pending = {**full, 'cards': [], 'signature': {'title': PENDING['title']}}

    def evaluate(tab, expression):
        if clock() < 6:
            return pending
        if clock() < 18:
            raise failure(502)
        return full

    client.evaluate.side_effect = evaluate
    items, proof = toast_discovery.discover_menu(client, 'tab', 'snapshot', tmp_path/'items.json', URL, URL)
    assert proof['complete'] and [i['item_id'] for i in items] == ['one']
    assert clock() > 18
    client.refresh.assert_not_called()
