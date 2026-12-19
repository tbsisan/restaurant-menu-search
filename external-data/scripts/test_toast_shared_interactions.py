"""Toast selectors and ownership adapt shared native interactions; no network."""
import copy
import json
from unittest.mock import Mock

import pytest
import requests

from test_toast_menu_harvest import toast
from test_toast_graphql_integration import setup_run
import toast_browser_interactions as ui


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(toast.time, 'sleep', lambda _: None)


class DialogClient:
    def __init__(self):
        self.dialog_open = False
        self.existing = False
        self.visible = True
        self.mounted = True
        self.opens = True
        self.stuck = False
        self.stuck_scroll = False
        self.controls = True
        self.can_close = True
        self.title = 'One'
        self.extracted = {'title': 'One', 'option_groups': [{'group': 'Extras', 'options': [{'name': 'Bacon', 'price': 2}]}]}
        self.events = []
        self.open_error = None
        self.other_dialogs = 0

    def evaluate(self, tab, expression, **kwargs):
        if expression == ui.ANY_DIALOG_OPEN_JS:
            return self.dialog_open or self.existing
        if 'toast-item-target' in expression:
            return {'found': self.mounted, 'visible': self.visible, 'direction': 'down', 'amount': 800,
                    'selector': 'a[data-testid="add-to-cart-one"] >> nth=0', 'name': 'One'}
        if 'toast-owned-dialog' in expression:
            if not self.dialog_open:
                return {'present': False}
            return {'present': True, 'has_content': True, 'title': self.title,
                    'can_close': self.can_close, 'other_dialogs': self.other_dialogs}
        if expression == toast.MODAL_OPTION_INPUTS_READY_JS:
            return self.controls
        if expression == toast.EXTRACT_MODAL_JS:
            return copy.deepcopy(self.extracted) if self.dialog_open else None
        raise AssertionError('Unexpected browser read: '+expression[:80])

    def click(self, tab, selector):
        self.events.append(('click', selector))
        if selector.startswith('a['):
            self.dialog_open = self.opens
            if self.open_error:
                raise self.open_error
        elif not self.stuck:
            self.dialog_open = False

    def scroll(self, tab, amount, direction='down'):
        self.events.append(('scroll', amount, direction))
        if not self.stuck_scroll:
            self.visible = True

    def press(self, tab, key):
        self.events.append(('press', key))
        if not self.stuck:
            self.dialog_open = False


def capture(client, **kwargs):
    return toast.capture_item_options(client, 'tab', {'item_id': 'one', 'section': 'Main', 'name': 'One'}, None,
                                      'dom', **kwargs)


def test_native_scroll_then_paid_capture_and_verified_owned_cleanup():
    client = DialogClient()
    client.visible = False
    result = capture(client)
    assert result['modal_capture_status'] == 'captured'
    assert result['option_groups'][0]['options'][0]['price'] == 2
    assert result['option_capture_method'] == 'toast_dom'
    assert [event[0] for event in client.events] == ['scroll', 'click', 'click']
    assert not client.dialog_open


@pytest.mark.parametrize('failure', [KeyboardInterrupt(), ValueError('invalid data'), OSError('disk full')])
def test_callback_failure_or_interrupt_cleans_up_before_propagating(failure):
    client = DialogClient()
    def interrupted(outcome):
        assert client.dialog_open and outcome['option_capture_method'] == 'toast_dom'
        raise failure
    with pytest.raises(type(failure)):
        capture(client, on_capture=interrupted)
    assert not client.dialog_open and len(client.events) == 2


def test_ambiguous_native_open_is_not_retried_and_its_dialog_is_cleaned():
    client = DialogClient()
    client.open_error = requests.Timeout('click response lost')
    with pytest.raises(requests.Timeout):
        capture(client)
    assert len(client.events) == 2 and not client.dialog_open


def test_existing_unowned_dialog_prevents_scroll_click_and_cleanup():
    client = DialogClient()
    client.existing = True
    client.visible = False
    with pytest.raises(ui.InteractionError, match='existing item dialog'):
        capture(client)
    assert client.existing and client.events == []


def test_stuck_close_is_clicked_once_and_fails_explicitly():
    client = DialogClient()
    client.stuck = True
    with pytest.raises(ui.InteractionError, match='did not close'):
        capture(client)
    assert len(client.events) == 2 and client.dialog_open


def test_partial_shell_without_close_uses_verified_native_escape():
    client = DialogClient()
    client.can_close = False
    result = capture(client)
    assert result['modal_capture_status'] == 'captured'
    assert client.events[-1] == ('press', 'Escape') and not client.dialog_open


def test_unknown_overlay_is_not_dismissed_as_an_item_dialog():
    client = DialogClient()
    client.other_dialogs = 1
    with pytest.raises(ui.InteractionError, match='Unrecognized dialog'):
        capture(client)
    assert len(client.events) == 1 and client.dialog_open


def test_unknown_dialog_after_open_is_never_claimed_or_closed(monkeypatch):
    client = DialogClient()
    evaluate = client.evaluate
    def unknown(tab, expression, **kw):
        if 'toast-owned-dialog' in expression:
            return {'present': False, 'other_dialogs': 1}
        return evaluate(tab, expression, **kw)
    monkeypatch.setattr(client, 'evaluate', unknown)
    with pytest.raises(ui.InteractionError, match='Unrecognized dialog'):
        capture(client)
    assert len(client.events) == 1 and client.dialog_open


def test_wrong_item_title_cannot_be_accepted_and_owned_dialog_is_closed():
    client = DialogClient()
    client.title = 'Another item'
    callback = Mock()
    with pytest.raises(ui.InteractionError, match='Wrong Toast item'):
        capture(client, on_capture=callback)
    callback.assert_not_called()
    assert not client.dialog_open


@pytest.mark.parametrize('invalid', [None, [], {'option_groups': None}])
def test_invalid_or_disappearing_dialog_is_not_optionless(invalid):
    client = DialogClient()
    client.extracted = invalid
    with pytest.raises(ui.InteractionError, match='invalid options'):
        capture(client)
    assert not client.dialog_open


def test_missing_card_is_a_per_item_failure_without_native_actions():
    client = DialogClient()
    client.mounted = False
    assert capture(client)['modal_capture_status'] == 'failed'
    assert client.events == []


def test_native_scroll_exhaustion_never_falls_back_to_click_autoscroll():
    client = DialogClient()
    client.visible = False
    client.stuck_scroll = True
    with pytest.raises(ui.InteractionError, match='did not enter'):
        capture(client)
    assert [event[0] for event in client.events] == ['scroll'] * 3
    assert 'window.scroll' not in ui.PREPARE_ITEM_FOR_CLICK_JS


def test_late_controls_are_polled_and_empty_options_confirmed_after_second_read(monkeypatch):
    client = DialogClient()
    client.controls = False
    client.extracted = {'title': 'One', 'option_groups': []}
    sleeps = []
    monkeypatch.setattr(toast.time, 'sleep', sleeps.append)
    result = capture(client)
    assert result['modal_capture_status'] == 'confirmed_optionless'
    assert 1.0 in sleeps and not client.dialog_open


def test_menu_readiness_accepts_late_inventory_and_rejects_string_booleans():
    client = Mock()
    client.evaluate.side_effect = [None, 'true', [], [{'item_id': 'one'}]]
    assert ui.wait_for_menu(client, 'tab', 'inventory') == [{'item_id': 'one'}]
    assert client.evaluate.call_count == 4


def test_browser_loss_during_readiness_propagates_without_wait_retries():
    client = Mock()
    client.evaluate.side_effect = requests.ConnectionError('lost')
    with pytest.raises(requests.ConnectionError):
        ui.wait_for_menu(client, 'tab', 'inventory')
    assert client.evaluate.call_count == 1


def setup_dom_run(tmp_path, monkeypatch, page):
    args, items, clients, _ = setup_run(tmp_path, monkeypatch)
    args.options_method = 'dom'
    page.title = items[0]['name']
    factory = toast.CamoufoxRestClient
    def browser(*a):
        client = factory(*a)
        old_evaluate = client.evaluate.side_effect
        client.evaluate.side_effect = lambda tab, js, **kw: old_evaluate(tab, js, **kw) if js in (toast.EXTRACT_MENU_JS, toast.DISCOVERY_SNAPSHOT_JS, toast.PAGE_IDENTITY_JS, 'location.href') else page.evaluate(tab, js, **kw)
        client.click.side_effect = page.click
        client.scroll.side_effect = page.scroll
        client.press.side_effect = page.press
        return client
    monkeypatch.setattr(toast, 'CamoufoxRestClient', browser)
    return args, items, clients


def test_batch_checkpoints_before_reading_pause_and_retains_success_on_close_failure(tmp_path, monkeypatch):
    page = DialogClient()
    page.stuck = True
    args, items, clients = setup_dom_run(tmp_path, monkeypatch, page)
    observed = []
    def reading_pause(*a):
        document = json.loads(args.output.read_text())
        entry = next(item for item in document['result'] if item['item_id'] == items[0]['item_id'])
        assert entry['modal_capture_status'] == 'captured'
        assert page.dialog_open
        observed.append(True)
        return 0
    monkeypatch.setattr(toast.Pacer, 'wait', reading_pause)
    with pytest.raises(ui.InteractionError, match='did not close'):
        toast.scrape(args)
    assert observed == [True]
    assert len(page.events) == 2
    clients[0].close_tab.assert_called_once_with('tab')


def test_transport_loss_during_cleanup_cannot_overwrite_durable_success_as_failure(tmp_path, monkeypatch):
    page = DialogClient()
    args, items, clients = setup_dom_run(tmp_path, monkeypatch, page)
    native_click = page.click
    def close_error(tab, selector):
        if selector.startswith('['):
            raise requests.ConnectionError('browser disappeared during cleanup')
        return native_click(tab, selector)
    page.click = close_error
    with pytest.raises(ui.InteractionError, match='captured options checkpointed'):
        toast.scrape(args)
    document = json.loads(args.output.read_text())
    first = next(item for item in document['result'] if item['item_id'] == items[0]['item_id'])
    assert first['modal_capture_status'] == 'captured' and 'modal_error' not in first
    assert not document['complete'] and len(page.events) == 1
    clients[0].current_tab.assert_not_called()


def test_failed_dom_checkpoint_cleans_up_without_marking_capture_success(tmp_path, monkeypatch):
    page = DialogClient()
    args, _, clients = setup_dom_run(tmp_path, monkeypatch, page)
    original_write = toast.write_checkpoint
    writes = []
    def failed_write(*a, **kw):
        if writes:
            assert page.dialog_open
            raise OSError('disk full during item checkpoint')
        result = original_write(*a, **kw)
        writes.append(args.output.read_bytes())
        return result
    monkeypatch.setattr(toast, 'write_checkpoint', failed_write)
    with pytest.raises(OSError):
        toast.scrape(args)
    assert not page.dialog_open and args.output.read_bytes() == writes[0]
    assert not any('modal_capture_status' in entry for entry in json.loads(writes[0])['result'])
    clients[0].close_tab.assert_called_once_with('tab')
