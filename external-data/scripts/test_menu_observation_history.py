"""Offline observation semantics, data growth, corruption and migration checks."""
import copy
import json

import pytest

import menu_observation_history as history
from menu_capture_storage import CheckpointError, capture_lock, CaptureLockedError


SCOPE = {'provider': 'example', 'restaurant_id': '123', 'source_url': 'https://example.test/menu', 'order_mode': 'pickup'}
CATEGORIES = {'lunch': 'Lunch', 'dinner': 'Dinner'}
ITEMS = [{'item_id': '1', 'category_ids': ['lunch'], 'fields': {'name': 'Soup', 'price_text': '$5'}},
         {'item_id': '2', 'category_ids': ['dinner'], 'fields': {'name': 'Steak', 'price_text': '$20'}}]


def observe(path, **overrides):
    options = {'scope': SCOPE, 'items': ITEMS, 'categories': CATEGORIES,
        'started_at': '2026-11-14T16:00:00Z', 'finished_at': '2026-11-14T16:01:00Z',
        'timezone': 'America/Detroit', 'context': {'schedule_kind': 'asap'},
        'complete': True, 'stop_reason': 'inventory_stable'}
    options.update(overrides)
    return history.record_observation(path, **options)


def test_identical_inventory_stored_once_without_discarding_observation_times(tmp_path):
    path = tmp_path/'history.json'
    for minute in range(20):
        result = observe(path, started_at=f'2026-11-14T16:{minute:02}:00Z',
            finished_at=f'2026-11-14T16:{minute:02}:30Z', items=list(reversed(ITEMS)),
            categories=dict(reversed(list(CATEGORIES.items()))))
    assert len(result['inventories']) == 1 and len(result['snapshots']) == 20
    assert len({s['observation_id'] for s in result['snapshots']}) == 20
    assert all('items' not in s and 'categories' not in s for s in result['snapshots'])
    assert history.summarize_history(result)['items']['1']['observation_count'] == 20


def test_disappearance_return_and_partial_capture_are_distinct(tmp_path):
    path = tmp_path/'history.json'
    observe(path)
    observe(path, items=ITEMS[1:], complete=False, stop_reason='scroll_limit')
    observe(path, items=ITEMS[1:])
    result = observe(path)
    first, partial, absent, returned = result['snapshots']
    assert [history.item_presence(result, row, '1') for row in result['snapshots']] == ['present','unknown','absent','present']
    assert first['inventory_id'] == returned['inventory_id']
    assert partial['inventory_id'] == absent['inventory_id']
    assert len(result['inventories']) == 2


@pytest.mark.parametrize('overrides', [
    {'items': []}, {'warnings': ['unbridged_scroll_gap']}, {'complete': False},
])
def test_empty_partial_and_uncertain_observations_cannot_establish_absence(tmp_path, overrides):
    result = observe(tmp_path/'history.json', **overrides)
    row = result['snapshots'][0]
    assert not row['absence_supported']
    assert history.item_presence(result, row, 'missing') == 'unknown'
    if overrides.get('items') != []:
        assert history.item_presence(result, row, '1') == 'present'


def test_card_change_and_category_move_preserve_old_versions(tmp_path):
    path = tmp_path/'history.json'
    original = observe(path)
    changed = copy.deepcopy(ITEMS)
    changed[0]['category_ids'] = ['dinner']
    changed[0]['fields']['price_text'] = '$6'
    result = observe(path, items=changed)
    before, after = [history.inventory_for(result, row) for row in result['snapshots']]
    assert before['items']['1']['category_ids'] == ['lunch']
    assert after['items']['1']['category_ids'] == ['dinner']
    assert before['items']['1']['fields']['price_text'] == '$5'
    assert after['items']['1']['fields']['price_text'] == '$6'
    assert len(original['inventories']) == 1 and len(result['inventories']) == 2


def test_contexts_and_warning_details_retained_without_duplicating_inventory(tmp_path):
    path = tmp_path/'history.json'
    observe(path)
    context = {'schedule_kind': 'scheduled', 'scheduled_for': '2026-11-15T17:00:00Z', 'menu_id': 'lunch'}
    result = observe(path, context=context, diagnostics={'gap': {'before': ['1'], 'after': ['2']}}, warnings=['gap'])
    row = result['snapshots'][-1]
    assert row['context'] == context and row['diagnostics']['gap']['before'] == ['1']
    assert not row['absence_supported'] and len(result['inventories']) == 1


def test_discovery_window_local_date_and_dst_offsets_are_preserved(tmp_path):
    path = tmp_path/'history.json'
    result = observe(path, started_at='2026-11-01T05:59:00Z', finished_at='2026-11-01T06:01:00Z')
    row = result['snapshots'][0]
    assert row['local_started_at'] == '2026-11-01T01:59:00-04:00'
    assert row['local_finished_at'] == '2026-11-01T01:01:00-05:00'
    assert row['started_at'] == '2026-11-01T05:59:00Z'
    row = observe(path, started_at='2026-11-14T04:59:00Z', finished_at='2026-11-14T05:01:00Z')['snapshots'][-1]
    assert row['local_started_at'].startswith('2026-11-13T23:59')
    assert row['local_finished_at'].startswith('2026-11-14T00:01')


@pytest.mark.parametrize('overrides', [
    {'started_at': '2026-11-14T16:02:00Z'}, {'started_at': '2026-11-14T16:00:00'},
    {'timezone': 'Not/A_Timezone'}, {'complete': 1}, {'warnings': 'uncertain'},
    {'items': [{'item_id':'1','category_ids':['unknown']}]},
    {'items': [{'item_id':'1','category_ids':[],'fields':{'options':[]}}]},
    {'items': [{'item_id':'1','category_ids':[],'fields':{'price':float('nan')}}]},
    {'items': ITEMS + [{'item_id':'1','category_ids':['dinner']}]},
])
def test_invalid_input_is_rejected_before_changing_existing_file(tmp_path, overrides):
    path = tmp_path/'history.json'
    observe(path)
    original = path.read_bytes()
    with pytest.raises((ValueError, KeyError)):
        observe(path, **overrides)
    assert path.read_bytes() == original


def test_mode_identity_mismatch_and_reused_observation_id_leave_file_unchanged(tmp_path):
    path = tmp_path/'history.json'
    observe(path, observation_id='run-1')
    original = path.read_bytes()
    assert observe(path, observation_id='run-1')['snapshots'][0]['observation_id'] == 'run-1'
    assert path.read_bytes() == original
    with pytest.raises(CheckpointError, match='scope mismatch'):
        observe(path, scope={**SCOPE, 'order_mode':'delivery'})
    with pytest.raises(ValueError, match='different evidence'):
        observe(path, observation_id='run-1', items=[])
    assert path.read_bytes() == original


@pytest.mark.parametrize('damage', ['json','hash','reference','absence','duplicate_id','local_time'])
def test_damaged_history_is_never_reset(tmp_path, damage):
    path = tmp_path/'history.json'
    result = observe(path)
    if damage == 'hash':
        next(iter(result['inventories'].values()))['items']['1']['fields']['price_text'] = '$99'
    elif damage == 'reference':
        result['snapshots'][0]['inventory_id'] = 'missing'
    elif damage == 'absence':
        result['snapshots'][0]['warnings'] = ['gap']
    elif damage == 'duplicate_id':
        result['snapshots'].append(copy.deepcopy(result['snapshots'][0]))
    elif damage == 'local_time':
        result['snapshots'][0]['local_started_at'] = '2026-11-14T12:00:00-05:00'
    path.write_text('{bad' if damage=='json' else json.dumps(result))
    damaged = path.read_bytes()
    with pytest.raises(CheckpointError):
        observe(path)
    assert path.read_bytes() == damaged


def test_history_lock_and_failed_atomic_write_preserve_last_observation(tmp_path, monkeypatch):
    path = tmp_path/'history.json'
    observe(path)
    original = path.read_bytes()
    with capture_lock(str(path)+'.lock'):
        with pytest.raises(CaptureLockedError):
            observe(path)
    def failed(*args, **kwargs):
        raise OSError('simulated disk failure')
    monkeypatch.setattr(history, 'atomic_json', failed)
    with pytest.raises(OSError):
        observe(path)
    assert path.read_bytes() == original


def test_read_only_summary_handles_out_of_order_observations(tmp_path):
    path = tmp_path/'history.json'
    observe(path)
    observe(path, started_at='2026-11-13T16:00:00Z', finished_at='2026-11-13T16:01:00Z')
    original = path.read_bytes()
    result = history.read_history(path, scope=SCOPE)
    summary = history.summarize_history(result)
    assert summary['items']['1']['first_seen_at'] == '2026-11-13T16:01:00Z'
    assert summary['items']['1']['last_seen_at'] == '2026-11-14T16:01:00Z'
    assert summary['categories']['lunch']['observation_count'] == 2
    assert path.read_bytes() == original


def test_symlink_alias_uses_same_history_lock(tmp_path):
    path = tmp_path/'history.json'
    observe(path)
    alias = tmp_path/'alias.json'
    alias.symlink_to(path)
    original = path.read_bytes()
    with capture_lock(str(path)+'.lock'):
        with pytest.raises(CaptureLockedError):
            observe(alias)
    assert path.read_bytes() == original and alias.is_symlink()
