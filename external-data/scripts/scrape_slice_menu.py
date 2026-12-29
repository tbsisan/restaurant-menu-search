#!/usr/bin/env python3
"""Verified ASAP pickup catalog and persistent, resumable product detail batches."""
import argparse
import copy
from pathlib import Path
import random
import re
import signal
import uuid
import math
from zoneinfo import ZoneInfo

import requests

from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import (atomic_json, atomic_write, capture_lock, CheckpointError, CaptureLockedError)
from scrape_network_policy import require_capture_proxy
from slice_browser import (SliceBrowser, SliceBrowserError, BrowserRequestError, observation,
                           options_url, validate_native_item, native_initial_selections)
from slice_capture_storage import (artifact, compact_slice_capture, now, load_work, validate_capture, validate_catalog_context,
    scan_details, read_detail, validate_selection_proof, seal, DEFAULT_MAX_AGE_HOURS, validate_age, read)
from slice_detail_queue import select_batch, progress, validate_sampling
from slice_contract import canonical_url, stable_id, require_supported, detail_task, SliceContractError
from slice_data import parse_catalog, parse_options, rendered_snapshot, validate_rendered
import slice_observation_history as observations

REQUEST_DELAY = (4., 7.)
RETRY_DELAY = (4., 7.)


def classify(error, phase):
    result = {'outcome': 'failure', 'retryable': False, 'recovery_required': False,
              'phase': phase, 'error_type': type(error).__name__}
    if isinstance(error, (BrowserRequestError, requests.RequestException)):
        status = error.status if isinstance(error, BrowserRequestError) else error.response.status_code if error.response is not None else None
        result.update(kind='browser_transport_error', http_status=status)
        if status in (401, 403): result['kind'] = 'browser_access_denied'
        if status == 429: result['kind'] = 'browser_rate_limited'
        result['retryable'] = phase in ('catalog_get', 'options_get') and (
            status is None or type(status) is int and 500 <= status < 600)
        if getattr(error, 'retry_after', None): result['retry_after'] = error.retry_after
    elif isinstance(error, ProxyVerificationError): result['kind'] = 'proxy_verification_error'
    elif isinstance(error, SliceContractError):
        result['reason'] = error.code
        result['kind'] = ('capture_expired' if 'stale' in error.code else
                          'route_configuration_error' if error.code.startswith('proxy_configuration') else
                          'fulfillment_unverified' if error.code == 'unsupported_schedule' else
                          'unsupported_menu_structure' if error.code.startswith('unsupported_') else
                          'fulfillment_unverified' if 'pickup' in error.code or 'fulfillment' in error.code else
                          'browser_access_denied' if error.code == 'browser_access_blocked' else
                          'proxy_verification_error' if error.code == 'proxy_egress_unverified' else
                          'backend_unavailable' if error.code == 'official_backend_unavailable' else 'data_rejected')
    elif isinstance(error, InteractionError): result['kind'] = 'interaction_unverified'
    elif isinstance(error, (CheckpointError, CaptureLockedError, OSError)): result['kind'] = 'local_storage_error'
    elif isinstance(error, KeyboardInterrupt): result['kind'] = 'interrupted'
    else: result['kind'] = 'worker_error'
    if getattr(error, 'reference', None): result['artifact'] = error.reference
    return result


def pickup_path(path):
    path = Path(path)
    if path.parent.name == 'delivery':
        raise SliceContractError('unsupported_order_mode')
    return path if path.parent.name == 'pickup' else path.parent / 'pickup' / path.name


def scrape(args, client=None):
    require_supported(order_mode=args.order_mode)
    target_fraction = getattr(args, 'target_fraction', None)
    max_per_section = getattr(args, 'max_per_section', None)
    raw_overlap_rate = getattr(args, 'overlap_rate', 0.0)
    overlap_rate = 0.0 if raw_overlap_rate is None else raw_overlap_rate
    validate_sampling(
        args.mean_per_category, args.per_category, args.sample_seed,
        fraction=target_fraction, max_per_section=max_per_section, overlap_rate=overlap_rate,
    )
    validate_age(args.max_age_hours)
    if type(args.detail_limit) is not int or args.detail_limit < 0: raise ValueError('Detail limit must be nonnegative')
    if (not math.isfinite(args.latitude) or not -90 <= args.latitude <= 90 or
            not math.isfinite(args.longitude) or not -180 <= args.longitude <= 180):
        raise ValueError('Invalid Slice geolocation')
    ZoneInfo(args.timezone)
    source_url = canonical_url(args.url)
    if args.item_id is not None: stable_id(args.item_id)
    if args.expected_shop_id is not None: stable_id(args.expected_shop_id)
    if type(args.max_request_attempts) is not int or args.max_request_attempts < 1:
        raise ValueError('Request attempts must be positive')
    run_id = args.run_id or uuid.uuid4().hex
    if not isinstance(run_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', run_id):
        raise ValueError('Invalid run ID')
    output = pickup_path(args.output)
    pacing = Pacing({'request': args.request_delay, 'retry': args.retry_delay})
    pacing.draw('request'); pacing.draw('retry')
    tab = browser = work = active = publish_progress = None
    phase = 'checkpoint'
    report = {'schema_version': 1, 'platform': 'slice', 'run_id': run_id, 'source_url': source_url,
              'order_mode': 'pickup', 'status': 'running', 'started_at': now(), 'complete': False}
    report_path = Path(str(output) + '.attempts.json')
    checkpoint_path = Path(str(output) + '.checkpoint.json')
    with capture_lock(str(output) + '.lock'):
        def save(label, value):
            return artifact(output, label, value, run_id)
        def persist():
            if work is not None:
                if publish_progress is not None:
                    work['progress'] = report['progress'] = publish_progress()
                work['last_attempt'] = copy.deepcopy(report)
                atomic_json(checkpoint_path, work)
            atomic_json(report_path, report)
        def stage(name, operation, *, retry=False, reference=None):
            nonlocal phase
            phase = name
            record = {'run_id': run_id, 'phase': name, 'status': 'running', 'attempts': []}
            work['stages'].append(record)
            report['current_phase'] = name
            persist()
            def attempt():
                try:
                    return {'value': operation(), 'diagnostic': {'outcome': 'success', 'retryable': False}}
                except (BrowserRequestError, requests.RequestException, ProxyVerificationError, SliceContractError, InteractionError) as error:
                    if reference is not None and getattr(error, 'reference', None) is None:
                        error.reference = reference
                    diagnostic = classify(error, name)
                    diagnostic['recovery_required'] = bool(retry and diagnostic['retryable'])
                    return {'error': error, 'diagnostic': diagnostic}
            def checkpoint(packet, diagnostics):
                record.update(attempts=diagnostics, status='success' if 'value' in packet else 'retrying' if diagnostics[-1]['retry_planned'] else 'failed')
                value = packet.get('value')
                if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], dict) and {'path', 'sha256'} <= value[1].keys():
                    record['artifact'] = value[1]
                report['last_attempt'] = copy.deepcopy(diagnostics[-1])
                persist()  # Durable retry plan BEFORE shared backoff/recovery.
            try:
                result = run_capture(attempt, lambda p: p['diagnostic'], checkpoint,
                                     max_attempts=args.max_request_attempts if retry else 1, pacing=pacing,
                                     recover=(lambda _: bool(browser.checked_state())) if retry else None)
            except BaseException as error:
                record.update(status='interrupted' if isinstance(error, KeyboardInterrupt) else 'failed',
                              diagnostic=classify(error, name))
                persist()
                raise
            record['stop_reason'] = result.stop_reason
            persist()
            if 'error' in result.value: raise result.value['error']
            return result.value['value']
        try:
            work = load_work(output, source_url)
            observations.prepare_history(output, source_url, work)
            work.update(run_id=run_id, attempt_started_at=report['started_at'], status='running')
            persist()
            if client is None:
                try: client = CamoufoxRestClient(args.server, args.user or 'slice-capture-' + uuid.uuid4().hex)
                except ValueError: raise SliceBrowserError('proxy_configuration_invalid') from None
            phase = 'preflight'
            try: require_capture_proxy(client.proxy, 'Slice batch capture')
            except RuntimeError: raise SliceBrowserError('proxy_configuration_required_home_direct_disabled') from None
            def backend():
                if client.health() is not True: raise SliceBrowserError('official_backend_unavailable')
                return save('backend', {'backend': 'official-camoufox', 'verified': True})
            backend_ref = stage('backend', backend)
            tab = stage('open', lambda: client.open_tab(source_url, args.latitude, args.longitude, args.timezone))
            if client.route_verified is not True or not isinstance(getattr(client, 'egress_evidence', None), dict):
                raise SliceBrowserError('proxy_egress_unverified')
            egress_ref = save('egress', client.egress_evidence)
            browser = SliceBrowser(client, tab, save, pacing)
            committed = stage('fulfillment', browser.prepare_pickup)
            context = browser.context
            observation(context, committed)
            fulfillment_ref = save('fulfillment-verified', committed)
            def discover(label, operation):
                record = observations.observer(output, source_url, context, run_id=run_id, label=label)
                state = {'catalog': None, 'packet': None, 'reference': None}; committing = False
                def finish(complete, reason):
                    nonlocal committing
                    committing = True
                    pointer = record(state['catalog'], state['packet'], state['reference'], complete=complete, stop_reason=reason)
                    work['observation'] = report['observation'] = pointer
                    persist()
                    return pointer
                try:
                    operation(state)
                    pointer = finish(True, 'inventory_validated')
                    return state['catalog'], state['packet'], state['reference'], pointer
                except BaseException as error:
                    if not committing:
                        if state['reference'] is None and getattr(error, 'reference', None) is not None:
                            state['reference'] = error.reference
                            try: state['packet'] = read(error.reference, run_id)
                            except (OSError, ValueError, KeyError, TypeError): pass
                        finish(False, 'interrupted' if isinstance(error, KeyboardInterrupt) else 'discovery_failed')
                    raise
            def initial_discovery(state):
                state['packet'], state['reference'] = stage('catalog_get', lambda: browser.get('catalog-response', source_url), retry=True)
                state['catalog'] = stage('catalog_parse', lambda: parse_catalog(state['packet']['body'], state['packet']['url'],
                    observed_at=state['packet']['context_before']['observed_at'],
                    requested_url=source_url, expected_shop_id=args.expected_shop_id or context['shop_id']), reference=state['reference'])
                stage('catalog_context', lambda: validate_catalog_context(state['catalog']), reference=state['reference'])
                if state['catalog']['restaurant']['shop_id'] != context['shop_id']:
                    raise SliceBrowserError('identity_mismatch')
            catalog, source, catalog_ref, initial_observation = discover('initial', initial_discovery)
            inventory_proof = save('inventory-proof', {'schema_version': 1, 'kind': 'verified_inventory',
                'context': context, 'source_url': source_url, 'started_at': report['started_at'],
                'observation': initial_observation, 'observation_system': True, 'include_ratings': True,
                'evidence': {'backend': backend_ref, 'egress': egress_ref, 'fulfillment': fulfillment_ref, 'catalog': catalog_ref}})
            work.update(context=context, catalog=catalog_ref, inventory=inventory_proof)
            tasks = {detail_task(p, context)['key']: p for p in catalog['result']}
            receipt_cache = {}
            results, rejected = scan_details(work, catalog, context, max_age_hours=args.max_age_hours, cache=receipt_cache)
            for row in rejected:
                work['entries'][row['key']].update(status='invalidated', reuse_rejected=row['reason'])
            baseline = set(results)
            work['run_baseline_receipts'] = {k: v['receipt']['sha256'] for k, v in results.items()}
            plan = select_batch(work, tasks, catalog['sections'], results, requested=[args.item_id] if args.item_id else (),
                mean=args.mean_per_category, count=args.per_category, fraction=target_fraction,
                max_per_section=max_per_section, overlap_rate=overlap_rate, detail_limit=args.detail_limit,
                seed=args.sample_seed, context=context, inventory_reference=inventory_proof, max_age_hours=args.max_age_hours)
            stage('batch_validation', lambda: validate_selection_proof(work['selection'], strict_exclusions=not plan['resumed']))
            publish_progress = lambda: progress(work, tasks, results, inventory_validated=True,
                initial_successful=baseline, publication_validated=False)
            pending = plan['pending_keys'][:args.detail_limit] if args.detail_limit else plan['pending_keys']
            revisit_keys = [k for k in (plan.get('revisit_keys') or ()) if k in tasks and k not in set(pending)]
            revisit_set = set(revisit_keys)
            visit_order = list(pending) + revisit_keys
            if revisit_keys:
                visit_seed = (work['selection'].get('sample_seed') if work['selection'].get('sample_seed') is not None
                              else int(work['selection']['batch_id'][:16], 16)) ^ 0x3C3C3C
                random.Random(visit_seed).shuffle(visit_order)
            report.update(batch_id=work['selection']['batch_id'], resumed=plan['resumed'], run_selected_keys=pending)
            if revisit_keys:
                report['run_overlap_keys'] = revisit_keys
            persist()  # Committed selection is durable BEFORE the first option request.
            for key in visit_order:
                product = tasks[key]; task = detail_task(product, context)
                is_revisit = key in revisit_set
                if not is_revisit:
                    active = work['entries'].setdefault(key, {'product_id': product['item_id'], 'history': []})
                    active.update(status='capturing', run_id=run_id)
                report['current_product_id'] = product['item_id']
                persist()
                response, response_ref = stage('options_get', lambda: browser.get('options-response', options_url(context, product), api=True), retry=True)
                detailed = stage('options_parse', lambda: parse_options(response['body'], product, context['shop_id']), reference=response_ref)
                native, native_ref = stage('native_item', lambda: browser.native_item(detailed))
                stage('native_validation', lambda: validate_native_item(native, detailed, context), reference=native_ref)
                receipt_ref = save('detail-receipt', {'schema_version': 2, 'context': context, 'task': task,
                    'inventory': inventory_proof, 'response': response_ref, 'native': native_ref, 'normalized': detailed,
                    'native_initial_selections': native_initial_selections(native, detailed)})
                value = stage('receipt_validation', lambda: read_detail(receipt_ref, product, context, max_age_hours=args.max_age_hours, cache=receipt_cache))
                entry = work['entries'].setdefault(key, {'product_id': product['item_id'], 'history': []})
                if entry.get('receipt'): entry['history'].append(entry['receipt'])
                entry.pop('origin', None)
                entry.update(status='success', run_id=run_id, receipt=receipt_ref)
                results[key] = value
                active = None
                report.pop('current_product_id', None)
                persist()  # Independently provable progress survives failure before final publication.
            def final_discovery(state):
                state['packet'], state['reference'] = stage('final_inventory', browser.inventory)
                state['catalog'] = stage('final_catalog_parse', lambda: parse_catalog(state['packet']['html'], state['packet']['url'],
                    requested_url=source_url, expected_shop_id=context['shop_id']), reference=state['reference'])
                stage('final_catalog_context', lambda: validate_catalog_context(state['catalog']), reference=state['reference'])
            final_catalog, inventory, inventory_ref, final_observation = discover('final', final_discovery)
            stage('inventory_validation', lambda: validate_rendered(catalog, rendered_snapshot(inventory['html'], inventory['url'])), reference=inventory_ref)
            if not observations.same_inventory(catalog, final_catalog): raise SliceBrowserError('inventory_changed_during_capture')
            results, rejected = scan_details(work, catalog, context, max_age_hours=args.max_age_hours)
            for row in rejected: work['entries'][row['key']].update(status='invalidated', reuse_rejected=row['reason'])
            capture = copy.deepcopy(catalog)
            capture['validation'].update(fulfillment_verified=True, fulfillment_method='native_committed_order_controls')
            for row in capture['result']:
                value = results.get(detail_task(row, context)['key'])
                if value:
                    row.update(copy.deepcopy(value['normalized']), option_receipt=value['receipt'])
                    if value.get('origin'): row['option_origin'] = value['origin']
                    if 'native_initial_selections' in value: row['native_initial_selections'] = copy.deepcopy(value['native_initial_selections'])
                row.update(order_mode='pickup', order_mode_verified=True)
            completion = progress(work, tasks, results, inventory_validated=True, initial_successful=baseline)
            finished = now()
            capture.update(workflow_version=2, status='complete' if completion['menu_complete'] else 'partial',
                complete=completion['menu_complete'], order_mode='pickup', order_mode_verified=True, context=context,
                inventory_proof=inventory_proof, discovery_observations={'initial': initial_observation, 'final': final_observation},
                max_age_hours=args.max_age_hours, evaluated_at=finished, baseline_keys=sorted(baseline),
                detail_batch=copy.deepcopy(work['selection']), completion=completion,
                capture_run={'run_id': run_id, 'backend': 'official-camoufox', 'proxy_verified': True,
                             'profile_id': client.user_id, 'status': 'success', 'started_at': report['started_at'], 'finished_at': finished},
                evidence={'backend': backend_ref, 'egress': egress_ref, 'fulfillment': fulfillment_ref,
                          'catalog': catalog_ref, 'inventory': inventory_ref})
            if len(results) == 1:
                key, value = next(iter(results.items()))
                capture.update(selected_product_id=tasks[key]['item_id'], detail_receipt=value['receipt'], native_check=value['native_check'])
            seal(capture, output)
            stage('validate_capture', lambda: validate_capture(capture, run_id=run_id))
            compacted = compact_slice_capture(capture)
            immutable = save('capture', compacted)
            atomic_json(output, compacted)
            work['captures'].append(immutable)
            work['status'] = capture['status']
            report.update(status=capture['status'], stop_reason='menu_complete' if completion['menu_complete'] else
                'sample_empty' if completion['sampling_zero_draw'] else 'batch_complete' if completion['batch_complete'] else
                'selection_empty' if not work['selection']['selected_keys'] else 'batch_deferred' if completion['batch_exhausted'] else 'detail_limit',
                capture=immutable, successful_products=len(results), inventory_products=len(tasks),
                finished_at=finished, complete=capture['complete'])
            publish_progress = lambda: copy.deepcopy(completion)
            persist()
            return capture
        except BaseException as error:
            status = 'interrupted' if isinstance(error, KeyboardInterrupt) else 'failed'
            diagnostic = classify(error, phase)
            report.update(status=status, diagnostic=diagnostic, finished_at=now())
            if work is not None:
                work.update(status=status, diagnostic=diagnostic)
                if active is not None and active.get('status') != 'success': active['status'] = status
            if tab is not None:
                evidence = {}
                try:
                    if browser is not None: evidence['state'] = save('failed-browser-state', browser.state())
                    evidence['page'] = save('failed-page', {'url': client.evaluate(tab, 'location.href'),
                        'html': client.evaluate(tab, 'document.documentElement.outerHTML'),
                        'text': client.evaluate(tab, 'document.body.innerText')})
                    evidence['screenshot'] = atomic_write(output.parent / (output.stem + '-raw') / ('failure-' + run_id + '.png'), client.screenshot(tab))
                except Exception as failed: evidence['read_error_type'] = type(failed).__name__
                report['failure_evidence'] = evidence
            persist()
            raise
        finally:
            try:
                if tab is not None: client.close_tab(tab)
                if client is not None and args.user is None: client.close_session()
            except BaseException as error:
                report.update(status='interrupted' if isinstance(error, KeyboardInterrupt) else 'failed',
                    diagnostic=classify(error, 'cleanup'), finished_at=now(), complete=False)
                if work is not None: work.update(status=report['status'], diagnostic=report['diagnostic'])
                persist()
                raise


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('url'); p.add_argument('output', type=Path)
    p.add_argument('--item-id', help='restrict new batches to this product; outstanding committed batches resume first')
    sampling = p.add_mutually_exclusive_group()
    sampling.add_argument('--mean-per-category', type=float)
    sampling.add_argument('--per-category', type=int)
    sampling.add_argument('--target-fraction', type=float, default=None,
                          help='proportional fraction in (0, 1] of items per category for a new batch (absorbs final <=5 tail items)')
    p.add_argument('--max-per-section', type=int, default=None,
                   help='optional per-section cap on sampled items for a new batch')
    p.add_argument('--overlap-rate', type=float, default=0.0,
                   help='optional fraction in [0, 1] of batch size to revisit from already-captured items on run 2+')
    p.add_argument('--sample-seed', type=int)
    p.add_argument('--detail-limit', type=int, default=0, help='cap requests this run, preserving the full committed selection; 0 means no cap')
    p.add_argument('--max-age-hours', type=float, default=DEFAULT_MAX_AGE_HOURS)
    p.add_argument('--expected-shop-id')
    p.add_argument('--order-mode', choices=('pickup',), default='pickup')
    p.add_argument('--server', default='http://127.0.0.1:9377')
    p.add_argument('--user', help='scheduler-owned REST profile; otherwise create and clean up an owned profile')
    p.add_argument('--run-id')
    p.add_argument('--request-delay', type=float, nargs=2, default=REQUEST_DELAY)
    p.add_argument('--retry-delay', type=float, nargs=2, default=RETRY_DELAY)
    p.add_argument('--max-request-attempts', type=int, default=2)
    p.add_argument('--latitude', type=float, default=42.2140517)
    p.add_argument('--longitude', type=float, default=-83.1869847)
    p.add_argument('--timezone', default='America/Detroit')
    return p


def main():
    def interrupted(*_): raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    args = parser().parse_args()
    try:
        result = scrape(args)
        print({'status': result['status'], **result['completion']})
        return 0
    except KeyboardInterrupt: return 130
    except Exception as error:
        print(classify(error, 'worker'))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
