"""Persistent Toast queue contracts; real worker loop, saved receipts, no network."""
import copy
import argparse
import json
import sys
from unittest.mock import Mock

import pytest

import menu_capture_storage as storage
import toast_harvest_state as state
from test_toast_graphql_integration import setup_run, toast, URL
from test_toast_harvest_orchestrator import orchestrator


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(toast.time, 'sleep', lambda _: None)


def cards(*ids):
    return [{'item_id': key, 'name': key, 'section': 'Main'} for key in ids]


def optionless(*args, **kwargs):
    return toast.successful_modal_outcome({'option_groups': [], 'option_capture_method': 'toast_dom'})


def test_old_flat_selection_resumes_in_order_without_rng_under_changed_policy(monkeypatch):
    old = {'kind': 'incremental_per_section', 'per_section': None, 'mean_per_section': 1.5,
           'active_batch_seed': 123, 'active_batch_item_ids': ['done', 'retry', 'gone'],
           'custom_metadata': {'keep': True}}
    harvest = {'selection': copy.deepcopy(old)}
    monkeypatch.setattr(state, 'sample_incremental_items', Mock(side_effect=AssertionError('no new draw')))
    monkeypatch.setattr(state.secrets, 'randbits', Mock(side_effect=AssertionError('no new seed')))
    plan = state.select_batch(harvest, cards('done', 'retry', 'fresh'), {'done'}, mean_per_section=.00001)
    assert plan['resumed'] and plan['pending_keys'] == ['retry']
    assert harvest['selection']['active_batch_item_ids'] == old['active_batch_item_ids']
    assert harvest['selection']['active_batch_deferred_item_ids'] == ['gone']
    assert harvest['selection']['active_batch_seed'] == 123
    assert harvest['selection']['mean_per_section'] == 1.5
    assert harvest['selection']['custom_metadata'] == old['custom_metadata']
    assert old['active_batch_item_ids'] == ['done', 'retry', 'gone']


def test_reappearance_waits_for_batch_retirement_and_history_is_a_snapshot():
    harvest = {'selection': {'kind': 'incremental_per_section', 'active_batch_seed': 12,
                            'active_batch_item_ids': ['gone', 'retry'], 'active_batch_deferred_item_ids': []}}
    plan = state.select_batch(harvest, cards('retry', 'fresh'), set(), mean_per_section=100)
    assert plan['pending_keys'] == ['retry']
    plan = state.select_batch(harvest, cards('gone', 'retry', 'fresh'), set(), mean_per_section=100)
    assert plan['resumed'] and plan['pending_keys'] == ['retry']
    assert harvest['selection']['active_batch_deferred_item_ids'] == ['gone']
    old = harvest['selection']
    plan = state.select_batch(harvest, cards('gone', 'retry', 'fresh'), {'retry'}, mean_per_section=100)
    assert not plan['resumed'] and set(plan['pending_keys']) == {'gone', 'fresh'}
    assert harvest['batch_history'][0]['active_batch_deferred_item_ids'] == ['gone']
    old['active_batch_item_ids'].append('changed later')
    assert 'changed later' not in harvest['batch_history'][0]['active_batch_item_ids']


def test_sampling_uses_ordinary_categories_deduplicates_and_preserves_menu_order():
    entries = [dict(cards('first')[0], section='Featured Items')]
    entries += [dict(entry, section='Sides') for entry in cards('side1', 'side2', 'done')]
    entries += cards('first', 'last')
    selected, count = state.sample_incremental_items(
        entries, seed=9, per_section=100, mean_per_section=None, excluded_item_ids={'done'})
    assert [item['item_id'] for item in selected] == ['first', 'side1', 'side2', 'last']
    assert selected[0]['section'] == 'Main' and count == 2


def test_empty_draw_is_not_completion_and_large_mean_is_bounded():
    harvest = {}
    plan = state.select_batch(harvest, cards('pending'), set(), mean_per_section=1e-100)
    assert plan['selected_keys'] == []
    assert not state.progress(harvest, ['pending'], set(), {})['options_complete']
    selected, _ = state.sample_incremental_items(cards('a', 'b'), seed=1, per_section=None,
                                                mean_per_section=1e100, excluded_item_ids=set())
    assert len(selected) == 2


def test_progress_does_not_defer_from_partial_observations_or_count_historical_work():
    harvest = {'selection': {'active_batch_item_ids': ['done', 'retry', 'absent']}}
    before = copy.deepcopy(harvest)
    result = state.progress(harvest, ['done'], {'done', 'historical'}, {
        'historical-failure': {'modal_capture_status': 'failed', 'modal_attempts': 2}})
    assert result['successful'] == 1 and result['live_unique_items'] == 1
    assert result['active_batch_pending'] == 2 and result['deferred_items'] == 0
    assert result['terminal_modal_failure_ids'] == [] and result['options_complete']
    assert harvest == before


def test_terminal_failures_retire_queue_work_but_never_count_as_success():
    harvest = {'selection': {'active_batch_item_ids': ['done', 'retry', 'terminal']}}
    failures = {'retry': {'modal_attempts': 1}, 'terminal': {'modal_attempts': 2}}
    result = state.progress(harvest, ['done', 'retry', 'terminal'], {'done'}, failures)
    assert result['successful'] == 1 and result['failed'] == 2
    assert result['active_batch_pending'] == 1 and not result['options_complete']
    assert result['terminal_modal_failure_ids'] == ['terminal']
    plan = state.select_batch(harvest, cards('done', 'retry', 'terminal', 'new'), {'done'}, {'terminal'},
                              mean_per_section=100)
    # This legacy selection has no kind and therefore needs a new queue.
    assert set(plan['pending_keys']) == {'retry', 'new'}


def test_full_detail_queue_also_resumes_before_new_sampling(monkeypatch):
    harvest = {}
    plan = state.select_batch(harvest, cards('done', 'retry'), set())
    assert harvest['selection']['kind'] == 'all_items'
    saved_seed = harvest['selection']['active_batch_seed']
    monkeypatch.setattr(state, 'sample_incremental_items', Mock(side_effect=AssertionError('finish old queue')))
    plan = state.select_batch(harvest, cards('done', 'retry', 'new'), {'done'}, mean_per_section=100)
    assert plan['resumed'] and plan['pending_keys'] == ['retry']
    assert harvest['selection']['kind'] == 'all_items'
    assert harvest['selection']['active_batch_seed'] == saved_seed


def test_worker_commits_before_first_detail_and_resumes_across_sessions_without_draw(tmp_path, monkeypatch):
    args, items, clients, _ = setup_run(tmp_path, monkeypatch)
    original_capture = toast.capture_item_options

    def interrupt(*a, **kw):
        document = json.loads(args.output.read_bytes())
        assert document['harvest']['selection']['active_batch_item_ids'] == [item['item_id'] for item in items]
        assert document['harvest']['progress']['active_batch_pending'] == 2
        assert not any('modal_capture_status' in item for item in document['result'])
        raise KeyboardInterrupt

    monkeypatch.setattr(toast, 'capture_item_options', interrupt)
    with pytest.raises(KeyboardInterrupt):
        toast.scrape(args)
    committed = json.loads(args.output.read_bytes())['harvest']['selection']
    monkeypatch.setattr(toast, 'capture_item_options', original_capture)
    monkeypatch.setattr(state, 'sample_incremental_items', Mock(side_effect=AssertionError('must resume')))
    args.user = 'another-session'
    args.incremental_per_section = None
    args.incremental_mean_per_section = .00001
    factory = toast.CamoufoxRestClient

    def other_proxy(*a):
        client = factory(*a)
        client.proxy = {**client.proxy, 'host': 'another-proxy.fixture'}
        return client

    monkeypatch.setattr(toast, 'CamoufoxRestClient', other_proxy)
    toast.scrape(args)
    saved = json.loads(args.output.read_bytes())
    assert clients[1].api_items == [item['item_id'] for item in items]
    assert saved['harvest']['selection'] == committed and saved['complete']
    metrics = orchestrator.harvest_metrics(args.output)
    assert metrics['successful'] == 2 and metrics['active_batch_pending'] == 0
    assert metrics['artifact_complete']


def test_worker_keeps_missing_receipts_and_captures_old_pending_work_before_new_items(tmp_path, monkeypatch):
    args, items, clients, _ = setup_run(tmp_path, monkeypatch)
    items[:] = [dict(item, section='Main '+str(n)) for n, item in enumerate(cards('done', 'gone', 'retry'))]
    calls = []

    def interrupted(*a, **kw):
        calls.append(a[2]['item_id'])
        if len(calls) == 2:
            raise KeyboardInterrupt
        return optionless()

    monkeypatch.setattr(toast, 'capture_item_options', interrupted)
    with pytest.raises(KeyboardInterrupt):
        toast.scrape(args)
    first = json.loads(args.output.read_bytes())
    items[:] = cards('retry', 'new')
    capture = Mock(side_effect=optionless)
    monkeypatch.setattr(toast, 'capture_item_options', capture)
    toast.scrape(args)
    assert [call.args[2]['item_id'] for call in capture.call_args_list] == ['retry']
    second = json.loads(args.output.read_bytes())
    assert not second['complete']
    assert second['harvest']['selection']['active_batch_deferred_item_ids'] == ['done', 'gone']
    historical = {item['item_id']: item for item in second['harvest']['historical_entries']}
    assert historical['done']['modal_capture_status'] == 'confirmed_optionless'
    expected_progress = state.checkpoint_progress(second)
    expected_progress.pop('artifact_complete')
    expected_progress.pop('inventory_complete')
    expected_progress.pop('inventory_rechecked')
    assert second['harvest']['progress'] == expected_progress
    metrics = orchestrator.harvest_metrics(args.output)
    assert metrics['successful'] == 1 and metrics['deferred_items'] == 2
    assert not metrics['artifact_complete']
    items[:] = cards('done', 'gone', 'retry', 'new')
    args.incremental_per_section = 100
    capture.reset_mock()
    toast.scrape(args)
    assert {call.args[2]['item_id'] for call in capture.call_args_list} == {'gone', 'new'}
    third = json.loads(args.output.read_bytes())
    assert third['complete'] and third['harvest']['progress']['successful'] == 4
    assert third['harvest']['batch_history'][0]['active_batch_deferred_item_ids'] == ['done', 'gone']
    assert first['harvest']['selection']['active_batch_item_ids'] == ['done', 'gone', 'retry']


@pytest.mark.parametrize('damage', ['missing', 'nonobject-receipt', 'invalid-context'])
def test_fleet_revalidates_receipts_before_claiming_complete_and_worker_refetches(tmp_path, monkeypatch, damage):
    args, items, clients, _ = setup_run(tmp_path, monkeypatch)
    toast.scrape(args)
    document = json.loads(args.output.read_bytes())
    first = document['result'][0]
    if damage == 'missing':
        from pathlib import Path
        Path(first['option_raw_artifact']['path']).unlink()
    elif damage == 'nonobject-receipt':
        first['option_raw_artifact'] = storage.atomic_json(tmp_path/'invalid-receipt.json', [])
    else:
        first['request_context'] = []
    for duplicate in document['result']:
        if duplicate['item_id'] == first['item_id']:
            duplicate.update(first)
    storage.atomic_json(args.output, document)
    original = args.output.read_bytes()
    metrics = orchestrator.harvest_metrics(args.output)
    assert metrics['successful'] == 1 and metrics['active_batch_pending'] == 1
    assert not metrics['artifact_complete']
    assert args.output.read_bytes() == original
    target = orchestrator.ToastTarget('Example', 'Detroit', URL)
    assert orchestrator.completed_work_keys([target], tmp_path) == set()
    monkeypatch.setattr(state, 'sample_incremental_items', Mock(side_effect=AssertionError('old item still pending')))
    toast.scrape(args)
    assert clients[1].api_items == [items[0]['item_id']]
    assert orchestrator.harvest_metrics(args.output)['artifact_complete']


@pytest.mark.parametrize('content', [
    {'complete': True, 'result': []},
    {'complete': True, 'options_captured': False, 'result': cards('item')},
])
def test_empty_and_inventory_only_artifacts_do_not_finish_detail_work(tmp_path, content):
    path = tmp_path/'legacy.json'
    path.write_text(json.dumps(content))
    assert not orchestrator.harvest_metrics(path)['artifact_complete']


def test_empty_inventory_cannot_replace_or_defer_committed_queue(tmp_path, monkeypatch):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    monkeypatch.setattr(toast, 'capture_item_options', Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        toast.scrape(args)
    original = args.output.read_bytes()
    factory = toast.CamoufoxRestClient

    def empty_inventory(*a):
        client = factory(*a)
        evaluate = client.evaluate.side_effect
        def empty(tab, js, **kw):
            result = evaluate(tab, js, **kw)
            if js == toast.DISCOVERY_SNAPSHOT_JS:
                result['cards'] = []
            return result
        client.evaluate.side_effect = empty
        return client

    monkeypatch.setattr(toast, 'CamoufoxRestClient', empty_inventory)
    with pytest.raises(RuntimeError, match='Toast discovery incomplete'):
        toast.scrape(args)
    assert args.output.read_bytes() == original
    clients[1].close_tab.assert_called_once_with('tab')


@pytest.mark.parametrize('harvest', [
    {'selection': {'active_batch_deferred_item_ids': 'gone'}},
    {'historical_entries': [None]},
    {'historical_entries': {}},
    {'batch_history': [None]},
    {'batch_history': [{'active_batch_item_ids': 'item'}]},
])
def test_damaged_new_queue_fields_stop_before_browser_and_preserve_bytes(tmp_path, monkeypatch, harvest):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    args.output.write_text(json.dumps({'source_url': URL, 'result': [], 'harvest': harvest}))
    original = args.output.read_bytes()
    with pytest.raises(storage.CheckpointError):
        toast.scrape(args)
    clients[0].health.assert_not_called()
    assert args.output.read_bytes() == original


def test_fleet_counts_new_success_when_an_old_success_disappeared(tmp_path, monkeypatch):
    output = tmp_path/'toast.json'
    old = {**cards('old')[0], **optionless()}
    new = {**cards('new')[0], **optionless()}
    toast.write_checkpoint(output, URL, URL, [old], True)
    config = tmp_path/'config.json'
    config.write_text('{}')
    monkeypatch.setattr(orchestrator, 'load_export_file', lambda _: {})
    monkeypatch.setattr(orchestrator, 'resolve_profile', lambda *a: {
        'CAMOFOX_PROXY_HOST': 'fixture', 'CAMOFOX_PROXY_PORT': '8000',
        'CAMOFOX_PROXY_USERNAME': 'fixture', 'CAMOFOX_PROXY_PASSWORD': 'fixture',
    })
    monkeypatch.setattr(orchestrator, 'close_current_tab_only', lambda *_: None)

    def completed_worker(*a, **kw):
        toast.write_checkpoint(output, URL, URL, [new], True, harvest={'historical_entries': [old]})
        return argparse.Namespace(returncode=0)

    monkeypatch.setattr(orchestrator.subprocess, 'run', completed_worker)
    target = orchestrator.ToastTarget('Example', 'Detroit', URL)
    args = argparse.Namespace(target_json=json.dumps(target.__dict__), profile_id=['test'],
                              output=output, done_file=tmp_path/'done.json', pool=config,
                              profile_map=config, secrets=config, mean_per_section=1, pacing='fast')
    assert orchestrator.worker(args) == 0
    report = json.loads(args.done_file.read_bytes())
    assert report['metrics']['successful_before'] == report['metrics']['successful_after'] == 1
    assert report['metrics']['new_successful'] == 1 and not report['unproductive']


@pytest.mark.parametrize('mean', ['nan', 'inf', '-inf'])
def test_cli_rejects_nonfinite_sampling_mean_before_browser(monkeypatch, mean):
    monkeypatch.setattr(sys, 'argv', ['capture', URL, 'unused.json', '--incremental-mean-per-section='+mean])
    client = Mock()
    monkeypatch.setattr(toast, 'CamoufoxRestClient', client)
    with pytest.raises(SystemExit) as error:
        toast.main()
    assert error.value.code == 2
    client.assert_not_called()
