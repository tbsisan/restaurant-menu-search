#!/usr/bin/env python3
"""Capture a contextual Dinevate ordering graph with shared browser/runtime code."""
import argparse
import copy
import os
from pathlib import Path
import signal
import uuid
import requests
from dinevate_contract import *
from dinevate_data import *
from dinevate_browser import DinevateBrowser
import dinevate_lifecycle as life
from dinevate_validation_control import ValidationControl
from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_capture_storage import atomic_json, atomic_write, load_checkpoint, capture_lock
from menu_capture_control import Pacing, run_capture
from menu_browser_interactions import InteractionError
from menu_observation_history import record_observation
from scrape_network_policy import require_capture_proxy


def classify(error, phase):
    code = getattr(error, 'code', None)
    d = {'kind': 'local_worker_error', 'reason': code, 'phase': phase,
         'outcome': 'failure', 'retryable': False, 'recovery_required': False,
         'error_type': type(error).__name__, 'injected': getattr(error, 'injected', False)}
    if isinstance(error, ProxyVerificationError):
        d['kind'] = 'proxy_verification_error'
    elif isinstance(error, requests.RequestException):
        status = error.response.status_code if error.response is not None else None
        d.update(kind='browser_transport_error', http_status=status,
                 retryable=phase.endswith('_get') and (status is None or status >= 500))
        if error.response is not None:
            try:
                d['browser_message'] = str(error.response.json().get('error', ''))[:250]
            except (ValueError, AttributeError):
                pass
        if status == 429:
            d.update(kind='browser_capacity_unavailable', retryable=False)
        if status == 409:
            recognized = ('Unknown or stale snapshot reference', 'Target is not visible and enabled',
                          'Click target moved', 'Click target became obscured', 'Typing target is not editable')
            d.update(kind='interaction_unverified' if d.get('browser_message', '').startswith(recognized)
                     else 'browser_configuration_error', retryable=False)
        if status in (502, 504) and phase == 'native_prepare' and d.get('browser_message', '').startswith('Browser operation'):
            d.update(kind='interaction_unverified', retryable=False)
    elif isinstance(error, InteractionError):
        d['kind'] = 'interaction_unverified'
    elif isinstance(error, KeyboardInterrupt):
        d['kind'] = 'interrupted'
    elif isinstance(error, DinevateError):
        d['kind'] = ('unsupported_source' if code.startswith('unsupported') or code == 'source_maintenance'
                     else 'fulfillment_unverified' if any(x in code for x in ('fulfillment', 'native_', 'context'))
                     else 'source_data_rejected')
    if code == 'source_http_error':
        status = getattr(error, 'http_status', None)
        retry = status is not None and (status >= 500 or status == 429)
        d.update(kind='source_transport_error' if retry else 'source_auth_error' if status in (401, 403)
                 else 'source_data_rejected', http_status=status, retryable=bool(phase.endswith('_get') and retry))
    return d


def scrape(args, client=None, *, browser_class=DinevateBrowser):
    require_supported(args.order_mode, pickup_at=args.pickup_at)
    fresh(now(), args.max_age_hours)
    if args.max_source_requests < 2 or args.max_request_attempts < 1:
        raise DinevateError('invalid_capture_limits')
    url = canonical_url(args.url)
    output = Path(args.output)
    rid = args.run_id or uuid.uuid4().hex
    if not re.fullmatch('[A-Za-z0-9_-]+', rid):
        raise DinevateError('invalid_run_id')
    store = life.Store(output, rid)
    validation = ValidationControl(args.validation_control)
    cp = Path(str(output) + '.checkpoint.json')
    report = {'schema_version': 1, 'platform': 'dinevate', 'source_url': url, 'order_mode': 'pickup',
              'run_id': rid, 'started_at': now(), 'status': 'running', 'complete': False}
    pacing = Pacing({'request': args.request_delay, 'retry': args.retry_delay})
    pacing.draw('request'); pacing.draw('retry')
    browser = tab = catalog = None
    phase = 'checkpoint'
    cleaned = False
    with capture_lock(str(output) + '.lock'):
        if (store.root / rid / 'attempt-report.json').exists():
            raise DinevateError('duplicate_run_id')
        work = load_checkpoint(cp, schema_version=1, fields={'source_url': str}) or {
            'schema_version': 1, 'platform': 'dinevate', 'source_url': url,
            'stages': [], 'attempt_history': [], 'receipt_history': []}
        if work.get('platform') != 'dinevate' or work['source_url'] != url:
            raise DinevateError('checkpoint_identity_mismatch')
        if work.get('last_attempt'):
            work['attempt_history'].append(work['last_attempt'])

        def persist():
            work['last_attempt'] = copy.deepcopy(report)
            atomic_json(cp, work)
            atomic_json(str(output) + '.attempts.json', report)
            atomic_json(store.root / rid / 'attempt-report.json', report)

        def stage(name, operation, retry=False):
            nonlocal phase
            phase = report['phase'] = name
            def attempt():
                try:
                    return {'value': operation(), 'diagnostic': {'outcome': 'success', 'retryable': False, 'recovery_required': False}}
                except (DinevateError, requests.RequestException, InteractionError, ProxyVerificationError) as e:
                    return {'error': e, 'diagnostic': classify(e, name)}
            def checkpoint(value, diagnostics):
                work['stages'].append({'run_id': rid, 'phase': name, 'attempts': diagnostics})
                persist()
            result = run_capture(attempt, lambda p: p['diagnostic'], checkpoint,
                                 max_attempts=args.max_request_attempts if retry else 1, pacing=pacing)
            if 'error' in result.value:
                raise result.value['error']
            return result.value['value']

        def cleanup():
            nonlocal cleaned
            if tab:
                client.close_tab(tab, strict=True)
            client.close_session(strict=True)
            cleaned = True

        def observe(cat, started, finished, label, complete, reference=None):
            warnings = [] if complete else ['incomplete_discovery']
            if cat and (cat.get('availability_only_items') or cat.get('availability_missing_items') or cat.get('availability_only_choices')):
                warnings.append('availability_metadata_gaps')
            return record_observation(str(output) + '.discovery-history.json',
                scope={'provider': 'dinevate', 'restaurant_id': browser.context['restaurant_id'],
                       'source_url': url, 'order_mode': 'pickup'},
                items=observation_items(cat) if cat else [],
                categories={c['id']: c['name'] for c in cat['categories']} if cat else {},
                started_at=started, finished_at=finished, timezone=browser.context['timezone'],
                context=browser.context, complete=complete, stop_reason=label,
                warnings=warnings,
                diagnostics={'run_id': rid, 'phase': label, 'acquisition': reference})

        persist()
        try:
            if client is None:
                client = CamoufoxRestClient(args.server, args.user)
                require_capture_proxy(client.proxy, 'Dinevate bulk capture')
                if os.environ.get('CAMOUFOX_PROXY_KIND', os.environ.get('CAMOFOX_PROXY_KIND')) not in ('static', 'datacenter'):
                    raise DinevateError('proxy_configuration_datacenter_required')
                h = requests.get(args.server.rstrip('/') + '/health', timeout=10).json()
                if h.get('backend') != 'official-camoufox' or h.get('headless') is not False:
                    raise DinevateError('headed_official_backend_required')
            if not client.proxy or not client.health():
                raise DinevateError('official_proxied_backend_required')
            tab = stage('browser_open', lambda: client.open_tab(url, 28.0198, -82.7428, 'America/New_York'))
            if not client.route_verified:
                raise DinevateError('proxy_egress_unverified')
            runtime = store.save('runtime', {'backend': 'official-camoufox', 'egress': client.egress_evidence, 'profile': args.user})
            browser = browser_class(client, tab, url, restaurant_id=args.expected_restaurant_id,
                pickup_at=args.pickup_at, pacing=pacing, save=store.save, max_requests=args.max_source_requests)
            stage('native_prepare', browser.prepare)
            native_before = browser.state()
            checked = None
            source_reused = False
            receipt_reused = False
            work['reuse_rejections'] = []
            previous_context = work.get('context')
            if previous_context and not args.force_refresh:
                try:
                    validate_context(previous_context)
                    if previous_context['source_url'] != url or args.expected_restaurant_id and previous_context['restaurant_id'] != args.expected_restaurant_id:
                        raise DinevateError('incompatible_reuse_identity')
                    browser.context = previous_context
                    if not native_accepted(native_before, previous_context):
                        raise DinevateError('fulfillment_unverified')
                    references = ([work['receipt']] if work.get('receipt') else []) + list(reversed(work.get('receipt_history', [])))
                    ordered = life.ordered_receipts(references)
                    for entry in ordered:
                        reference = entry['reference']
                        if entry['signature'] != ordered[0]['signature'] or entry['version'] != ordered[0]['version']:
                            work['reuse_rejections'].append({'kind': 'receipt', 'reason': 'superseded_bulk_snapshot', 'reference': reference})
                            continue
                        try:
                            checked = life.receipt(reference, previous_context, args.max_age_hours)
                            receipt = reference
                            receipt_reused = True
                            break
                        except (DinevateError, KeyError, TypeError) as error:
                            work['reuse_rejections'].append({'kind': 'receipt', 'reason': getattr(error, 'code', 'invalid_receipt'), 'reference': reference})
                    if checked is None and work.get('acquisition') and (not ordered or work['acquisition'] == ordered[0]['acquisition']):
                        try:
                            acquired = life.acquisition(work['acquisition'], previous_context, args.max_age_hours)
                            receipt = store.save('receipt', {'kind': 'dinevate_bulk_receipt', 'context': previous_context,
                                'interpretation_version': INTERPRETATION_VERSION,
                                'acquisition': work['acquisition'], 'normalized_signature': digest(acquired['catalog']),
                                'max_age_hours': min(args.max_age_hours, acquired['max_age_hours'])})
                            checked = life.receipt(receipt, previous_context, args.max_age_hours)
                        except (DinevateError, KeyError, TypeError) as error:
                            work['reuse_rejections'].append({'kind': 'acquisition', 'reason': getattr(error, 'code', 'invalid_acquisition')})
                    if checked is not None:
                        catalog = checked['catalog']
                        context = browser.bind_catalog(catalog)
                        life.verify_restaurant_metadata(catalog, native_before['restaurant'])
                        life.verify_restaurant_metadata(catalog, browser.state()['restaurant'])
                        before = store.save('before-reuse', browser.proof(native_before))
                        after = store.save('after-reuse', browser.proof())
                        source_reused = True
                        if work.get('receipt') != receipt:
                            if work.get('receipt'): work['receipt_history'].append(work['receipt'])
                            work['receipt'] = receipt
                        work['acquisition'] = life.read(receipt)['acquisition']
                        report.update(progress=life.progress(catalog), source_reused=True, receipt_reused=receipt_reused)
                        persist()
                except (DinevateError, KeyError, TypeError) as error:
                    work['reuse_rejections'].append({'kind': 'context', 'reason': getattr(error, 'code', 'invalid_context')})
                    checked = None
            if checked is None:
                source_reused = receipt_reused = False
                def get(kind):
                    validation.before_source(kind)
                    packet = browser.get(kind)
                    if kind == 'catalog':
                        packet = validation.response(packet, browser.last_reference, store.save)
                    return packet
                document = stage('catalog_get', lambda: get('catalog'), True)
                document_ref = browser.last_reference
                work['pending_document'] = document_ref
                persist()
                def decode():
                    try:
                        return document_graph(document['body'], url)
                    except DinevateError as error:
                        error.injected = document.get('validation_injected', False)
                        raise
                graph = stage('reference_resolution', decode)
                catalog = stage('catalog_validation', lambda: parse_catalog(graph, url, args.expected_restaurant_id))
                context = browser.bind_catalog(catalog)
                work['context'] = context
                before = store.save('before-acquisition', browser.proof(native_before))
                if life.read(before)['accepted'] is not True:
                    raise DinevateError('fulfillment_unverified')
                availability = stage('availability_get', lambda: get('availability'), True)
                availability_ref = browser.last_reference
                after = store.save('after-acquisition', browser.proof())
                verify_fulfillment(context, life.read(before), life.read(after),
                                   started_at=document['started_at'], finished_at=availability['finished_at'])
                catalog = stage('availability_reconciliation', lambda: reconcile(catalog, strict_json(availability['body'])))
                acq = store.save('acquisition', {'kind': 'dinevate_bulk_acquisition', 'context': context,
                    'document': document_ref, 'availability': availability_ref, 'before': before, 'after': after,
                    'runtime': runtime, 'max_age_hours': args.max_age_hours})
                work['acquisition'] = acq
                persist()
                observe(catalog, document['started_at'], availability['finished_at'], 'initial', True, acq)
                receipt = store.save('receipt', {'kind': 'dinevate_bulk_receipt', 'context': context,
                    'interpretation_version': INTERPRETATION_VERSION,
                    'acquisition': acq, 'normalized_signature': digest(catalog), 'max_age_hours': args.max_age_hours})
                checked = stage('receipt_validation', lambda: life.receipt(receipt, context, args.max_age_hours))
                if work.get('receipt'):
                    work['receipt_history'].append(work['receipt'])
                work['receipt'] = receipt
                report['progress'] = life.progress(catalog)
                persist()
            validation.after_receipt(receipt)
            final = store.save('final-native', browser.proof())
            verify_fulfillment(context, life.read(after), life.read(final), started_at=life.read(after)['observed_at'], finished_at=life.read(final)['observed_at'])
            if not source_reused:
                observe(catalog, document['started_at'], availability['finished_at'], 'final', True, acq)
            atomic_write(store.root / rid / 'native-final.png', client.screenshot(tab))
            stage('cleanup', cleanup)
            p = life.progress(catalog)
            cap = {'schema_version': 1, 'platform': 'dinevate', 'source_url': url, 'order_mode': 'pickup',
                'context': context, 'run': {'run_id': rid, 'started_at': report['started_at'], 'finished_at': now(),
                'backend': 'official-camoufox', 'proxy_verified': True, 'cleanup_verified': True},
                'evidence': {'runtime': runtime, 'before': before, 'after': final}, 'receipt': receipt,
                'completion': p, 'complete': p['served_menu_complete'], 'status': 'complete' if p['served_menu_complete'] else 'partial',
                'max_age_hours': args.max_age_hours, 'new_successful': 0 if receipt_reused else len(checked['supported_ids']),
                'source_reused': source_reused, 'receipt_reused': receipt_reused, **catalog}
            stage('publication_validation', lambda: life.validate_publication(cap, args.max_age_hours))
            atomic_json(output, cap)
            publication = store.save('publication', cap)
            report.update(status=cap['status'], complete=cap['complete'], capture=publication, progress=p,
                          source_requests=browser.requests, finished_at=now(), cleanup_verified=True)
            persist()
            return cap
        except BaseException as error:
            report.update(status='interrupted' if isinstance(error, KeyboardInterrupt) else 'failed', complete=False,
                          diagnostic=classify(error, phase), finished_at=now(), source_requests=browser.requests if browser else 0)
            if browser and tab:
                try:
                    store.save('failure-native', browser.state())
                    atomic_write(store.root / rid / 'failure-native.png', client.screenshot(tab))
                except Exception:
                    pass
            if browser and browser.context:
                try:
                    observe(catalog, report['started_at'], now(), 'incomplete', False, work.get('acquisition'))
                except Exception as history_error:
                    report['history_error_type'] = type(history_error).__name__
            raise
        finally:
            if not cleaned and client is not None:
                try:
                    cleanup()
                except Exception as error:
                    report['cleanup_error_type'] = type(error).__name__
            report['cleanup_verified'] = cleaned
            persist()


def parser():
    p = argparse.ArgumentParser(__doc__)
    p.add_argument('url'); p.add_argument('output', type=Path); p.add_argument('--user', required=True)
    p.add_argument('--expected-restaurant-id', type=identifier); p.add_argument('--run-id')
    p.add_argument('--order-mode', default='pickup'); p.add_argument('--pickup-at')
    p.add_argument('--server', default='http://localhost:9377'); p.add_argument('--validation-control', type=Path)
    p.add_argument('--max-age-hours', type=float, default=24); p.add_argument('--max-source-requests', type=int, default=8)
    p.add_argument('--max-request-attempts', type=int, default=2)
    p.add_argument('--request-delay', type=float, nargs=2, default=(1, 2)); p.add_argument('--retry-delay', type=float, nargs=2, default=(3, 6))
    p.add_argument('--force-refresh', action='store_true')
    return p


def main():
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        cap = scrape(parser().parse_args())
        print(json.dumps({'status': cap['status'], 'completion': cap['completion']}))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(json.dumps({'error': getattr(error, 'code', type(error).__name__)}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
