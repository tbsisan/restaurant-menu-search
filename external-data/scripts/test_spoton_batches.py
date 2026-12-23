"""Persistent batch lifecycle tests use synthetic catalogs, never website calls."""
from copy import deepcopy
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path

import pytest

import scrape_spoton_menu as worker
import spoton_browser as browser
import spoton_capture_storage as storage
import spoton_lifecycle as lifecycle
import spoton_harvest_metrics as metrics
import orchestrate_spoton_harvests as adapter
from spoton_contract import detail_task
from spoton_observation_history import history_path
from spoton_test_support import URL, BREAD
from spoton_batch_test_support import BatchClient, Menu
from spoton_harvest_targets import SpotOnTarget
from menu_capture_storage import atomic_json, load_checkpoint
from menu_browser_interactions import poll_until


def target(): return SpotOnTarget('Gregorio', 'Wyandotte', URL)


def run(tmp_path, monkeypatch, client=None, **changes):
    c = client or BatchClient(); output = tmp_path / 'pickup/menu.json'
    args = worker.parser().parse_args([URL, str(output), '--proxy-kind', 'static', '--request-delay', '0', '0', '--retry-delay', '0', '0'])
    for key, value in changes.items(): setattr(args, key, value)
    monkeypatch.setattr(worker, 'now', c.now); monkeypatch.setattr(storage, 'now', c.now)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return c.clock.astimezone(tz) if tz else c.clock.replace(tzinfo=None)
    monkeypatch.setattr(metrics, 'datetime', Clock); monkeypatch.setattr(adapter, 'datetime', Clock)
    monkeypatch.setattr(adapter, 'now', c.now)
    monkeypatch.setattr(browser, 'poll_until', lambda read, **kw: poll_until(read, **dict(kw, timeout_s=.05, poll_s=.0001, max_attempts=5)))
    return worker.scrape(args, c), c, output


def test_full_scoped_menu_completes_with_shared_evidence_replay(tmp_path, monkeypatch):
    v, c, p = run(tmp_path, monkeypatch)
    assert len(c.detail_ids) == len(v['result']) == 3
    assert v['complete'] and v['status'] == 'complete' and v['completion']['batch_complete']
    assert v['completion']['menu_complete'] and not v['completion']['restaurant_complete']
    assert storage.validate_capture(v, output=p) == v
    m = metrics.assess_attempt(p, target(), v['capture_run']['run_id'], 0, clock=c.clock)
    assert m['accepted'] and m['artifact_complete'] and m['menu_complete'] and m['successful'] == 3


def test_request_limit_keeps_committed_selection_and_reuses_across_profiles_and_routes(tmp_path, monkeypatch):
    first, c, p = run(tmp_path, monkeypatch, detail_limit=1, user='profile-a', run_id='first')
    selection = deepcopy(first['detail_batch']); assert len(selection['selected_keys']) == 3
    assert not first['completion']['batch_complete'] and first['completion']['successful_tasks'] == 1
    original = next(iter(first['detail_receipts'].values())); original_packet = Path(original['packet']['path']).read_bytes()
    original_capture = load_checkpoint(str(p) + '.attempts.json')['capture']
    c.proxy['host'] = 'another-datacenter.invalid'
    second, _, _ = run(tmp_path, monkeypatch, c, detail_limit=1, user='profile-b', run_id='second', sample_seed=999)
    assert second['detail_batch'] == selection
    assert c.detail_ids == c.menu.ids[:2] and second['completion']['reused_successful'] == 1
    assert second['completion']['new_successful'] == 1 and second['completion']['pending_tasks'] == 1
    third, _, _ = run(tmp_path, monkeypatch, c, user='profile-c', run_id='third')
    assert c.detail_ids == c.menu.ids and third['complete'] and third['detail_batch'] == selection
    assert third['completion']['reused_successful'] == 2 and third['completion']['new_successful'] == 1
    assert Path(original['packet']['path']).read_bytes() == original_packet
    assert storage.read(original_capture, 'first') == first


def test_interruption_resumes_committed_pending_work_without_refetching_success(tmp_path, monkeypatch):
    c = BatchClient(); c.interrupt = ('detail', 2)
    with pytest.raises(KeyboardInterrupt): run(tmp_path, monkeypatch, c, run_id='interrupted')
    p = tmp_path / 'pickup/menu.json'; work = load_checkpoint(str(p) + '.checkpoint.json'); selection = deepcopy(work['selection'])
    m = metrics.assess_attempt(p, target(), 'interrupted', 130, clock=c.clock)
    assert m['successful'] == m['new_successful'] == 1 and m['active_batch_pending'] == 2
    assert not m['accepted'] and not m['menu_complete'] and not m['unproductive']
    c.interrupt = None
    v, _, _ = run(tmp_path, monkeypatch, c, run_id='resumed')
    assert v['detail_batch'] == selection and c.detail_ids == c.menu.ids and v['complete']
    h = load_checkpoint(history_path(p)); assert [s['stop_reason'] for s in h['snapshots']] == ['initial', 'incomplete', 'initial', 'final']


def test_category_sampling_uses_shared_queue_and_deduplicates_memberships(tmp_path, monkeypatch):
    c = BatchClient(Menu(4, overlap=True))
    v, _, _ = run(tmp_path, monkeypatch, c, per_category=1, sample_seed=11)
    selected = v['detail_batch']['selected_keys']
    assert len(selected) == len(set(selected)) == len(c.detail_ids)
    current = lifecycle.inventory(v['inventory_proof'])
    selected_sections = {s for key in selected for s in current['tasks'][key][0]['section_ids']}
    assert selected_sections == {s['id'] for s in c.menu.catalog}
    assert v['completion']['batch_complete'] and not v['complete']
    before = set(c.detail_ids)
    again, _, _ = run(tmp_path, monkeypatch, c, per_category=1, sample_seed=11)
    assert len(c.detail_ids) == len(set(c.detail_ids))  # successful items excluded from later batches
    assert set(c.detail_ids) >= before and again['detail_batch']['batch_id'] != v['detail_batch']['batch_id']


def test_poisson_zero_draw_does_not_claim_batch_or_menu_completion(tmp_path, monkeypatch):
    v, c, _ = run(tmp_path, monkeypatch, mean_per_category=.000001, sample_seed=2)
    assert not c.detail_ids and v['detail_batch']['selected_keys'] == []
    assert not v['completion']['batch_complete'] and not v['complete']


def test_disappeared_task_is_deferred_within_the_original_batch(tmp_path, monkeypatch):
    first, c, p = run(tmp_path, monkeypatch, detail_limit=1)
    missing = c.menu.ids[1]; c.menu.remove(missing)
    second, _, _ = run(tmp_path, monkeypatch, c)
    assert second['detail_batch']['batch_id'] == first['detail_batch']['batch_id']
    assert second['completion']['deferred_tasks'] == 1 and missing not in c.detail_ids
    assert second['completion']['menu_complete'] and not second['completion']['restaurant_complete']
    work = load_checkpoint(str(p) + '.checkpoint.json')
    assert set(work['selection']['deferred_keys']) <= set(work['selection']['selected_keys'])


def test_changed_price_invalidates_only_changed_item_and_preserves_old_evidence(tmp_path, monkeypatch):
    first, c, _ = run(tmp_path, monkeypatch)
    old = deepcopy(first['detail_receipts']); c.menu.change(c.menu.ids[1], price='8')
    second, _, _ = run(tmp_path, monkeypatch, c)
    assert c.detail_ids == [*c.menu.ids, c.menu.ids[1]]
    assert second['complete'] and second['completion']['reused_successful'] == 2 and second['completion']['new_successful'] == 1
    assert len(set(old) & set(second['detail_receipts'])) == 2
    assert all(Path(v['packet']['path']).exists() for v in old.values())


def test_category_semantic_change_rechecks_affected_items_only(tmp_path, monkeypatch):
    first, c, _ = run(tmp_path, monkeypatch)
    c.menu.catalog[0]['name'] = 'Synthetic renamed category'
    second, _, _ = run(tmp_path, monkeypatch, c)
    assert c.detail_ids == [*c.menu.ids, *c.menu.ids[:2]] and second['complete']
    assert second['completion']['reused_successful'] == 1


def test_expired_details_become_pending_and_new_policy_cannot_renew_original_receipts(tmp_path, monkeypatch):
    first, c, p = run(tmp_path, monkeypatch, max_age_hours=1)
    raw = {k: Path(v['packet']['path']).read_bytes() for k, v in first['detail_receipts'].items()}
    c.clock += timedelta(hours=2)
    m = metrics.harvest_metrics(p, target(), clock=c.clock, max_age_hours=24)
    assert m['state'] == 'stale' and m['successful'] == 0 and m['pending_items'] == 3 and not m['menu_complete']
    second, _, _ = run(tmp_path, monkeypatch, c, max_age_hours=24)
    assert c.detail_ids == c.menu.ids * 2 and second['complete'] and second['completion']['reused_successful'] == 0
    assert all(Path(first['detail_receipts'][k]['packet']['path']).read_bytes() == body for k, body in raw.items())


def test_reused_short_lived_details_expire_even_when_the_newer_inventory_remains_fresh(tmp_path, monkeypatch):
    first, c, p = run(tmp_path, monkeypatch, max_age_hours=1)
    c.clock += timedelta(minutes=30)
    second, _, _ = run(tmp_path, monkeypatch, c, max_age_hours=24)
    assert second['complete'] and second['completion']['reused_successful'] == 3 and c.detail_ids == c.menu.ids
    c.clock += timedelta(minutes=40)
    current = lifecycle.inventory(second['inventory_proof'])
    assert lifecycle.fresh(current['packet']['started_at'], current['context'], max_age_hours=24, clock=c.clock)
    m = metrics.harvest_metrics(p, target(), clock=c.clock)
    assert not m['runtime_verified'] and not m['menu_complete'] and m['successful'] == 0 and m['pending_items'] == 3


def test_missing_checkpoint_receipt_cannot_report_complete_with_pending_progress(tmp_path, monkeypatch):
    v, c, p = run(tmp_path, monkeypatch)
    work = load_checkpoint(str(p) + '.checkpoint.json'); work['units'].pop(next(iter(work['units'])))
    atomic_json(str(p) + '.checkpoint.json', work)
    m = metrics.harvest_metrics(p, target(), clock=c.clock)
    assert m['state'] == 'damaged' and not m['menu_complete'] and not m['runtime_verified']


def test_changed_requested_time_retires_batch_and_cannot_mix_prices(tmp_path, monkeypatch):
    first, c, _ = run(tmp_path, monkeypatch, detail_limit=1, pickup_at='2026-11-17T17:00:00-05:00')
    second, _, _ = run(tmp_path, monkeypatch, c, detail_limit=1, pickup_at='2026-11-17T17:15:00-05:00')
    assert second['detail_batch']['batch_id'] != first['detail_batch']['batch_id'] and c.detail_ids == [BREAD, BREAD]
    assert second['completion']['reused_successful'] == 0 and second['completion']['successful_tasks'] == 1


@pytest.mark.parametrize('requested,expected', [(None, True), ('2026-11-17T16:30:00-05:00', True),
    ('2026-11-17T21:30:00+00:00', True), ('2026-11-17T17:00:00-05:00', False), ('asap', False)])
def test_current_attempt_acceptance_requires_requested_pickup_context(tmp_path, monkeypatch, requested, expected):
    v, c, p = run(tmp_path, monkeypatch)
    m = metrics.assess_attempt(p, target(), v['capture_run']['run_id'], 0, clock=c.clock, requested_pickup_at=requested)
    assert m['accepted'] is expected


def test_new_failure_cannot_conceal_itself_with_older_complete_capture(tmp_path, monkeypatch):
    first, c, p = run(tmp_path, monkeypatch, run_id='complete')
    old = p.read_bytes(); c.interrupt = ('catalog', c.counts['catalog'] + 1)
    with pytest.raises(KeyboardInterrupt): run(tmp_path, monkeypatch, c, run_id='new-failure')
    m = metrics.assess_attempt(p, target(), 'new-failure', 130, clock=c.clock)
    assert m['successful'] == 3 and m['new_successful'] == 0 and not m['runtime_verified'] and not m['menu_complete']
    assert not m['accepted'] and old == p.read_bytes()
    with pytest.raises(ValueError, match='newer_attempt'): storage.validate_capture(first, output=p)


@pytest.mark.parametrize('area', ['selection', 'receipt', 'bookend', 'baseline', 'completion', 'age'])
def test_claimed_completion_must_replay_from_untampered_evidence(tmp_path, monkeypatch, area):
    v, c, _ = run(tmp_path, monkeypatch)
    if area == 'selection': v['detail_batch']['selected_keys'] = ['not-a-real-task']
    elif area == 'receipt': next(iter(v['detail_receipts'].values()))['receipt']['request_finished_at'] = '2026-11-16T00:00:00+00:00'
    elif area == 'bookend': v['evidence']['final_catalog'] = v['evidence']['initial_catalog']
    elif area == 'baseline': v['baseline_keys'] = list(v['detail_receipts'])
    elif area == 'age': v['max_age_hours'] += 1
    else: v['completion']['restaurant_complete'] = True
    with pytest.raises((ValueError, KeyError)): storage.validate_capture(v)


def test_unchanged_reuse_keeps_body_blobs_and_history_inventory_once(tmp_path, monkeypatch):
    first, c, p = run(tmp_path, monkeypatch)
    stats = {q.name: (hashlib.sha256(q.read_bytes()).hexdigest(), q.stat().st_mtime_ns, q.stat().st_ino) for q in p.parent.glob('*-raw/source-*.txt')}
    second, _, _ = run(tmp_path, monkeypatch, c)
    assert c.detail_ids == c.menu.ids and second['complete'] and second['completion']['new_successful'] == 0
    assert stats == {q.name: (hashlib.sha256(q.read_bytes()).hexdigest(), q.stat().st_mtime_ns, q.stat().st_ino) for q in p.parent.glob('*-raw/source-*.txt')}
    h = load_checkpoint(history_path(p)); assert len(h['inventories']) == 1 and len(h['snapshots']) == 4


def test_legacy_one_item_receipt_migrates_without_refetch_or_rewriting_old_capture(tmp_path, monkeypatch):
    first, c, p = run(tmp_path, monkeypatch, item_location_id=BREAD, run_id='legacy')
    entry = deepcopy(next(iter(first['detail_receipts'].values())))
    proof = lifecycle.inventory(first['inventory_proof'])
    legacy_inventory = storage.artifact(p, 'inventory-binding', {'evidence': proof['value']['evidence']}, 'legacy')
    entry['inventory'] = legacy_inventory; entry.pop('max_age_hours')
    evidence = dict(first['evidence'], detail=entry['packet'])
    old_run = dict(first['capture_run'], status='partial')
    legacy = storage.publication(evidence, old_run, BREAD, first['discovery_observations'])
    reference = storage.artifact(p, 'capture', legacy, 'legacy'); atomic_json(p, legacy)
    work = load_checkpoint(str(p) + '.checkpoint.json'); work.pop('workflow_version')
    work.update(inventory=legacy_inventory, selection={'run_id': 'legacy', 'task': detail_task(proof['catalog']['result'][0], proof['context'])},
                units={entry['receipt']['task_key']: entry})
    work['last_attempt'].update(capture=reference, status='partial'); atomic_json(str(p) + '.checkpoint.json', work)
    atomic_json(str(p) + '.attempts.json', work['last_attempt']); storage.validate_capture(legacy, output=p)
    old_metrics = metrics.harvest_metrics(p, target(), clock=c.clock)
    assert old_metrics['runtime_verified'] and old_metrics['successful'] == 1 and old_metrics['active_batch_items'] == 1
    expired = metrics.harvest_metrics(p, target(), clock=c.clock + timedelta(hours=25))
    assert not expired['runtime_verified'] and expired['successful'] == 0 and expired['pending_items'] == 3
    before = Path(reference['path']).read_bytes()
    newer, _, _ = run(tmp_path, monkeypatch, c, run_id='migrated')
    assert newer['complete'] and c.detail_ids == c.menu.ids and newer['completion']['reused_successful'] == 1
    assert Path(reference['path']).read_bytes() == before and storage.read(reference, 'legacy') == legacy


def test_returning_profile_verifies_accepted_scheduled_catalog_without_reclicking_confirmation(tmp_path, monkeypatch):
    from urllib.parse import urlencode
    c = BatchClient(); original = c.open_tab
    def reopen(*args):
        tab = original(*args); c.confirm = False
        c.api_urls = ['https://order.spoton.com/api/merchants/BL-CFED-9C78-6BFB/menu-groups?' + urlencode({
            'orderTypeId': 'ejmctjavgzbwvdlwj0wjmhpcjy', 'orderDateTime': c.accepted, 'includeMenuItems': 'true'})]
        return tab
    c.open_tab = reopen
    v, _, _ = run(tmp_path, monkeypatch, c)
    assert v['complete'] and not c.actions and storage.validate_capture(v)


def test_future_header_without_a_confirmation_or_matching_catalog_is_not_accepted(tmp_path, monkeypatch):
    c = BatchClient(); original = c.open_tab
    def reopen(*args):
        tab = original(*args); c.confirm = False; c.api_urls = []
        return tab
    c.open_tab = reopen
    with pytest.raises(ValueError, match='pickup_controls_not_ready'): run(tmp_path, monkeypatch, c)
    assert not c.detail_ids


def test_changed_catalog_bookend_keeps_saved_units_but_prevents_publication(tmp_path, monkeypatch):
    c = BatchClient(); source = c.mutate
    def mutate(route, number, body):
        result = source(route, number, body)
        if route == 'catalog' and number == 2: result[0]['menuItems'][0]['price'] = '123'
        return result
    c.mutate = mutate
    with pytest.raises(ValueError, match='inventory_changed'): run(tmp_path, monkeypatch, c)
    p = tmp_path / 'pickup/menu.json'; assert not p.exists()
    m = metrics.harvest_metrics(p, target(), clock=c.clock)
    assert m['successful'] == 3 and not m['runtime_verified'] and not m['menu_complete']


def test_receipt_age_is_checked_at_finish_and_cannot_complete_an_expired_inventory(tmp_path, monkeypatch):
    c = BatchClient()
    def after(route, number):
        if route == 'detail' and number == 3: c.clock += timedelta(hours=2)
    c.after_fetch = after
    with pytest.raises(ValueError, match='inventory_evidence_stale|detail_receipt_stale'): run(tmp_path, monkeypatch, c, max_age_hours=1)
    p = tmp_path / 'pickup/menu.json'; assert not p.exists()
    assert not metrics.harvest_metrics(p, target(), clock=c.clock)['menu_complete']


@pytest.mark.parametrize('damage', ['keys', 'context'])
def test_malformed_committed_selection_is_rejected_before_another_detail(tmp_path, monkeypatch, damage):
    v, c, p = run(tmp_path, monkeypatch, detail_limit=1)
    checkpoint = load_checkpoint(str(p) + '.checkpoint.json')
    if damage == 'keys': checkpoint['selection']['selected_keys'] = ['not-a-source-task']
    else: checkpoint['selection']['context_key'] = 'wrong-context'
    atomic_json(str(p) + '.checkpoint.json', checkpoint)
    with pytest.raises(ValueError, match='invalid_batch_keys'): run(tmp_path, monkeypatch, c)
    assert c.detail_ids == [BREAD]


@pytest.mark.parametrize('requested,expected', [(None, True), ('2026-11-17T16:30:00-05:00', True),
    ('2026-11-17T21:30:00+00:00', True), ('2026-11-17T17:00:00-05:00', False), ('asap', False)])
def test_scheduler_completion_requires_fresh_current_scope_and_requested_time(tmp_path, monkeypatch, requested, expected):
    v, c, p = run(tmp_path, monkeypatch, max_age_hours=1)
    cohort = tmp_path / 'targets.json'; atomic_json(cohort, {'schema_version': 1, 'provider': 'spoton', 'targets': [target().__dict__]})
    args = adapter.parser().parse_args(['--restaurants', str(cohort), '--spoton-cohort-only', '--output-dir', str(tmp_path)])
    args.spoton_pickup_at = requested; provider = adapter.provider_adapter(args); values = provider.load_targets()
    assert bool(provider.completed(values)) is expected
    c.clock += timedelta(hours=2)
    assert provider.completed(values) == set()


def test_scheduler_does_not_skip_a_newer_failed_attempt_because_of_an_old_complete_output(tmp_path, monkeypatch):
    v, c, p = run(tmp_path, monkeypatch)
    cohort = tmp_path / 'targets.json'; atomic_json(cohort, {'schema_version': 1, 'provider': 'spoton', 'targets': [target().__dict__]})
    args = adapter.parser().parse_args(['--restaurants', str(cohort), '--spoton-cohort-only', '--output-dir', str(tmp_path)])
    provider = adapter.provider_adapter(args); values = provider.load_targets(); assert provider.completed(values)
    assert adapter.record_worker_failure(p, target(), 'wrapper-failed', c.now(), 'worker_process_failed') is None
    assert not provider.completed(values) and not provider.blocked(values)
