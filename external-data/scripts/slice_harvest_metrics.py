"""Read-only Slice progress/completion replay, including interrupted checkpoints."""
import copy
from datetime import datetime, timezone
from pathlib import Path

from menu_capture_storage import load_checkpoint
from slice_capture_storage import (load_work, envelope, expand_slice_capture, read_inventory, publication_catalog, validate_capture,
    scan_details, validate_selection_proof, fresh, instant, DEFAULT_MAX_AGE_HOURS, validate_age, ERRORS)
from slice_contract import canonical_url, detail_task, context_key, SliceContractError
from slice_detail_queue import progress
from slice_observation_history import current as current_observation


def failure_effect(kind):
    if kind in ('browser_transport_error', 'browser_access_denied', 'browser_rate_limited', 'proxy_verification_error'):
        return 'profile'
    if kind in ('unsupported_menu_structure', 'data_rejected', 'local_storage_error', 'evidence_invalid', 'output_lookup_ambiguous'):
        return 'target'
    return 'neutral'


def validate_attempt(report, source_url, clock):
    if (type(report.get('schema_version')) is not int or report['schema_version'] != 1 or report.get('platform') != 'slice' or
            report.get('source_url') != source_url or report.get('order_mode') != 'pickup' or
            not isinstance(report.get('run_id'), str) or not report['run_id'] or
            report.get('status') not in ('running', 'partial', 'complete', 'failed', 'interrupted')):
        raise SliceContractError('invalid_attempt_identity')
    start = instant(report['started_at']); end = instant(report['finished_at']) if 'finished_at' in report else clock
    if not start <= end <= clock: raise SliceContractError('invalid_attempt_chronology')
    if report['status'] != 'running' and 'finished_at' not in report: raise SliceContractError('missing_attempt_finish')
    if not isinstance(report.get('diagnostic') or {}, dict): raise SliceContractError('invalid_attempt_diagnostic')


def harvest_metrics(output, target, *, max_age_hours=DEFAULT_MAX_AGE_HOURS, clock=None):
    validate_age(max_age_hours); clock = clock or datetime.now(timezone.utc)
    if clock.utcoffset() is None: raise ValueError('Aware clock required')
    output = Path(output); source_url = canonical_url(target.ordering_url)
    value = {'state': 'missing', 'successful': 0, 'inventory_products': 0, 'pending_products': None,
        'artifact_complete': False, 'menu_complete': False, 'restaurant_complete': False, 'batch_complete': False,
        'batch_exhausted': False, 'active_batch_items': 0, 'active_batch_pending': 0, 'deferred_items': 0,
        'worker_scope': 'persistent_batch', 'completion_scope': 'active_menu', 'latest_attempt': None,
        'capture_run_id': None, 'inventory_run_id': None, 'runtime_verified': False, 'catalog_fresh': False,
        'context': None, 'successful_receipts': {}, 'new_successful': 0, 'evidence_issues': [], 'rejected_details': [],
        'failure_kind': None, 'failure_effect': 'neutral', 'sampling_zero_draw': False}
    work = main = publication = current = None; cache = {}; reports = []
    def issue(area, error, blocking=True):
        value['evidence_issues'].append({'area': area, 'reason': getattr(error, 'code', type(error).__name__), 'blocking': blocking})
    try: work = load_work(output, source_url)
    except ERRORS as error: issue('checkpoint', error)
    try:
        raw_main = load_checkpoint(output)
        main = expand_slice_capture(raw_main) if raw_main is not None else None
    except ERRORS as error: issue('publication', error)
    for candidate in (work.get('last_attempt') if work else None,):
        if candidate:
            try: validate_attempt(candidate, source_url, clock); reports.append(candidate)
            except ERRORS as error: issue('checkpoint_attempt', error)
    try:
        report = load_checkpoint(str(output)+'.attempts.json')
        if report: validate_attempt(report, source_url, clock); reports.append(report)
    except ERRORS as error: issue('attempt', error)
    if work and work.get('attempt_started_at') and work.get('run_id'):
        if not reports or instant(work['attempt_started_at']) >= max(instant(r['started_at']) for r in reports) and work['run_id'] not in {r['run_id'] for r in reports}:
            fallback = {'schema_version': 1, 'platform': 'slice', 'source_url': source_url, 'order_mode': 'pickup',
                'run_id': work['run_id'], 'started_at': work['attempt_started_at'], 'status': 'running', 'report_source': 'checkpoint'}
            try: validate_attempt(fallback, source_url, clock); reports.append(fallback)
            except ERRORS as error: issue('checkpoint_attempt', error)
    latest = None
    if reports:
        started = max(instant(r['started_at']) for r in reports)
        peers = [r for r in reports if instant(r['started_at']) == started]
        if len({r['run_id'] for r in peers}) != 1: issue('attempt_identity', SliceContractError('conflicting_attempts'))
        rank = {'complete': 0, 'partial': 0, 'running': 1, 'interrupted': 2, 'failed': 2}
        latest = max(peers, key=lambda r: rank[r['status']])
        value['latest_attempt'] = copy.deepcopy(latest)
    if main:
        try:
            if main['source_url'] != source_url: raise SliceContractError('capture_identity_changed')
            if main.get('workflow_version') == 2:
                publication = publication_catalog(main, clock=clock, cache=cache)
            else:
                validate_capture(main)
                refs = [r for r in (work or {}).get('captures', ()) if envelope(r)['data'] == main]
                if not refs: raise SliceContractError('missing_legacy_origin')
                publication = read_inventory(refs[-1], clock=clock, cache=cache)
            current = publication
            value['capture_run_id'] = main['capture_run']['run_id']
        except ERRORS as error: issue('publication', error)
    if work and work.get('inventory'):
        try:
            inventory = read_inventory(work['inventory'], clock=clock, cache=cache)
            if current is None or instant(inventory['catalog_at']) >= instant(current['catalog_at']): current = inventory
        except ERRORS as error: issue('checkpoint_inventory', error)
    if current:
        catalog, context = current['catalog'], current['context']
        if target.expected_shop_id and catalog['restaurant']['shop_id'] != target.expected_shop_id:
            issue('identity', SliceContractError('identity_mismatch'))
        value.update(context=context, inventory_run_id=current['run_id'], inventory_products=len(catalog['result']),
            catalog_fresh=fresh(current['catalog_at'], context, max_age_hours=max_age_hours, clock=clock))
        tasks = {detail_task(p, context)['key']: p for p in catalog['result']}
        selection = (work or {}).get('selection', {})
        if selection and selection['context_key'] != context_key(context):
            if latest and latest['status'] in ('partial', 'complete'):
                issue('selection_context', SliceContractError('batch_context_changed'))
            selection = {}
        if selection:
            try: value['evidence_issues'].extend(validate_selection_proof(selection, clock=clock, cache=cache))
            except ERRORS as error: issue('selection', error)
        queue = {'entries': (work or {}).get('entries', {}), 'selection': selection}
        good, rejected = scan_details(queue, catalog, context, max_age_hours=max_age_hours, clock=clock, cache=cache)
        value['rejected_details'] = rejected
        if not value['catalog_fresh']: good = {}
        result = progress(queue, tasks, good, inventory_validated=value['catalog_fresh'], publication_validated=False)
        batch_active = set(selection.get('selected_keys', ())) - set(selection.get('deferred_keys', ()))
        value.update(successful=len(good), pending_products=len(tasks)-len(good),
            successful_receipts={k: v['receipt']['sha256'] for k, v in good.items()},
            batch_complete=result['batch_complete'], batch_exhausted=result['batch_exhausted'],
            active_batch_items=len(batch_active), active_batch_pending=len(result['batch_pending_keys']),
            deferred_items=result['deferred_products'], sampling_zero_draw=result['sampling_zero_draw'], progress=result)
        # A failed/running attempt or a newer unpublished inventory invalidates
        # acceptance, while its independent successful receipts still count.
        if latest and latest['status'] in ('partial', 'complete') and publication and main:
            try:
                saved = envelope(latest['capture'])
                validate_capture(main, run_id=latest['run_id'], clock=clock)
                run = main['capture_run']
                end_matches = (run['finished_at'] == latest['finished_at'] if main.get('workflow_version') == 2 else
                    instant(run['finished_at']) <= instant(saved['captured_at']) <= instant(latest['finished_at']))
                selection_matches = (main.get('workflow_version') is None or main['detail_batch'] == selection)
                value['runtime_verified'] = bool(selection_matches and saved['data'] == main and saved['run_id'] == latest['run_id'] == current['run_id'] and
                    run['started_at'] == latest['started_at'] and end_matches and
                    publication['reference'] == current['reference'] and main['context'] == context and current_observation(main))
            except ERRORS as error: issue('publication_details', error, blocking=False)
        if latest:
            start = instant(latest['started_at']); end = instant(latest['finished_at']) if 'finished_at' in latest else clock
            value['new_successful'] = sum(v['run_id'] == latest['run_id'] and start <= instant(v['captured_at']) <= end for v in good.values())
        healthy = not any(i['blocking'] for i in value['evidence_issues'])
        complete = bool(healthy and value['runtime_verified'] and value['catalog_fresh'] and good and len(good) == len(tasks))
        value.update(menu_complete=complete, artifact_complete=complete)
    healthy = not any(i['blocking'] for i in value['evidence_issues'])
    kind = (latest.get('diagnostic') or {}).get('kind') if latest and latest['status'] in ('failed', 'interrupted') else None
    kind = kind or ('evidence_invalid' if not healthy else None)
    value.update(failure_kind=kind, failure_effect=failure_effect(kind))
    value['state'] = ('damaged' if not healthy else 'failed' if latest and latest['status'] == 'failed' else
        'interrupted' if latest and latest['status'] == 'interrupted' else 'running' if latest and latest['status'] == 'running' else
        'stale' if current and not value['catalog_fresh'] else 'complete' if value['artifact_complete'] else 'partial' if current else 'missing')
    return value


def assess_attempt(output, target, run_id, exit_code, **kwargs):
    value = harvest_metrics(output, target, **kwargs); report = value['latest_attempt'] or {}
    current = report.get('run_id') == run_id
    accepted = bool(exit_code == 0 and current and value['runtime_verified'] and value['catalog_fresh'] and
        report.get('status') in ('partial', 'complete') and not any(i['blocking'] for i in value['evidence_issues']))
    kind = value['failure_kind']
    if not current:
        value['new_successful'] = 0
        if kind != 'evidence_invalid': kind = None
    if not accepted and not kind: kind = 'interrupted' if exit_code in (130, -2, -15) else 'current_run_not_verified'
    effect = failure_effect(kind)
    pause = not accepted and effect == 'profile' and (not value['new_successful'] or kind == 'browser_rate_limited')
    value.update(accepted=accepted, run_id=run_id, failure_kind=kind, failure_effect=effect,
        unproductive=pause, profile_health_effect='pause' if pause else 'neutral',
        artifact_complete=bool(accepted and value['artifact_complete']), target_failure={'reason': kind} if not accepted and effect == 'target' else None)
    return value
