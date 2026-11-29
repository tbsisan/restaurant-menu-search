"""Fresh SpotOn progress and current-attempt acceptance, including older captures."""
from datetime import datetime, timezone

from menu_capture_storage import load_checkpoint
from spoton_capture_storage import load_work, validate_capture
from spoton_harvest_targets import target_identity
import spoton_lifecycle as lifecycle

ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration)


def instant(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None: raise ValueError('Aware timestamp required')
    return result


def failure_effect(kind):
    if kind in ('browser_transport_error', 'browser_access_denied', 'browser_capacity_or_rate_limit',
                'proxy_verification_error', 'source_transport_error', 'source_access_denied', 'source_rate_limited'):
        return 'profile'
    if kind in ('unsupported_menu_structure', 'data_rejected', 'local_storage_error', 'evidence_invalid',
                'output_lookup_ambiguous', 'unsupported_order_mode', 'inventory_changed'):
        return 'target'
    return 'neutral'


def validate_attempt(report, target, clock, source_urls=()):
    if (not isinstance(report, dict) or type(report.get('schema_version')) is not int or report['schema_version'] != 1
            or report.get('platform') != 'spoton' or report.get('order_mode') != 'pickup'
            or report.get('source_url') not in (target.ordering_url, *target.entry_urls, *source_urls)
            or not isinstance(report.get('run_id'), str) or not report['run_id']
            or report.get('status') not in ('running', 'partial', 'complete', 'failed', 'interrupted')
            or not isinstance(report.get('diagnostic', {}), dict)):
        raise ValueError('Invalid SpotOn attempt')
    start = instant(report['started_at']); end = instant(report.get('finished_at')) if 'finished_at' in report else clock
    if not start <= end <= clock or report['status'] != 'running' and 'finished_at' not in report:
        raise ValueError('Invalid SpotOn attempt window')


def batch_metrics(value, work, main, target, clock, max_age_hours, output):
    latest = value['latest_attempt']; cache = {}
    value.update(worker_scope='persistent_batch', sampling_applied=True, freshness_evaluated=True,
                 stale_evidence=False, reuse_rejections=[], reused_successful=0)
    def issue(area, error): value['evidence_issues'].append({'area': area, 'reason': getattr(error, 'code', type(error).__name__)})
    if main:
        try:
            validate_capture(main); target_identity(main['restaurant'], target)
            if latest and latest['run_id'] == main['capture_run']['run_id'] and latest['status'] in ('partial', 'complete'):
                validate_capture(main, output=output)
                if main.get('workflow_version') == 2 and (not work or any(work['units'].get(k) != entry for k, entry in main['detail_receipts'].items())):
                    raise ValueError('Current publication and checkpoint receipts differ')
                try:
                    if main.get('workflow_version') == 2:
                        lifecycle.validate_publication(main, clock=clock, max_age_hours=max_age_hours)
                    else:
                        stamps = [main['catalog_receipt']['request_started_at'], *(r['receipt']['request_started_at'] for r in main['detail_receipts'])]
                        if any(not lifecycle.fresh(stamp, main['context'], max_age_hours=min(max_age_hours, lifecycle.DEFAULT_MAX_AGE_HOURS), clock=clock) for stamp in stamps):
                            raise lifecycle.SpotOnContractError('detail_receipt_stale')
                    value.update(runtime_verified=True, batch_complete=main['completion']['batch_complete'],
                                 menu_complete=main['completion']['menu_complete'], artifact_complete=main['complete'])
                except ValueError as error:
                    if getattr(error, 'code', None) not in ('inventory_evidence_stale', 'detail_receipt_stale'): raise
                    value['stale_evidence'] = True
        except ERRORS as error: issue('publication', error)
    if work and work.get('inventory'):
        try:
            current = lifecycle.inventory(work['inventory'], cache=cache); target_identity(current['proof']['identity'], target)
            own = current['run_id'] == work.get('run_id')
            if own and (work['identity'] != current['proof']['identity'] or work['context'] != current['context']):
                raise ValueError('Checkpoint setup differs')
            if own or work.get('context') == current['context']:
                age = min(max_age_hours, work.get('max_age_hours', max_age_hours)); lifecycle.validate_age(age)
                results, rejected = lifecycle.scan(work, current, max_age_hours=age, clock=clock, cache=cache)
                value['reuse_rejections'] = rejected
                for rejected_entry in rejected:
                    if rejected_entry['reason'] not in ('detail_context_changed', 'detail_binding_changed', 'detail_receipt_stale', 'parser_evidence_stale'):
                        issue('detail_receipt', ValueError(rejected_entry['reason']))
                selection = work.get('selection') or {}; scope_matches = selection.get('context_key') == lifecycle.context_key(current['context'])
                if scope_matches:
                    lifecycle.validate_selection(selection, current, clock, cache=cache)
                    selected = selection['selected_keys']; deferred = selection['deferred_keys']
                elif selection.get('run_id') == current['run_id'] and selection.get('task'):
                    key = selection['task']['key']
                    if selection['task'] != current['tasks'][key][1]: raise ValueError('Legacy selection differs')
                    selected = [key]; deferred = []
                else:
                    selected = []; deferred = []
                    if own and any(s.get('run_id') == work['run_id'] and s.get('phase') == 'batch_selection' and s.get('status') == 'success' for s in work['stages']):
                        raise ValueError('Committed batch context differs')
                good = lifecycle.successful(results); baseline = {k for k, v in results.items() if latest and v['run_id'] != latest['run_id'] and v['supported']}
                from menu_detail_queue import resume_batch
                pending = resume_batch(selected, current['tasks'], good, deferred)
                value.update(successful=len(good), new_successful=len(good - baseline) if latest and own else 0,
                    reused_successful=len(baseline), partial_details=sum(not v['supported'] for v in results.values()), saved_units=len(results),
                    inventory_items=len(current['tasks']), pending_items=len(current['tasks']) - len(good), context=current['context'],
                    active_batch_items=pending['active_batch_items'], active_batch_pending=pending['active_batch_pending'],
                    sampling_applied=bool(selection.get('mean_per_category') or selection.get('per_category')) and not selection.get('requested_item_location_id'))
                if not lifecycle.fresh(current['packet']['started_at'], current['context'], max_age_hours=age, clock=clock):
                    value.update(stale_evidence=True, successful=0, new_successful=0, reused_successful=0, partial_details=0,
                        pending_items=len(current['tasks']), active_batch_pending=pending['active_batch_items'],
                        runtime_verified=False, batch_complete=False, menu_complete=False, artifact_complete=False)
        except ERRORS as error: issue('checkpoint_progress', error)
    kind = (latest.get('diagnostic') or {}).get('kind') if latest and latest['status'] in ('failed', 'interrupted') else None
    if kind == 'source_transport_error' and latest['diagnostic'].get('http_status') in (400, 404, 410, 422): kind = 'data_rejected'
    if value['evidence_issues']:
        kind = 'evidence_invalid'; value.update(runtime_verified=False, batch_complete=False, menu_complete=False, artifact_complete=False)
    value.update(failure_kind=kind, failure_effect=failure_effect(kind),
        state='damaged' if value['evidence_issues'] else latest['status'] if latest and latest['status'] in ('failed', 'interrupted') else
              'stale' if value['stale_evidence'] else latest['status'] if latest else 'missing')
    return value


def harvest_metrics(output, target, *, clock=None, max_age_hours=lifecycle.DEFAULT_MAX_AGE_HOURS):
    lifecycle.validate_age(max_age_hours)
    clock = clock or datetime.now(timezone.utc)
    if clock.utcoffset() is None: raise ValueError('Aware clock required')
    value = {'state': 'missing', 'worker_scope': 'single_item_probe', 'sampling_applied': False,
        'successful': 0, 'new_successful': 0, 'partial_details': 0, 'saved_units': 0,
        'inventory_items': 0, 'pending_items': None, 'active_batch_items': 0, 'active_batch_pending': 0,
        'artifact_complete': False, 'menu_complete': False, 'restaurant_complete': False, 'batch_complete': False,
        'runtime_verified': False, 'freshness_evaluated': False, 'context': None, 'latest_attempt': None,
        'failure_kind': None, 'failure_effect': 'neutral', 'evidence_issues': []}
    def issue(area, error):
        value['evidence_issues'].append({'area': area, 'reason': getattr(error, 'code', type(error).__name__)})
    work = main = None; reports = []
    try: work = load_work(output, target.ordering_url)
    except ERRORS as error: issue('checkpoint', error)
    try: main = load_checkpoint(output, schema_version=1)
    except ERRORS as error: issue('publication', error)
    source_urls = ()
    if work and work.get('identity'):
        try:
            target_identity(work['identity'], target)
            source_urls = (work['identity']['source_url'],)
        except ERRORS as error: issue('checkpoint_identity', error)
    try:
        report = load_checkpoint(str(output) + '.attempts.json', schema_version=1)
        if report: validate_attempt(report, target, clock, source_urls); reports.append(report)
    except ERRORS as error: issue('attempt', error)
    mirror = (work or {}).get('last_attempt')
    if mirror:
        try: validate_attempt(mirror, target, clock, source_urls); reports.append(mirror)
        except ERRORS as error: issue('attempt_mirror', error)
    latest = None
    if reports:
        newest = max(instant(r['started_at']) for r in reports)
        candidates = [r for r in reports if instant(r['started_at']) == newest]
        if len({r['run_id'] for r in candidates}) != 1: issue('attempt', ValueError('Ambiguous latest run'))
        latest = max(candidates, key=lambda r: ({'running': 0, 'partial': 1, 'complete': 1, 'interrupted': 2, 'failed': 3}[r['status']], instant(r.get('finished_at', r['started_at']))))
        value['latest_attempt'] = latest
    return batch_metrics(value, work, main, target, clock, max_age_hours, output)


def matches_requested(context, requested):
    if requested is None: return True
    if not context: return False
    schedule = context['schedule']
    if requested == 'asap': return schedule['kind'] == 'asap'
    return schedule['kind'] == 'scheduled' and instant(schedule['requested_for']) == instant(requested)


def assess_attempt(output, target, run_id, exit_code, *, clock=None, max_age_hours=lifecycle.DEFAULT_MAX_AGE_HOURS, requested_pickup_at=None):
    value = harvest_metrics(output, target, clock=clock, max_age_hours=max_age_hours); latest = value['latest_attempt'] or {}
    current = latest.get('run_id') == run_id
    accepted = exit_code == 0 and current and latest.get('status') in ('partial', 'complete') and value['runtime_verified'] and not value['evidence_issues'] and matches_requested(value['context'], requested_pickup_at)
    if not current: value['new_successful'] = 0
    kind = value['failure_kind'] if current or value['state'] == 'damaged' else 'current_run_not_verified'
    effect = failure_effect(kind)
    unproductive = effect == 'profile' and (kind in ('source_rate_limited', 'browser_capacity_or_rate_limit') or value['new_successful'] == 0)
    value.update(accepted=accepted, failure_kind=kind, failure_effect=effect, unproductive=unproductive,
        profile_health_effect='pause' if unproductive else 'neutral', target_failure={'reason': kind} if effect == 'target' else None)
    return value
