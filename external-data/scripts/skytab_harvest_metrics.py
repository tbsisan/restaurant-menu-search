"""Read-only SkyTab evidence replay for the fleet; no scheduling or browser I/O.

Progress may come from an interrupted checkpoint. Completion requires a fresh
publication from the latest successful attempt, never a cached boolean.
"""
import argparse
import copy
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import random
from zoneinfo import ZoneInfo

from menu_capture_storage import load_checkpoint
from menu_detail_queue import sample_categories
from skytab_capture_storage import (digest, document, read_inventory, read_option,
    read_work, task_key, validate_catalog_capture)
from skytab_coverage import SCOPE, read_coverage
from skytab_data import SkyTabError, instant, store_id
from skytab_detail_queue import progress
from skytab_observation_history import current_capture,current_inventory,history_path

ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, OverflowError)
TARGET_FAILURES = frozenset(('source_unavailable', 'source_request_unavailable',
    'unsupported_menu_structure', 'data_rejected', 'local_storage_error',
    'evidence_invalid', 'checkpoint_invalid', 'unsupported_order_mode'))
PROFILE_FAILURES = frozenset(('browser_rate_limited', 'browser_access_denied',
    'browser_transport_error', 'proxy_verification_error', 'fulfillment_unverified'))
ENVIRONMENT_FAILURES = frozenset(('route_configuration_error', 'backend_unavailable'))


def timestamp(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError('Missing timestamp timezone')
    return result.timestamp()


def failure_effect(kind):
    if kind in TARGET_FAILURES:
        return 'target'
    if kind in PROFILE_FAILURES:
        return 'profile'
    if kind in ENVIRONMENT_FAILURES:
        return 'environment'
    return 'neutral' if kind in (None, 'interrupted') else 'unknown'


def validate_batch_inventory(selection, context, ident):
    """Check saved keys against their source, replaying sampled new batches."""
    if not selection or 'inventory_reference' not in selection:
        return  # Legacy selections lack this optional proof.
    catalog = read_inventory(selection['inventory_reference'], ident, context=context)
    tasks = {task_key(i, context): i for i in catalog['result']}
    if not set(selection['selected_keys']) <= set(tasks):
        raise SkyTabError('batch_inventory_differs')
    if 'eligible_keys' in selection:
        eligible = set(selection['eligible_keys'])
        if not eligible <= set(tasks):
            raise SkyTabError('batch_eligibility_differs')
        by_id = {i['item_id']: key for key, i in tasks.items()}
        groups = {s['section_id']: [by_id[i] for i in s['item_ids'] if by_id[i] in eligible]
            for s in catalog['sections']}
        chosen, categories = sample_categories(groups, mean=selection['mean_per_category'],
            count=selection['per_category'], rng=random.Random(selection['sample_seed']))
        if ([key for key in tasks if key in chosen] != selection['selected_keys'] or
                categories != selection['eligible_categories']):
            raise SkyTabError('batch_draw_differs')


def read_attempt(path, ident, now):
    value = load_checkpoint(path, schema_version=1, fields={
        'run_id': str, 'source_url': str, 'status': str, 'started_at': str})
    if value is None:
        return None
    validate_attempt(value, ident, now)
    return value


def validate_attempt(value, ident, now):
    if (type(value.get('schema_version')) is not int or value['schema_version']!=1 or value.get('platform') != 'skytab' or not value.get('run_id') or
            store_id(value['source_url']) != ident or value.get('order_mode') != 'pickup' or
            value['status'] not in ('running', 'success', 'failed', 'interrupted')):
        raise SkyTabError('invalid_attempt_identity')
    if (not isinstance(value.get('diagnostic',{}),dict) or
            value.get('capture') is not None and not isinstance(value['capture'],dict)):
        raise SkyTabError('invalid_attempt_fields')
    start = timestamp(value['started_at'])
    # Before step3 the report omitted its end clock. A legacy success can only
    # use the clock on its exact immutable publication at acceptance below.
    if value['status']=='success' and value.get('capture') and 'finished_at' not in value:
        raise SkyTabError('missing_attempt_finish')
    end = timestamp(value['finished_at']) if 'finished_at' in value else now.timestamp()
    if not start <= end <= now.timestamp():
        raise SkyTabError('invalid_attempt_chronology')


def harvest_metrics(path, source_url, *, mode='pickup', max_age_hours=24, now=None, context=None):
    """Recompute current progress, scope coverage and latest-attempt acceptance.

    ``context`` optionally pins the exact requested context. ``artifact_complete``
    means all advertised menus in that pickup context, not all possible dayparts.
    Individual expired/damaged options become pending; damaged inventory/queue
    evidence is explicit and never replaced or repaired by this reader.
    """
    now = now or datetime.now(timezone.utc)
    if now.utcoffset() is None or isinstance(max_age_hours, bool) or not math.isfinite(max_age_hours) or max_age_hours <= 0:
        raise ValueError('Positive finite receipt age and aware clock required')
    ident = store_id(source_url)
    path = Path(path)
    result = {'platform': 'skytab', 'order_mode': mode, 'source_url': source_url,
        'completion_scope': SCOPE, 'unadvertised_menus': 'unknown',
        'state': 'missing', 'catalog_complete': False, 'catalog_fresh': False, 'fresh': False,
        'runtime_verified': False, 'artifact_complete': False, 'menu_complete': False,
        'restaurant_complete': False, 'batch_complete': False, 'batch_exhausted': False,
        'successful': 0, 'successful_receipts': {}, 'receipt_times': {},
        'inventory_items': 0, 'pending_items': 0, 'active_batch_items': 0,
        'active_batch_pending': 0, 'deferred_items': 0, 'new_successful': 0,
        'run_id': None, 'inventory_run_id': None, 'context': None,
        'latest_attempt': None, 'current_run_reported': False,
        'menus': [], 'checkpoint_error': None, 'evidence_issues': [], 'scope_errors': []}
    if mode != 'pickup':
        result.update(state='unsupported', failure_kind='unsupported_order_mode', failure_effect='target')
        return result

    def issue(area, error, *, blocking=True):
        result['evidence_issues'].append({'area': area, 'blocking': blocking, 'reason':
            getattr(error, 'reason', str(error) if isinstance(error, SkyTabError) else type(error).__name__)})

    def fresh(stamp, ctx):
        return (0 <= now.timestamp() - stamp <= max_age_hours * 3600 and
            now.astimezone(ZoneInfo(ctx['timezone'])).date().isoformat() == ctx['capture_date'] and
            (ctx['schedule_kind'] == 'asap' or instant(ctx['scheduled_for']).timestamp() >= now.timestamp()))

    # Read all state before deriving anything. Projections supply references, not
    # truth. A malformed current state blocks completion but preserves evidence.
    index = None
    main = None
    work = None
    reports = []
    try:
        index = read_coverage(path, ident)
    except ERRORS as error:
        issue('coverage_index', error)
    try:
        main = load_checkpoint(path)
    except ERRORS as error:
        issue('main', error)
    try:
        work = read_work(path, ident, archives=index['captures'] if index else (), max_age_hours=max_age_hours)
    except ERRORS as error:
        result['checkpoint_error'] = getattr(error, 'reason', 'skytab_checkpoint_invalid')
        issue('checkpoint', error)
    try:
        report = read_attempt(str(path) + '.attempts.json', ident, now)
        if report:
            reports.append(report)
        if index and index.get('last_attempt'):
            validate_attempt(index['last_attempt'], ident, now)
            reports.append(index['last_attempt'])
    except ERRORS as error:
        issue('attempt', error)
    latest = max(reports, key=lambda r: timestamp(r['started_at'])) if reports else None
    if latest:
        # Two copies of one report can differ after a crash. Never prefer a
        # success to a running/failed copy at the same attempt timestamp.
        peers = [r for r in reports if r['started_at'] == latest['started_at']]
        if any(r['run_id'] != latest['run_id'] for r in peers):
            issue('attempt', SkyTabError('conflicting_attempt_identity'))
        latest = next((r for r in peers if r['status'] != 'success'), latest)
        result.update(latest_attempt=copy.deepcopy(latest), run_id=latest['run_id'])
    if work and work.get('run_id') and (not latest or work['run_id'] != latest['run_id']):
        try:
            started = work['attempt_started_at']
            if not timestamp(started) <= now.timestamp():
                raise SkyTabError('invalid_checkpoint_attempt_chronology')
            if latest is None or timestamp(started) >= timestamp(latest['started_at']):
                latest = {'run_id': work['run_id'], 'started_at': started, 'status': 'running',
                    'source_url': source_url, 'order_mode': 'pickup', 'report_source': 'checkpoint_only'}
                result.update(latest_attempt=latest, run_id=latest['run_id'])
        except ERRORS as error:
            issue('checkpoint_attempt', error)

    candidates = []
    blocked_scopes = set()
    seen = set()
    def candidate(saved, reference=None, record=None, *, blocking=False):
        try:
            if store_id(saved['source_url']) != ident:
                raise SkyTabError('capture_store_changed')
            catalog, window = validate_catalog_capture(saved, now=now)
            validate_batch_inventory(saved.get('detail_batch', {}), saved['context'], ident)
            if record and (saved['context'] != record['context'] or saved['active_menu']['menu_id'] != record['menu_id'] or
                    saved['capture_run']['run_id'] != record['capture_run_id']):
                raise SkyTabError('coverage_receipt_identity_changed')
            candidates.append({'main': saved, 'catalog': catalog, 'window': window, 'reference': reference})
            return True
        except ERRORS as error:
            issue('capture', error, blocking=reference is None or blocking)
            return False

    main_valid = candidate(main) if main else False
    records = list(index['captures']) if index else []
    if main_valid:
        records += [{'capture': row['capture'], 'context': row['capture_context'],
            'menu_id': row['menu_id'], 'capture_run_id': row['capture_run_id']}
            for row in main.get('menu_coverage', {}).get('menus', []) if row.get('capture')]
    if latest and latest.get('capture'):
        records.append({'capture': latest['capture']})
    for record in records:
        reference = record['capture']
        blocking = bool(latest and latest['status']=='success' and reference==latest.get('capture'))
        try:
            fingerprint = digest(reference)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            valid=candidate(document(reference), reference, record if 'context' in record else None, blocking=blocking)
            if 'context' in record:
                key=digest(record['context'])
                if valid:blocked_scopes.discard(key)
                else:blocked_scopes.add(key)
        except ERRORS as error:
            if 'context' in record:blocked_scopes.add(digest(record['context']))
            issue('capture_reference', error, blocking=blocking)

    # The latest unpublished inventory supersedes a prior main, even if its
    # worker failed before final validation/publication.
    current = max(candidates, key=lambda c: c['window'][1]) if candidates else None
    catalog = current['catalog'] if current else None
    ctx = current['main']['context'] if current else None
    inventory_run = current['main']['capture_run']['run_id'] if current else None
    inventory_stamp = current['window'][0] if current else None
    selection = current['main'].get('detail_batch', {}) if current else {}
    entries = {}
    if current:
        entries = {task_key(i, ctx): {'status': 'success', 'receipt': i['option_receipt']}
            for i in current['main']['result'] if i.get('options_captured') is True}
    if work and work.get('current_inventory'):
        try:
            cp_context = work['context']
            cp_catalog = read_inventory(work['current_inventory'], ident, context=cp_context)
            proof = document(work['current_inventory'])
            stamps = [document(proof[k])['captured_at'] for k in ('store', 'categories', 'items')]
            if any(type(s) not in (int, float) or not math.isfinite(s) for s in stamps):
                raise SkyTabError('invalid_inventory_timestamp')
            matched_publication = bool(current and current['main']['context']==cp_context and
                work['current_inventory'] in (current['main']['completion']['initial_inventory'],current['main']['completion']['final_inventory']))
            start = (timestamp(work['inventory_started_at']) if work.get('inventory_started_at') else
                current['window'][0] if matched_publication else min(stamps))
            if (not 0 <= start <= min(stamps) <= max(stamps) <= now.timestamp() or
                    any(datetime.fromtimestamp(s,ZoneInfo(cp_context['timezone'])).date().isoformat()!=cp_context['capture_date'] for s in stamps)):
                raise SkyTabError('invalid_inventory_chronology')
            if current is None or start >= current['window'][0]:
                catalog, ctx, inventory_stamp = cp_catalog, cp_context, start
                inventory_run = work.get('inventory_run_id') or (current['main']['capture_run']['run_id'] if matched_publication else work.get('run_id'))
                selection = work['selection']
                entries = work['entries']
                validate_batch_inventory(selection, ctx, ident)
        except ERRORS as error:
            issue('checkpoint_inventory', error)
    elif work:
        entries.update(work['entries'])

    def scan(cat, scope, detail_entries, stamp):
        tasks = {task_key(i, scope): i for i in cat['result']}
        successful = {}
        rejected = []
        inventory_fresh = fresh(stamp, scope)
        for key, item in tasks.items():
            entry = detail_entries.get(key, {})
            if entry.get('status') != 'success':
                continue
            try:
                value = read_option(entry['receipt'], item, scope, max_age_hours=max_age_hours, now=now)
                if inventory_fresh:
                    successful[key] = value
                else:
                    rejected.append({'item_id': item['item_id'], 'reason': 'context_or_inventory_stale'})
            except ERRORS as error:
                rejected.append({'item_id': item['item_id'], 'reason':
                    str(error) if isinstance(error, SkyTabError) else type(error).__name__})
        return tasks, successful, rejected, inventory_fresh

    published = {}
    for value in sorted(candidates, key=lambda c: c['window'][1]):
        saved = value['main'];scope = saved['context']
        items = {task_key(i, scope): {'status': 'success', 'receipt': i['option_receipt']}
            for i in saved['result'] if i.get('options_captured') is True}
        tasks, good, bad, is_fresh = scan(value['catalog'], scope, items, value['window'][0])
        for item in saved['result']:
            key = task_key(item, scope)
            if key in good and (good[key]['captured_at']>value['window'][1] or
                    any(item.get(k) != v for k, v in good[key].items())):
                good.pop(key)
                bad.append({'item_id': item['item_id'], 'reason': 'capture_option_differs'})
        observation_current=current_capture(saved,history=history_path(path))
        published[digest(scope)] = {**value, 'menu_complete': bool(tasks) and len(good) == len(tasks) and is_fresh and observation_current,
            'fresh': is_fresh, 'rejected_details': bad}

    if catalog is not None:
        tasks, good, rejected, is_fresh = scan(catalog, ctx, entries, inventory_stamp)
        queue = {'entries': entries, 'selection': selection, 'batch_history': work.get('batch_history', []) if work else []}
        value = progress(queue, tasks, good, run_id=inventory_run)
        reference=work.get('current_inventory') if work and work.get('inventory_run_id')==inventory_run else current['main']['completion']['final_inventory'] if current else None
        observation_current=bool(reference and current_inventory(reference,catalog,ctx,run_id=inventory_run))
        result.update(catalog_complete=observation_current, catalog_fresh=is_fresh,
            fresh=is_fresh and not any('stale' in row['reason'] for row in rejected),
            context=copy.deepcopy(ctx), inventory_run_id=inventory_run,
            inventory_items=len(tasks), successful=len(good), pending_items=len(tasks)-len(good),
            successful_receipts={k: v['option_receipt']['sha256'] for k, v in good.items()},
            receipt_times={k: v['captured_at'] for k, v in good.items()},
            progress=value, rejected_details=rejected, batch_complete=value['batch_complete'],
            batch_exhausted=value['batch_exhausted'], active_batch_items=value['active_batch_items'],
            active_batch_pending=value['active_batch_pending'], deferred_items=value['deferred_items'])
        if context is not None and ctx != context:
            result['context_matches'] = False
        else:
            result['context_matches'] = True
        active = published.get(digest(ctx))
        # A newer initial inventory has not passed the final inventory check.
        active_published = bool(active and active['main']['capture_run']['run_id'] == inventory_run and
            active['catalog'] == catalog)
        result['menu_complete'] = bool(active_published and active['menu_complete'] and len(good) == len(tasks) and digest(ctx) not in blocked_scopes)
        for menu in catalog['known_menus']:
            scope = {**ctx, 'menu_id': menu['menu_id']}
            saved = published.get(digest(scope))
            is_active = menu['menu_id'] == ctx['menu_id']
            complete = result['menu_complete'] if is_active else bool(saved and saved['menu_complete'] and digest(scope) not in blocked_scopes)
            damaged = digest(scope) in blocked_scopes
            if damaged:
                result['scope_errors'].append({'menu_id': menu['menu_id'], 'reason': 'unusable_latest_capture_proof'})
            result['menus'].append({'menu_id': menu['menu_id'], 'name': menu['name'],
                'status': 'damaged' if damaged else 'complete' if complete else 'stale' if saved and not saved['fresh'] else 'partial' if (saved or is_active) else 'pending',
                'menu_complete': complete, 'capture_run_id': saved['main']['capture_run']['run_id'] if saved else None})

    # Latest success must point to an immutable body with matching run, clocks,
    # context and active inventory. Legacy reports can use their indexed ref.
    if latest and latest['status'] == 'success':
        reference = latest.get('capture')
        if reference is None and index:
            reference = index.get('current_capture')
        accepted = next((v for v in candidates if v['reference'] == reference and reference is not None), None)
        if accepted:
            run = accepted['main']['capture_run']
            matching = (run['run_id'] == latest['run_id'] == inventory_run and
                run['started_at'] == latest['started_at'] and run['finished_at'] == latest.get('finished_at',run['finished_at']) and
                accepted['main']['context'] == ctx and accepted['catalog'] == catalog and
                latest.get('context', ctx) == ctx and
                (main is None or main == accepted['main']) and
                latest.get('complete') is accepted['main']['complete'] and
                latest.get('menu_complete',accepted['main'].get('menu_complete')) is accepted['main'].get('menu_complete') and
                current_capture(accepted['main'],history=history_path(path)))
            result.update(runtime_verified=matching, current_run_reported=matching)
    healthy_evidence = not any(i['blocking'] for i in result['evidence_issues']) and not result['checkpoint_error'] and not result['scope_errors']
    result['restaurant_complete'] = bool(healthy_evidence and result['context_matches'] and
        result['runtime_verified'] and result['fresh'] and result['menus'] and all(m['menu_complete'] for m in result['menus'])) if catalog else False
    result['artifact_complete'] = result['restaurant_complete']
    if latest:
        baseline=work.get('run_baseline_receipts',{}) if work and work.get('run_id')==latest['run_id'] else {}
        start=timestamp(latest['started_at'])
        end=timestamp(latest['finished_at']) if latest.get('finished_at') else now.timestamp()
        result['new_successful']=sum(baseline.get(k)!=v and start<=result['receipt_times'][k]<=end for k,v in result['successful_receipts'].items())
    kind = latest.get('diagnostic', {}).get('kind') if latest and latest['status'] in ('failed', 'interrupted') else None
    kind = kind or ('evidence_invalid' if not healthy_evidence else None)
    if kind is None and latest and latest['status'] == 'interrupted':
        kind = 'interrupted'
    result.update(failure_kind=kind, failure_effect=failure_effect(kind))
    result['state'] = ('damaged' if not healthy_evidence else 'unsupported' if kind == 'unsupported_menu_structure'
        else 'failed' if latest and latest['status'] == 'failed' else 'running' if latest and latest['status'] == 'running'
        else 'stale' if catalog and not result['fresh'] else 'complete' if result['artifact_complete']
        else 'partial' if catalog else 'missing')
    return result


def assess_attempt(path, source_url, *, run_id, exit_code, before=None, **kwargs):
    """Worker/done-file contract for a scheduler-generated run identity.

    Valid receipt gains survive interruption. Source/evidence failures block the
    target, configuration failures affect the environment, and only classified
    route/browser failures can pause a profile. Unknown failures need review.
    """
    value = harvest_metrics(path, source_url, **kwargs)
    report = value['latest_attempt'] or {}
    current = report.get('run_id') == run_id
    accepted = bool(exit_code == 0 and current and value['runtime_verified'] and report.get('status') == 'success' and
        value['catalog_fresh'] and not any(i['blocking'] for i in value['evidence_issues']) and value.get('context_matches', False))
    baseline = (before or {}).get('successful_receipts', {})
    start = timestamp(report['started_at']) if current else math.inf
    end = timestamp(report['finished_at']) if report.get('finished_at') else (kwargs.get('now') or datetime.now(timezone.utc)).timestamp()
    gains = sum(baseline.get(key) != receipt and start <= value['receipt_times'][key] <= end
        for key, receipt in value['successful_receipts'].items())
    kind = value['failure_kind']
    if not current and kind not in ('evidence_invalid','unsupported_order_mode'):
        kind = 'interrupted' if exit_code in (130, -2) else 'current_run_not_verified'
    elif not kind and not accepted:
        kind = 'interrupted' if exit_code in (130, -2) else 'current_run_not_verified'
    effect = failure_effect(kind)
    pause = effect == 'profile' and (not gains or kind == 'browser_rate_limited')
    value.update(new_successful=gains, current_run_reported=accepted,
        artifact_complete=bool(accepted and value['artifact_complete']),
        restaurant_complete=bool(accepted and value['restaurant_complete']),
        expected_run_id=run_id, exit_code=exit_code, accepted=accepted,
        productive=gains > 0, failure_kind=kind, failure_effect=effect,
        profile_health_effect='pause' if pause else 'neutral', unproductive=pause,
        target_failure={'reason': kind} if effect == 'target' else None)
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('url'); parser.add_argument('output', type=Path)
    parser.add_argument('--max-age-hours', type=float, default=24)
    parser.add_argument('--run-id'); parser.add_argument('--exit-code', type=int, default=0)
    args = parser.parse_args()
    options = {'max_age_hours': args.max_age_hours}
    value = assess_attempt(args.output, args.url, run_id=args.run_id, exit_code=args.exit_code, **options) if args.run_id else harvest_metrics(args.output, args.url, **options)
    print(json.dumps(value, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
