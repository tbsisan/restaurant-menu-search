"""Behavioral batch/freshness checks with small synthetic menus and real proofs."""
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

import scrape_slice_menu as worker
import slice_capture_storage as storage
import slice_detail_queue as queue
import slice_harvest_metrics as metrics
import test_slice_worker as original
from slice_test_support import SmallBrowser, IDS
from slice_contract import detail_task, context_key, completion_summary, SliceContractError
from menu_capture_storage import atomic_json
from orchestrate_slice_harvests import SliceTarget, provider_adapter, parser as fleet_parser


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    current = [datetime(2026, 11, 14, 15, tzinfo=timezone.utc)]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return current[0].astimezone(tz) if tz else current[0].replace(tzinfo=None)
    for module in (storage, queue, metrics): monkeypatch.setattr(module, 'datetime', Clock)
    monkeypatch.setattr(original, 'now', lambda: current[0].isoformat())
    monkeypatch.setattr('time.sleep', lambda _: None)
    return current


def args(tmp_path, *flags):
    return worker.parser().parse_args([original.URL, str(tmp_path/'capture.json'), '--request-delay', '0', '0',
        '--retry-delay', '0', '0', *flags])


def output(tmp_path): return tmp_path/'pickup/capture.json'
def checkpoint(tmp_path): return json.loads(Path(str(output(tmp_path))+'.checkpoint.json').read_text())
def target(): return SliceTarget("Andy's", 'Southgate', original.URL, '42848')
def measure(tmp_path, **kwargs): return metrics.harvest_metrics(output(tmp_path), target(), **kwargs)
def api_count(browser): return sum(r['api'] for r in browser.requests)


def test_committed_batch_survives_cap_and_resumes_across_profile_and_proxy(tmp_path):
    first = SmallBrowser()
    a = worker.scrape(args(tmp_path, '--detail-limit', '1'), first)
    assert a['completion']['successful_products'] == 1 and not a['completion']['batch_complete']
    selection = copy.deepcopy(a['detail_batch']); assert len(selection['selected_keys']) == 2
    second = SmallBrowser(); second.user_id = 'different-profile'; second.proxy = {**second.proxy, 'host': 'different-route'}
    b = worker.scrape(args(tmp_path, '--detail-limit', '1', '--sample-seed', '15', '--per-category', '1'), second)
    assert b['detail_batch'] == selection  # New policy/seed cannot redraw an unfinished batch.
    assert api_count(first) == api_count(second) == 1
    assert b['capture_run']['profile_id'] == 'different-profile'
    assert b['complete'] and b['completion']['batch_complete'] and b['completion']['menu_complete']
    assert not b['completion']['restaurant_complete']
    assert b['completion']['new_successful'] == b['completion']['reused_successful'] == 1
    assert b['result'][0]['option_receipt'] == a['result'][0]['option_receipt']
    assert storage.validate_capture(b)['captured_products'] == 2
    m = measure(tmp_path); assert m['artifact_complete'] and m['menu_complete'] and not m['restaurant_complete']
    fleet_args = fleet_parser().parse_args(['--output-dir', str(tmp_path)])
    assert provider_adapter(fleet_args).completed([target()]) == {(target().key, 'pickup')}


def test_interrupted_unpublished_receipts_count_and_resume_without_refetch(tmp_path):
    def interrupt(params, browser):
        if params['api'] and api_count(browser) == 2: raise KeyboardInterrupt
    first = SmallBrowser(fail=interrupt)
    with pytest.raises(KeyboardInterrupt): worker.scrape(args(tmp_path), first)
    assert not output(tmp_path).exists()
    work = checkpoint(tmp_path); selection = copy.deepcopy(work['selection'])
    assert sum(e['status'] == 'success' for e in work['entries'].values()) == 1
    m = measure(tmp_path)
    assert m['state'] == 'interrupted' and m['successful'] == m['new_successful'] == m['pending_products'] == 1
    assert not m['menu_complete'] and not m['artifact_complete']
    accepted = metrics.assess_attempt(output(tmp_path), target(), work['run_id'], 130)
    assert accepted['new_successful'] == 1 and not accepted['accepted'] and not accepted['unproductive']
    second = SmallBrowser(); b = worker.scrape(args(tmp_path, '--user', 'resumed-session'), second)
    assert b['complete'] and b['detail_batch'] == selection and api_count(second) == 1
    assert b['completion']['reused_successful'] == 1


def test_later_failure_or_missing_sidecar_cannot_be_hidden_by_complete_output(tmp_path):
    a = worker.scrape(args(tmp_path), SmallBrowser()); old = output(tmp_path).read_bytes()
    def interrupt(params, browser):
        if not params['api']: raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt): worker.scrape(args(tmp_path), SmallBrowser(fail=interrupt))
    assert output(tmp_path).read_bytes() == old
    m = measure(tmp_path)
    assert m['successful'] == 2 and m['state'] == 'interrupted'
    assert not m['runtime_verified'] and not m['artifact_complete'] and not m['menu_complete']
    # Restore an old "success" sidecar to simulate a crash between checkpoint/report writes.
    work = checkpoint(tmp_path)
    atomic_json(str(output(tmp_path))+'.attempts.json', {'schema_version': 1, 'platform': 'slice', 'source_url': original.URL,
        'order_mode': 'pickup', 'status': 'complete', 'run_id': a['capture_run']['run_id'],
        'started_at': a['capture_run']['started_at'], 'finished_at': a['capture_run']['finished_at'], 'capture': work['captures'][0]})
    assert not measure(tmp_path)['artifact_complete']
    Path(str(output(tmp_path))+'.attempts.json').unlink()
    assert not measure(tmp_path)['artifact_complete']
    # A fresh run can republish after proving its context/inventory, with no option requests.
    browser = SmallBrowser(); b = worker.scrape(args(tmp_path), browser)
    assert b['complete'] and api_count(browser) == 0


def test_expired_detail_is_pending_even_when_newer_inventory_and_other_detail_are_fresh(tmp_path, clock):
    worker.scrape(args(tmp_path, '--detail-limit', '1', '--max-age-hours', '1'), SmallBrowser())
    clock[0] += timedelta(minutes=30)
    worker.scrape(args(tmp_path, '--max-age-hours', '1'), SmallBrowser())
    clock[0] += timedelta(minutes=35)
    m = measure(tmp_path, max_age_hours=1)
    assert m['catalog_fresh'] and m['successful'] == 1 and m['pending_products'] == 1
    assert not m['menu_complete'] and any(r['reason'] == 'detail_receipt_stale' for r in m['rejected_details'])
    browser = SmallBrowser(); b = worker.scrape(args(tmp_path, '--max-age-hours', '1'), browser)
    assert api_count(browser) == 1 and b['complete']
    assert b['completion']['new_successful'] == b['completion']['reused_successful'] == 1
    assert len(next(e for e in checkpoint(tmp_path)['entries'].values() if e['product_id'] == IDS[0])['history']) == 1


def test_expired_inventory_and_next_local_date_cannot_establish_completion(tmp_path, clock):
    worker.scrape(args(tmp_path), SmallBrowser())
    clock[0] += timedelta(hours=25)
    m = measure(tmp_path)
    assert not m['catalog_fresh'] and m['successful'] == 0 and m['pending_products'] == 2
    assert m['state'] == 'stale' and not m['artifact_complete']
    browser = SmallBrowser(); b = worker.scrape(args(tmp_path), browser)
    assert api_count(browser) == 2 and b['complete']
    assert checkpoint(tmp_path)['batch_history'][0]['retired_reason'] == 'context_changed'


def test_disappeared_task_stays_deferred_when_it_reappears_before_batch_finishes(tmp_path):
    worker.scrape(args(tmp_path, '--detail-limit', '1'), SmallBrowser(ids=tuple(IDS)))
    old = checkpoint(tmp_path)['selection']['batch_id']
    def interrupt(params, browser):
        if params['api']: raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        worker.scrape(args(tmp_path), SmallBrowser(ids=(IDS[0], IDS[2]), fail=interrupt))
    work = checkpoint(tmp_path); assert len(work['selection']['deferred_keys']) == 1
    browser = SmallBrowser(ids=tuple(IDS)); b = worker.scrape(args(tmp_path), browser)
    assert b['detail_batch']['batch_id'] == old and b['completion']['deferred_products'] == 1
    assert api_count(browser) == 1 and b['completion']['batch_complete'] and not b['complete']
    assert b['completion']['pending_products'] == 1
    c = worker.scrape(args(tmp_path), SmallBrowser(ids=tuple(IDS)))
    assert c['complete'] and c['detail_batch']['batch_id'] != old
    assert any(h['deferred_keys'] for h in checkpoint(tmp_path)['batch_history'])


def test_empty_poisson_draw_is_neutral_and_next_batch_can_draw_again(tmp_path):
    browser = SmallBrowser()
    a = worker.scrape(args(tmp_path, '--mean-per-category', '0.000001', '--sample-seed', '0'), browser)
    assert api_count(browser) == 0 and not a['complete']
    assert a['completion']['sampling_zero_draw'] and not a['completion']['batch_complete']
    m = metrics.assess_attempt(output(tmp_path), target(), a['capture_run']['run_id'], 0)
    assert m['accepted'] and m['new_successful'] == 0 and not m['unproductive']
    b = worker.scrape(args(tmp_path, '--per-category', '2', '--sample-seed', '1'), SmallBrowser())
    assert b['complete'] and b['detail_batch']['selection_mode'] == 'fixed_per_category'


def test_committed_sampling_proof_is_replayed_and_forged_exclusions_reject(tmp_path):
    a = worker.scrape(args(tmp_path, '--per-category', '1', '--sample-seed', '3'), SmallBrowser())
    assert a['completion']['batch_complete'] and not a['complete']
    b = worker.scrape(args(tmp_path, '--per-category', '1', '--sample-seed', '2'), SmallBrowser())
    assert b['complete'] and len(b['detail_batch']['successful_at_selection']) == 1
    storage.validate_selection_proof(b['detail_batch'])
    bad = copy.deepcopy(b['detail_batch']); bad['successful_at_selection'].clear()
    with pytest.raises(SliceContractError, match='batch_eligibility_changed'): storage.validate_selection_proof(bad)
    work = checkpoint(tmp_path); work['selection']['selected_keys'].append('invented:key')
    atomic_json(str(output(tmp_path))+'.checkpoint.json', work)
    assert measure(tmp_path)['state'] == 'damaged'


def test_corrupted_detail_becomes_pending_and_failed_replacement_cannot_fall_back(tmp_path):
    a = worker.scrape(args(tmp_path), SmallBrowser()); entry = next(iter(checkpoint(tmp_path)['entries'].values()))
    Path(entry['receipt']['path']).write_text('damaged')
    m = measure(tmp_path)
    assert m['successful'] == 1 and m['pending_products'] == 1 and not m['artifact_complete']
    assert m['state'] != 'damaged'  # Per-item repair is allowed; inventory/queue still valid.
    def interrupt(params, browser):
        if params['api']: raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt): worker.scrape(args(tmp_path), SmallBrowser(fail=interrupt))
    assert measure(tmp_path)['successful'] == 1 and not measure(tmp_path)['menu_complete']
    browser = SmallBrowser(); b = worker.scrape(args(tmp_path), browser)
    assert b['complete'] and api_count(browser) == 1


def test_receipt_cannot_be_reused_for_changed_identity_context_variants_or_future_clock(tmp_path, clock):
    a = worker.scrape(args(tmp_path), SmallBrowser()); product = a['result'][0]
    raw = storage.read_inventory(a['inventory_proof'])['catalog']['result'][0]
    reference = product['option_receipt']
    for field in ('price_cents', 'description', 'variants'):
        changed = copy.deepcopy(raw)
        if field == 'price_cents': changed[field] += 1
        elif field == 'description': changed[field] += ' changed'
        else: changed[field].pop()
        with pytest.raises(SliceContractError): storage.read_detail(reference, changed, a['context'])
    with pytest.raises(SliceContractError): storage.read_detail(reference, raw, {**a['context'], 'shop_id': '123'})
    with pytest.raises(SliceContractError): storage.read_detail(reference, raw, a['context'], clock=clock[0]-timedelta(seconds=1))


def test_legacy_one_product_receipt_import_keeps_original_proofs_and_timestamp(tmp_path):
    a = worker.scrape(args(tmp_path, '--item-id', IDS[0]), SmallBrowser())
    run = a['capture_run']['run_id']; legacy = copy.deepcopy(a)
    receipt = storage.read(a['detail_receipt'], run); receipt.pop('inventory'); receipt['schema_version'] = 1
    receipt.pop('native_initial_selections', None)
    receipt_ref = storage.artifact(output(tmp_path), 'legacy-detail', receipt, run)
    for field in ('workflow_version', 'inventory_proof', 'max_age_hours', 'evaluated_at', 'baseline_keys', 'runtime_receipt'):
        legacy.pop(field)
    legacy['detail_receipt'] = receipt_ref; legacy['result'][0]['option_receipt'] = receipt_ref
    legacy['result'][0].pop('native_initial_selections', None)
    keys = [detail_task(p, a['context'])['key'] for p in storage.read_inventory(a['inventory_proof'])['catalog']['result']]
    legacy['completion'] = completion_summary(keys, keys[:1], keys[:1], inventory_validated=True)
    legacy['completion'].update(menu_complete=False, complete=False, restaurant_complete=False, worker_scope='one_product')
    legacy['detail_batch'] = {'batch_id': run, 'context_key': context_key(a['context']), 'selected_keys': keys[:1],
        'deferred_keys': [], 'inventory_reference': a['evidence']['catalog']}
    assert storage.validate_capture(legacy)['captured_products'] == 1
    reference = storage.artifact(output(tmp_path), 'legacy-capture', legacy, run)
    atomic_json(output(tmp_path), legacy)
    work = checkpoint(tmp_path); work.pop('workflow_version'); work.pop('inventory'); work.pop('batch_history')
    work['selection'] = legacy['detail_batch']; work['captures'].append(reference)
    work['entries'][keys[0]]['receipt'] = receipt_ref
    work['last_attempt']['capture'] = reference
    atomic_json(str(output(tmp_path))+'.checkpoint.json', work)
    atomic_json(str(output(tmp_path))+'.attempts.json', work['last_attempt'])
    browser = SmallBrowser(); b = worker.scrape(args(tmp_path), browser)
    assert api_count(browser) == 1 and b['complete'] and b['completion']['reused_successful'] == 1
    assert b['result'][0]['option_receipt'] == receipt_ref and b['result'][0]['option_origin'] == reference
    assert storage.validate_capture(b)['captured_products'] == 2


def test_all_details_survive_interruption_before_final_inventory_but_do_not_complete_menu(tmp_path):
    class InterruptedFinal(SmallBrowser):
        def evaluate(self, tab, expression, **kwargs):
            if expression == 'document.documentElement.outerHTML' and not getattr(self, 'interrupted', False):
                self.interrupted = True
                raise KeyboardInterrupt
            return super().evaluate(tab, expression, **kwargs)
    with pytest.raises(KeyboardInterrupt): worker.scrape(args(tmp_path), InterruptedFinal())
    m = measure(tmp_path)
    assert m['successful'] == 2 and m['pending_products'] == 0 and m['batch_complete']
    assert not m['menu_complete'] and not m['artifact_complete'] and not output(tmp_path).exists()
    browser = SmallBrowser(); b = worker.scrape(args(tmp_path), browser)
    assert b['complete'] and api_count(browser) == 0 and b['completion']['reused_successful'] == 2


def test_newer_unpublished_inventory_supersedes_older_complete_menu(tmp_path):
    worker.scrape(args(tmp_path), SmallBrowser())
    class InterruptedFinal(SmallBrowser):
        def evaluate(self, tab, expression, **kwargs):
            if expression == 'document.documentElement.outerHTML' and not getattr(self, 'interrupted', False):
                self.interrupted = True; raise KeyboardInterrupt
            return super().evaluate(tab, expression, **kwargs)
    with pytest.raises(KeyboardInterrupt): worker.scrape(args(tmp_path), InterruptedFinal(ids=(IDS[0],)))
    m = measure(tmp_path)
    assert m['inventory_products'] == m['successful'] == 1 and m['pending_products'] == 0
    assert m['inventory_run_id'] != m['capture_run_id'] and not m['menu_complete']


def test_failed_replacement_does_not_restore_old_receipt_when_age_limit_relaxes(tmp_path, clock):
    worker.scrape(args(tmp_path), SmallBrowser())
    clock[0] += timedelta(minutes=2)
    def interrupt(params, browser):
        if params['api']: raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        worker.scrape(args(tmp_path, '--max-age-hours', '0.01'), SmallBrowser(fail=interrupt))
    # The old receipt is within 24 h, but the newer failed/invalidated entry wins.
    m = measure(tmp_path)
    assert m['successful'] == 0 and m['pending_products'] == 2 and not m['artifact_complete']


def test_shorter_freshness_requeues_success_inside_the_same_unfinished_batch(tmp_path, clock):
    a = worker.scrape(args(tmp_path, '--detail-limit', '1'), SmallBrowser())
    clock[0] += timedelta(minutes=2)
    browser = SmallBrowser(); b = worker.scrape(args(tmp_path, '--detail-limit', '1', '--max-age-hours', '0.01'), browser)
    assert b['detail_batch']['batch_id'] == a['detail_batch']['batch_id'] and api_count(browser) == 1
    assert not b['completion']['batch_complete'] and b['completion']['pending_products'] == 1
    assert b['result'][0]['option_receipt'] != a['result'][0]['option_receipt']


def test_damaged_historical_exclusion_does_not_block_recapturing_pending_item(tmp_path):
    a = worker.scrape(args(tmp_path, '--per-category', '1', '--sample-seed', '3'), SmallBrowser())
    worker.scrape(args(tmp_path, '--per-category', '1', '--sample-seed', '2'), SmallBrowser())
    reference = next(p['option_receipt'] for p in a['result'] if p['options_captured'])
    Path(reference['path']).write_text('damaged historical receipt')
    m = measure(tmp_path)
    assert m['successful'] == 1 and m['pending_products'] == 1 and m['state'] != 'damaged'
    browser = SmallBrowser(); c = worker.scrape(args(tmp_path), browser)
    assert c['complete'] and api_count(browser) == 1


def test_shared_category_sampling_excludes_success_and_deduplicates_memberships(tmp_path):
    a = worker.scrape(args(tmp_path, '--item-id', IDS[0]), SmallBrowser())
    inventory = storage.read_inventory(a['inventory_proof']); catalog = inventory['catalog']
    successful, _ = storage.scan_details(checkpoint(tmp_path), catalog, a['context'])
    tasks = {detail_task(p, a['context'])['key']: p for p in catalog['result']}
    # Pure planning test: two categories share the remaining product.
    sections = [catalog['sections'][0], {'section_id': '999', 'item_ids': [IDS[1]]}]
    work = {'selection': {}, 'batch_history': []}
    plan = queue.select_batch(work, tasks, sections, successful, count=1, seed=4, context=a['context'],
        inventory_reference=a['inventory_proof'], max_age_hours=24)
    assert len(plan['selected_keys']) == 1 and tasks[plan['selected_keys'][0]]['item_id'] == IDS[1]
    assert work['selection']['eligible_categories'] == 2


def test_initial_native_selections_are_saved_and_cannot_be_forged_in_receipts(tmp_path):
    a=worker.scrape(args(tmp_path,'--item-id',IDS[0]),SmallBrowser())
    row=a['result'][0];observed=row['native_initial_selections']
    assert observed['scope']=='initially_opened_variant' and not observed['merchant_default_configuration_verified']
    receipt=storage.read(row['option_receipt'],a['capture_run']['run_id'])
    receipt['native_initial_selections']['groups'][0]['selected_option_ids']=['invented']
    bad=storage.artifact(output(tmp_path),'tampered-initial-selections',receipt,a['capture_run']['run_id'])
    original=storage.read_inventory(a['inventory_proof'])['catalog']['result'][0]
    with pytest.raises(SliceContractError,match='native_initial_selections_mismatch'):
        storage.read_detail(bad,original,a['context'])


def test_proportional_sampling_respects_max_per_section_and_absorbs_finish_tail():
    context = {
        'source_schema': 'slice-core-v3-legacy', 'shop_id': '42848',
        'web_slug': original.SLUG, 'order_mode': 'pickup', 'menu_key': 'active',
        'timezone': 'America/New_York', 'capture_date': '2026-11-14',
        'schedule': {'kind': 'asap'},
    }
    inv_ref = {'path': 'fixture', 'sha256': '0' * 64}
    sec_a_ids = [str(1000 + i) for i in range(15)]
    sec_b_ids = [str(2000 + i) for i in range(12)]
    all_ids = sec_a_ids + sec_b_ids
    tasks = {f'k:{iid}': {'item_id': iid} for iid in all_ids}
    sections = [
        {'section_id': '10', 'section': 'Pizza', 'item_ids': sec_a_ids},
        {'section_id': '20', 'section': 'Sides', 'item_ids': sec_b_ids},
    ]

    # With 27 remaining (> finish_tail=5), max_per_section=3 caps each section to <= 3.
    work = {'selection': {}, 'batch_history': []}
    plan = queue.select_batch(
        work, tasks, sections, {}, fraction=0.9, max_per_section=3, seed=7,
        context=context, inventory_reference=inv_ref, max_age_hours=24,
    )
    sel = work['selection']
    assert sel['selection_mode'] == 'proportional_per_category'
    assert sel['target_fraction'] == 0.9
    assert sel['max_per_section'] == 3
    assert sel['finish_tail'] == 5
    sec_a_chosen = [k for k in plan['selected_keys'] if k in {f'k:{i}' for i in sec_a_ids}]
    sec_b_chosen = [k for k in plan['selected_keys'] if k in {f'k:{i}' for i in sec_b_ids}]
    assert 0 < len(sec_a_chosen) <= 3 and 0 < len(sec_b_chosen) <= 3

    # When <= 5 unsampled items remain across the menu, finish_tail=5 absorbs all of them
    # even with a tiny fraction and max_per_section=1.
    successful = {f'k:{iid}': {'receipt': {'path': f'r{iid}', 'sha256': 'a' * 64}} for iid in all_ids[:-5]}
    work2 = {'selection': {}, 'batch_history': []}
    tail_plan = queue.select_batch(
        work2, tasks, sections, successful, fraction=0.05, max_per_section=1, seed=1,
        context=context, inventory_reference=inv_ref, max_age_hours=24,
    )
    assert set(tail_plan['selected_keys']) == {f'k:{iid}' for iid in all_ids[-5:]}

    # Leftover tail absorption boundary: 7 remaining items -> drawing 1 leaves 6 (> 5, not absorbed),
    # while drawing 2 leaves 5 (<= finish_tail=5, absorbed to all 7 even with max_per_section=2).
    successful7 = {f'k:{iid}': {'receipt': {'path': f'r{iid}', 'sha256': 'a' * 64}} for iid in all_ids[:-7]}
    work3 = {'selection': {}, 'batch_history': []}
    not_absorbed = queue.select_batch(
        work3, tasks, sections, successful7, fraction=0.38, max_per_section=2, seed=2,
        context=context, inventory_reference=inv_ref, max_age_hours=24,
    )
    assert len(not_absorbed['selected_keys']) == 1
    work4 = {'selection': {}, 'batch_history': []}
    leftover_plan = queue.select_batch(
        work4, tasks, sections, successful7, fraction=0.9, max_per_section=2, seed=7,
        context=context, inventory_reference=inv_ref, max_age_hours=24,
    )
    assert set(leftover_plan['selected_keys']) == {f'k:{iid}' for iid in all_ids[-7:]}


def test_proportional_sampling_worker_end_to_end_and_proof_tamper_rejection(tmp_path):
    browser = SmallBrowser(ids=tuple(IDS))
    captured = worker.scrape(
        args(tmp_path, '--target-fraction', '0.38', '--max-per-section', '20', '--sample-seed', '4'),
        browser,
    )
    # 3 items <= finish_tail=5, so proportional sampling absorbs the full tail cleanly in one run.
    assert captured['complete'] and api_count(browser) == 3
    sel = captured['detail_batch']
    assert sel['selection_mode'] == 'proportional_per_category'
    assert sel['target_fraction'] == 0.38
    assert sel['max_per_section'] == 20
    assert sel['finish_tail'] == 5
    assert storage.validate_selection_proof(sel) == []
    assert storage.validate_capture(captured)['captured_products'] == 3

    for field, bogus in [('target_fraction', 1.5), ('max_per_section', 0), ('finish_tail', -1)]:
        bad = copy.deepcopy(sel)
        bad[field] = bogus
        with pytest.raises(ValueError):
            queue.validate_selection(bad)
    wrong_mode = copy.deepcopy(sel)
    wrong_mode['selection_mode'] = 'poisson_per_category'
    with pytest.raises(SliceContractError, match='invalid_batch_policy'):
        queue.validate_selection(wrong_mode)


def test_overlap_revisit_refreshes_receipt_without_breaking_completion_or_proofs(tmp_path):
    a = worker.scrape(args(tmp_path, '--item-id', IDS[0]), SmallBrowser(ids=tuple(IDS)))
    r1 = a['result'][0]['option_receipt']
    # Find a deterministic seed where overlap_rate=1.0 draws the already-captured item.
    import random as _random
    from menu_detail_queue import sample_overlap_keys as _sample_overlap
    seed = next(
        s for s in range(1, 50)
        if _sample_overlap({'Pizza': ['k0', 'k1', 'k2']}, {'k0'}, 1, overlap_rate=1.0,
                           rng=_random.Random(s ^ 0x5A5A5A))
    )
    browser2 = SmallBrowser(ids=tuple(IDS))
    b = worker.scrape(
        args(tmp_path, '--per-category', '1', '--overlap-rate', '1.0', '--sample-seed', str(seed)),
        browser2,
    )
    # 1 new pending item + 1 overlap revisit of IDS[0] = 2 API calls.
    assert api_count(browser2) == 2
    assert len(b['detail_batch']['selected_keys']) == 1
    assert b['result'][0]['option_receipt'] != r1
    work = checkpoint(tmp_path)
    entry0 = next(e for e in work['entries'].values() if e['product_id'] == IDS[0])
    assert entry0['status'] == 'success' and entry0['history'] == [r1]
    assert b['completion']['new_successful'] == 1
    assert b['completion']['reused_successful'] == 1
    assert b['completion']['successful_products'] == 2
    assert b['completion']['batch_complete'] and not b['complete']
    assert storage.validate_selection_proof(b['detail_batch']) == []
    assert storage.validate_capture(b)['captured_products'] == 2
    m = measure(tmp_path)
    assert m['runtime_verified'] and m['successful'] == 2 and m['pending_products'] == 1
    report = json.loads(Path(str(output(tmp_path)) + '.attempts.json').read_text())
    assert len(report['run_overlap_keys']) == 1


def test_overlap_revisit_interruption_preserves_prior_valid_receipt(tmp_path):
    a = worker.scrape(args(tmp_path, '--item-id', IDS[0]), SmallBrowser(ids=tuple(IDS)))
    r1 = a['result'][0]['option_receipt']
    import random as _random
    from menu_detail_queue import sample_overlap_keys as _sample_overlap
    seed = next(
        s for s in range(1, 50)
        if _sample_overlap({'Pizza': ['k0', 'k1', 'k2']}, {'k0'}, 1, overlap_rate=1.0,
                           rng=_random.Random(s ^ 0x5A5A5A))
    )
    first_item_variants = {v['variant_id'] for v in a['result'][0]['variants']}

    def fail_on_revisit(params, browser):
        if params['api'] and any(f'id={vid}' in params['url'] for vid in first_item_variants):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        worker.scrape(
            args(tmp_path, '--per-category', '1', '--overlap-rate', '1.0', '--sample-seed', str(seed)),
            SmallBrowser(ids=tuple(IDS), fail=fail_on_revisit),
        )
    work = checkpoint(tmp_path)
    entry0 = next(e for e in work['entries'].values() if e['product_id'] == IDS[0])
    assert entry0['status'] == 'success' and entry0['receipt'] == r1
    assert measure(tmp_path)['successful'] >= 1


def test_option_groups_table_compaction_lossless_roundtrip_legacy_compat_and_tamper_detection(tmp_path):
    captured = worker.scrape(args(tmp_path), SmallBrowser(ids=tuple(IDS)))
    disk_path = output(tmp_path)
    raw_disk = json.loads(disk_path.read_text(encoding='utf-8'))
    assert raw_disk['option_groups_storage_version'] == 1
    assert isinstance(raw_disk['option_groups_table'], dict)
    # 3 pizzas * 4 variants * 2 groups = 24 instances collapse to 8 unique og_ groups.
    assert len(raw_disk['option_groups_table']) == 8
    assert all(k.startswith('og_') and len(k) == 13 for k in raw_disk['option_groups_table'])
    assert all(
        isinstance(ref, str) and ref in raw_disk['option_groups_table']
        for p in raw_disk['result'] for v in p['variants'] for ref in v['option_groups']
    )

    expanded_bytes = len(json.dumps(captured, indent=2, ensure_ascii=False).encode('utf-8'))
    compacted_bytes = disk_path.stat().st_size
    assert compacted_bytes < expanded_bytes * 0.65

    # Lossless roundtrip + idempotent compaction + direct validation on compacted form.
    assert storage.expand_slice_capture(raw_disk) == captured
    assert storage.compact_slice_capture(raw_disk) == raw_disk
    assert storage.read_slice_capture(disk_path) == captured
    assert storage.validate_capture(raw_disk)['captured_products'] == 3
    assert measure(tmp_path)['artifact_complete'] is True

    # Legacy non-compacted capture on disk stays 100% backward compatible.
    atomic_json(disk_path, captured)
    assert 'option_groups_table' not in json.loads(disk_path.read_text(encoding='utf-8'))
    assert storage.validate_capture(json.loads(disk_path.read_text(encoding='utf-8')))['captured_products'] == 3
    assert measure(tmp_path)['artifact_complete'] is True

    # Tampering option_groups_table / version / orphan / dangling ref is rejected explicitly.
    tampered_price = copy.deepcopy(raw_disk)
    first_gid = next(iter(tampered_price['option_groups_table']))
    tampered_price['option_groups_table'][first_gid]['options'][0]['price_cents'] += 1
    with pytest.raises(SliceContractError, match='invalid_option_groups_table'):
        storage.expand_slice_capture(tampered_price)
    atomic_json(disk_path, tampered_price)
    assert measure(tmp_path)['state'] == 'damaged'

    bad_version = copy.deepcopy(raw_disk)
    bad_version['option_groups_storage_version'] = 2
    with pytest.raises(SliceContractError, match='invalid_option_groups_table'):
        storage.expand_slice_capture(bad_version)

    dangling = copy.deepcopy(raw_disk)
    dangling['result'][0]['variants'][0]['option_groups'][0] = 'og_0000000000'
    with pytest.raises(SliceContractError, match='invalid_option_groups_table'):
        storage.expand_slice_capture(dangling)

    orphan = copy.deepcopy(raw_disk)
    extra_group = {'group': 'Orphan', 'options': []}
    orphan['option_groups_table'][storage._group_ref_id(extra_group)] = extra_group
    with pytest.raises(SliceContractError, match='invalid_option_groups_table'):
        storage.expand_slice_capture(orphan)
