"""Toast's shared pacing/retry integration; saved receipts and mock browsers only."""
import argparse
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import menu_capture_control as shared
import toast_capture_control as control
import toast_harvest_state as queue
from test_toast_graphql_integration import setup_run, toast, URL
from test_toast_shared_interactions import DialogClient, setup_dom_run


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(shared.time, 'sleep', lambda _: None)


def saved(args):
    return json.loads(args.output.read_bytes())


def by_id(document):
    return {item['item_id']: item for item in document['result']}


def journal(args):
    return json.loads(Path(str(args.output.resolve())+'.attempts.json').read_bytes())


def test_pacer_retains_modes_and_long_breaks_through_shared_sleep_accounting(monkeypatch):
    sleeps = []
    monkeypatch.setattr(shared.time, 'sleep', sleeps.append)
    fast = control.Pacer('fast')
    assert isinstance(fast, shared.Pacing) and .9 <= fast.wait() <= 2.2
    human = control.Pacer('human')
    human.next_break = 1
    assert 20 <= human.wait() <= 55
    human.long_breaks = False
    monkeypatch.setattr(control.random, 'random', lambda: .5)
    assert 1 <= human.wait() <= 3
    assert fast.total_slept + human.total_slept == pytest.approx(sum(sleeps))
    configured = control.Pacer(delays={'detail': 0, 'retry': .125})
    assert configured.wait() == 0 and configured.pause('retry') == .125


@pytest.mark.parametrize('error,kind,retryable', [
    (requests.Timeout('private credentials must not be saved'), 'browser_transport_error', True),
    (toast.ProxyVerificationError('bad route'), 'proxy_verification_error', False),
    (toast.InteractionError('stuck overlay'), 'toast_interaction_error', False),
    (RuntimeError('unclassified'), 'toast_operation_error', False),
    (control.ToastBatchError('stop', kind='toast_api_context_or_recipe_rejected'),
     'toast_api_context_or_recipe_rejected', False),
])
def test_classification_is_local_bounded_and_does_not_serialize_exception_text(error, kind, retryable):
    packet = control.operation_attempt(Mock(side_effect=error))
    diagnostic = control.describe_attempt(packet)
    assert diagnostic['kind'] == kind and diagnostic['retryable'] is retryable
    assert 'private credentials' not in json.dumps(diagnostic)


@pytest.mark.parametrize('error', [OSError('disk full'), KeyboardInterrupt(), TypeError('programming error')])
def test_disk_errors_interrupts_and_unclassified_programming_errors_are_not_retried(error):
    with pytest.raises(type(error)):
        control.detail_attempt(Mock(side_effect=error))


@pytest.mark.parametrize('batch', [True, False])
def test_failed_attempt_is_durable_before_restore_and_retry_success_keeps_receipt_history(tmp_path, monkeypatch, batch):
    args, items, clients, _ = setup_run(tmp_path, monkeypatch)
    if not batch:
        args.incremental_per_section = None
    original = toast.capture_item_options
    calls = []
    def operation(client, tab, item, *a, **kw):
        calls.append((item['item_id'], tab))
        if item['item_id'] == items[1]['item_id'] and len(calls) == 2:
            raise requests.ConnectionError('browser lost')
        return original(client, tab, item, *a, **kw)
    monkeypatch.setattr(toast, 'capture_item_options', operation)
    def restore(client, old, args, inventory):
        rows = by_id(saved(args))
        assert rows[items[0]['item_id']]['option_tree_complete']
        pending = rows[items[1]['item_id']]
        assert pending['capture_diagnostic']['recovery'] == 'pending'
        assert 1 <= pending['capture_diagnostic']['retry_delay_s'] <= 2
        assert 'modal_attempts' not in pending and 'modal_capture_status' not in pending
        client._toast_options_context = None
        return 'restored'
    monkeypatch.setattr(toast, 'recover_capture_context', restore)
    toast.scrape(args)
    document = saved(args)
    entry = by_id(document)[items[1]['item_id']]
    assert document['complete'] and calls[-1] == (items[1]['item_id'], 'restored')
    assert [attempt['outcome'] for attempt in entry['capture_attempts']] == ['failure', 'success']
    assert entry['capture_attempts'][0]['recovery'] == 'restored'
    assert entry['capture_attempts'][-1]['attempt'] == 2 and 'modal_error' not in entry
    assert all(isinstance(attempt['elapsed_ms'], int) for attempt in entry['capture_attempts'])
    clients[0].close_tab.assert_called_once_with('restored')


def test_interrupted_recovery_keeps_prior_success_and_resumes_exact_queue(tmp_path, monkeypatch):
    args, items, _, _ = setup_run(tmp_path, monkeypatch)
    original = toast.capture_item_options
    def operation(client, tab, item, *a, **kw):
        if item['item_id'] == items[1]['item_id']:
            raise requests.ConnectionError('lost')
        return original(client, tab, item, *a, **kw)
    monkeypatch.setattr(toast, 'capture_item_options', operation)
    def interrupted(*a):
        document = saved(args)
        assert by_id(document)[items[1]['item_id']]['capture_diagnostic']['recovery'] == 'pending'
        assert document['harvest']['progress']['active_batch_pending'] == 1
        raise KeyboardInterrupt
    monkeypatch.setattr(toast, 'recover_capture_context', interrupted)
    with pytest.raises(KeyboardInterrupt):
        toast.scrape(args)
    committed = saved(args)['harvest']['selection']
    monkeypatch.setattr(toast, 'capture_item_options', original)
    args, items, clients, _ = setup_run(tmp_path, monkeypatch)
    args.user = 'different-session'
    args.incremental_per_section = None
    args.incremental_mean_per_section = .00001
    monkeypatch.setattr(queue, 'sample_incremental_items', Mock(side_effect=AssertionError('do not redraw')))
    toast.scrape(args)
    assert clients[0].api_items == [items[1]['item_id']]
    assert saved(args)['harvest']['selection'] == committed and saved(args)['complete']


def test_failed_checkpoint_prevents_recovery_and_second_detail_request(tmp_path, monkeypatch):
    args, items, _, _ = setup_run(tmp_path, monkeypatch)
    original = toast.capture_item_options
    def operation(client, tab, item, *a, **kw):
        if item['item_id'] == items[1]['item_id']:
            raise requests.ConnectionError('lost')
        return original(client, tab, item, *a, **kw)
    capture = Mock(side_effect=operation)
    monkeypatch.setattr(toast, 'capture_item_options', capture)
    write = toast.write_checkpoint
    def disk_full(path, source, final, entries, *a, **kw):
        if any(entry.get('capture_diagnostic', {}).get('recovery') == 'pending' for entry in entries):
            raise OSError('disk full')
        return write(path, source, final, entries, *a, **kw)
    monkeypatch.setattr(toast, 'write_checkpoint', disk_full)
    recover = Mock()
    monkeypatch.setattr(toast, 'recover_capture_context', recover)
    with pytest.raises(OSError):
        toast.scrape(args)
    assert capture.call_count == 2
    recover.assert_not_called()
    assert by_id(saved(args))[items[0]['item_id']]['option_tree_complete']


@pytest.mark.parametrize('restored,expected_attempts', [(None, 1), ('restored', 2)])
def test_browser_failure_stops_at_budget_without_failing_remaining_items(tmp_path, monkeypatch, restored, expected_attempts):
    args, items, _, _ = setup_run(tmp_path, monkeypatch)
    capture = Mock(side_effect=requests.Timeout('lost'))
    monkeypatch.setattr(toast, 'capture_item_options', capture)
    recover = Mock(return_value=restored)
    monkeypatch.setattr(toast, 'recover_capture_context', recover)
    with pytest.raises(RuntimeError, match='recovery failed or exhausted'):
        toast.scrape(args)
    document = saved(args)
    first = by_id(document)[items[0]['item_id']]
    assert capture.call_count == expected_attempts and recover.call_count == 1
    assert len(first['capture_attempts']) == expected_attempts
    assert all('modal_attempts' not in entry and 'modal_capture_status' not in entry for entry in document['result'])
    assert document['harvest']['progress']['active_batch_pending'] == 2 and not document['complete']


def test_fatal_api_receipt_is_referenced_without_consuming_item_failure_budget(tmp_path, monkeypatch):
    args, items, _, _ = setup_run(tmp_path, monkeypatch)
    artifact = toast.atomic_json(tmp_path/'rejected.json', {'response': 'fixture rejection'})
    capture = Mock(side_effect=toast.OptionsCaptureError('toast_api_context_or_recipe_rejected', artifact=artifact, fatal=True))
    monkeypatch.setattr(toast, 'capture_api_options', capture)
    recover = Mock()
    monkeypatch.setattr(toast, 'recover_capture_context', recover)
    with pytest.raises(RuntimeError, match='checkpoint saved'):
        toast.scrape(args)
    first = by_id(saved(args))[items[0]['item_id']]
    assert first['capture_diagnostic']['raw_artifact'] == artifact
    assert first['capture_diagnostic']['kind'] == 'toast_api_context_or_recipe_rejected'
    assert not first['capture_diagnostic']['retry_planned'] and 'modal_attempts' not in first
    assert capture.call_count == 1
    recover.assert_not_called()


def test_item_validation_failure_is_deferred_to_later_runs_and_counted_once(tmp_path, monkeypatch):
    args, items, clients, fail = setup_run(tmp_path, monkeypatch)
    fail[0] = True
    recover = Mock()
    monkeypatch.setattr(toast, 'recover_capture_context', recover)
    toast.scrape(args)
    entry = by_id(saved(args))[items[1]['item_id']]
    assert entry['modal_attempts'] == 1 and len(entry['capture_attempts']) == 1
    assert not entry['capture_diagnostic']['retry_planned']
    toast.scrape(args)
    assert by_id(saved(args))[items[1]['item_id']]['modal_attempts'] == 2
    assert clients[1].api_items == [items[1]['item_id']]
    toast.scrape(args)
    assert clients[2].api_items == [] and not saved(args)['complete']
    recover.assert_not_called()


def test_raw_receipt_disk_error_is_not_a_retryable_browser_error(tmp_path, monkeypatch):
    import toast_options_api as api
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    monkeypatch.setattr(api, 'atomic_write', Mock(side_effect=OSError('raw disk full')))
    recover = Mock()
    monkeypatch.setattr(toast, 'recover_capture_context', recover)
    with pytest.raises(OSError, match='raw disk full'):
        toast.scrape(args)
    assert len(clients[0].api_items) == 1
    recover.assert_not_called()


def test_cleanup_failure_preserves_valid_options_and_records_nonretryable_attempt(tmp_path, monkeypatch):
    page = DialogClient()
    page.stuck = True
    args, items, _ = setup_dom_run(tmp_path, monkeypatch, page)
    recover = Mock()
    monkeypatch.setattr(toast, 'recover_capture_context', recover)
    with pytest.raises(toast.InteractionError):
        toast.scrape(args)
    entry = by_id(saved(args))[items[0]['item_id']]
    assert entry['modal_capture_status'] == 'captured'
    assert entry['capture_diagnostic']['kind'] == 'toast_dialog_cleanup_error'
    assert len(entry['capture_attempts']) == 1 and not entry['capture_diagnostic']['retry_planned']
    recover.assert_not_called()


def test_dom_interrupt_after_recovery_retains_completed_failure_diagnostics(tmp_path, monkeypatch):
    page = DialogClient()
    args, items, _ = setup_dom_run(tmp_path, monkeypatch, page)
    original = toast.capture_item_options
    calls = []
    def operation(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise requests.ConnectionError('lost')
        return original(*a, **kw)
    monkeypatch.setattr(toast, 'capture_item_options', operation)
    monkeypatch.setattr(toast, 'recover_capture_context', Mock(return_value='tab'))
    monkeypatch.setattr(toast.Pacer, 'wait', Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        toast.scrape(args)
    entry = by_id(saved(args))[items[0]['item_id']]
    assert entry['modal_capture_status'] == 'captured'
    assert entry['capture_attempts'][0]['outcome'] == 'failure'
    assert entry['capture_attempts'][0]['recovery'] == 'restored'
    assert not page.dialog_open


def test_initial_wait_recovery_is_saved_in_stage_journal(tmp_path, monkeypatch):
    args, _, _, _ = setup_run(tmp_path, monkeypatch)
    factory = toast.CamoufoxRestClient
    def browser(*a):
        client = factory(*a)
        client.wait.side_effect = [requests.Timeout('wait unavailable'), None]
        return client
    monkeypatch.setattr(toast, 'CamoufoxRestClient', browser)
    monkeypatch.setattr(toast, 'recover_capture_context', Mock(return_value='restored'))
    toast.scrape(args)
    attempts = journal(args)['stages']['initial_wait']['attempts']
    assert len(attempts) == 2 and attempts[0]['recovery'] == 'restored'
    assert saved(args)['complete']


def test_final_url_recovery_saves_valid_menu_and_stage_diagnostic_before_restore(tmp_path, monkeypatch):
    args, _, _, _ = setup_run(tmp_path, monkeypatch)
    factory = toast.CamoufoxRestClient
    def browser(*a):
        client = factory(*a)
        evaluate = client.evaluate.side_effect
        failed = []
        def read(tab, js, **kw):
            if js == 'location.href' and len(client.api_items) == 2 and not failed:
                failed.append(True)
                raise requests.ConnectionError('final read unavailable')
            return evaluate(tab, js, **kw)
        client.evaluate.side_effect = read
        return client
    monkeypatch.setattr(toast, 'CamoufoxRestClient', browser)
    def restore(*a):
        document = saved(args)
        assert not document['complete'] and document['harvest']['progress']['successful'] == 2
        assert document['harvest']['control_stages']['final_url']['attempts'][0]['recovery'] == 'pending'
        assert journal(args)['stages']['final_url']['attempts'][0]['retry_planned']
        return None
    monkeypatch.setattr(toast, 'recover_capture_context', restore)
    with pytest.raises(RuntimeError, match='final_url failed'):
        toast.scrape(args)
    assert saved(args)['harvest']['control_stages']['final_url']['attempts'][0]['recovery'] == 'failed'


def test_initial_url_recovery_is_bound_to_inventory_already_read(tmp_path, monkeypatch):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    factory = toast.CamoufoxRestClient
    def browser(*a):
        client = factory(*a)
        evaluate = client.evaluate.side_effect
        inventory_seen = []
        def read(tab, js, **kw):
            if js == toast.DISCOVERY_SNAPSHOT_JS:
                inventory_seen.append(True)
            if js == 'location.href' and inventory_seen:
                raise requests.Timeout('initial URL unavailable')
            return evaluate(tab, js, **kw)
        client.evaluate.side_effect = read
        return client
    monkeypatch.setattr(toast, 'CamoufoxRestClient', browser)
    def restore(client, tab, args, inventory):
        assert inventory and all(item['item_id'] for item in inventory)
        return None
    monkeypatch.setattr(toast, 'recover_capture_context', restore)
    with pytest.raises(RuntimeError, match='initial_url failed'):
        toast.scrape(args)
    assert clients[0].api_items == [] and not args.output.exists()


def test_startup_navigation_uses_three_bounded_attempts_and_saved_backoff(tmp_path, monkeypatch):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    factory = toast.CamoufoxRestClient
    def browser(*a):
        client = factory(*a)
        client.open_tab.side_effect = [requests.Timeout('first'), requests.Timeout('second'), 'tab']
        return client
    monkeypatch.setattr(toast, 'CamoufoxRestClient', browser)
    toast.scrape(args)
    attempts = journal(args)['stages']['open']['attempts']
    assert clients[0].open_tab.call_count == 3
    assert [attempt['outcome'] for attempt in attempts] == ['failure', 'failure', 'success']
    assert all(4 <= attempt['retry_delay_s'] <= 7 for attempt in attempts[:2])
    assert all(not attempt['recovery_required'] for attempt in attempts)


def test_exhausted_startup_preserves_existing_menu_bytes_and_records_diagnostics(tmp_path, monkeypatch):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    toast.write_checkpoint(args.output, args.url, args.url, [{'item_id': 'old'}], False)
    original = args.output.read_bytes()
    factory = toast.CamoufoxRestClient
    def browser(*a):
        client = factory(*a)
        client.open_tab.side_effect = requests.Timeout('private route details')
        return client
    monkeypatch.setattr(toast, 'CamoufoxRestClient', browser)
    with pytest.raises(RuntimeError, match='attempt_limit'):
        toast.scrape(args)
    assert args.output.read_bytes() == original and clients[0].open_tab.call_count == 3
    assert len(journal(args)['stages']['open']['attempts']) == 3
    assert 'private route details' not in json.dumps(journal(args))
    clients[0].close_tab.assert_not_called()


def test_startup_journal_write_failure_prevents_retry(tmp_path, monkeypatch):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    factory = toast.CamoufoxRestClient
    def browser(*a):
        client = factory(*a)
        client.open_tab.side_effect = requests.Timeout('lost')
        return client
    monkeypatch.setattr(toast, 'CamoufoxRestClient', browser)
    monkeypatch.setattr(toast, 'atomic_json', Mock(side_effect=OSError('disk full')))
    with pytest.raises(OSError):
        toast.scrape(args)
    clients[0].health.assert_not_called()
    clients[0].open_tab.assert_not_called()


@pytest.mark.parametrize('metadata', [
    {'capture_attempts': 'invalid'},
    {'capture_attempts': [None]},
    {'capture_diagnostic': {'outcome': 'success', 'attempt': True}},
    {'capture_attempts': [{'outcome': 'failure', 'retry_delay_s': -1}]},
])
def test_damaged_attempt_metadata_stops_before_browser_and_preserves_checkpoint(tmp_path, monkeypatch, metadata):
    from menu_capture_storage import CheckpointError
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    args.output.write_text(json.dumps({'source_url': URL, 'result': [{'item_id': 'one', **metadata}]}))
    original = args.output.read_bytes()
    with pytest.raises(CheckpointError):
        toast.scrape(args)
    assert args.output.read_bytes() == original
    clients[0].health.assert_not_called()


def recovery_fixture(tmp_path):
    items = [{'item_id': 'one', 'name': 'One', 'price': '$5', 'section': 'Main'}]
    client = Mock()
    client.proxy = {'host': 'fixture'}
    client.route_verified = True
    client.current_tab.return_value = 'owned'
    client.open_tab.return_value = 'new'
    current = copy.deepcopy(items)
    observed = [URL]
    from toast_test_support import inventory_snapshot
    def evaluate(tab, js):
        if js == toast.DISCOVERY_SNAPSHOT_JS:
            return inventory_snapshot(current, observed[0])
        if js == toast.PAGE_IDENTITY_JS:
            return {'url': observed[0]}
        return copy.deepcopy(current) if js == toast.EXTRACT_MENU_JS else observed[0]
    client.evaluate.side_effect = evaluate
    args = argparse.Namespace(url=URL, output=tmp_path/'toast.json', latitude=42, longitude=-83, timezone='America/Detroit')
    return client, args, items, current, observed


def test_recovery_refreshes_only_owned_verified_tab_and_clears_stale_api_context(tmp_path):
    client, args, items, _, _ = recovery_fixture(tmp_path)
    assert toast.recover_capture_context(client, 'owned', args, items) == 'owned'
    client.refresh.assert_called_once_with('owned')
    assert client._toast_options_context is None
    client.open_tab.assert_not_called()


@pytest.mark.parametrize('change', ['lookup', 'other-tab', 'route', 'restaurant', 'mode', 'price', 'category', 'added', 'removed'])
def test_recovery_refuses_unrelated_unverified_or_changed_contexts(change, tmp_path):
    client, args, items, current, observed = recovery_fixture(tmp_path)
    if change == 'lookup': client.current_tab.side_effect = requests.ConnectionError('unavailable')
    elif change == 'other-tab': client.current_tab.return_value = 'someone-else'
    elif change == 'route': client.route_verified = False
    elif change == 'restaurant': observed[0] = 'https://other.example/order/other'
    elif change == 'mode':
        args.url = URL.split('?')[0]+'?diningOption=takeout'
        observed[0] = URL.split('?')[0]+'?diningOption=delivery'
    elif change == 'price': current[0]['price'] = '$6'
    elif change == 'category': current[0]['section'] = 'Drinks'
    elif change == 'added': current.append({'item_id': 'two', 'name': 'Two'})
    else: current.clear()
    assert toast.recover_capture_context(client, 'owned', args, items) is None
    client.open_tab.assert_not_called()
    client.close_tab.assert_not_called()
    if change in ('lookup', 'other-tab', 'route', 'restaurant'):
        client.refresh.assert_not_called()


@pytest.mark.parametrize('verified', [True, False])
def test_missing_owned_tab_reopens_only_through_verified_proxy(verified, tmp_path):
    client, args, items, _, _ = recovery_fixture(tmp_path)
    client.current_tab.return_value = None
    client.route_verified = verified
    assert toast.recover_capture_context(client, 'owned', args, items) == ('new' if verified else None)
    if not verified:
        client.close_tab.assert_called_once_with('new')


def test_interrupted_recovery_closes_only_its_new_replacement_tab(tmp_path):
    client, args, items, _, _ = recovery_fixture(tmp_path)
    client.current_tab.return_value = None
    client.wait.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        toast.recover_capture_context(client, 'owned', args, items)
    client.close_tab.assert_called_once_with('new')
