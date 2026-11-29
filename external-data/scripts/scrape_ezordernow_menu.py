#!/usr/bin/env python3
"""Bounded EzOrderNow bulk worker using shared runtime, history and recovery."""
import argparse
import copy
import json
import os
from pathlib import Path
import re
import signal
import uuid
import requests
from ezordernow_contract import *
from ezordernow_data import parse_catalog, completion, observation_items
from ezordernow_browser import EzOrderNowBrowser
from ezordernow_validation_control import ValidationControl
import ezordernow_lifecycle as life
from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_capture_storage import atomic_json, atomic_write, capture_lock, load_checkpoint
from menu_capture_control import Pacing, run_capture
from menu_browser_interactions import InteractionError
from menu_observation_history import record_observation
from scrape_network_policy import require_capture_proxy


def classify(error, phase):
    code = getattr(error, 'code', None)
    d = {'kind': 'local_worker_error', 'reason': code, 'phase': phase, 'outcome': 'failure',
        'retryable': False, 'recovery_required': False, 'error_type': type(error).__name__,
        'injected': getattr(error, 'injected', False)}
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
        elif status == 409:
            prefixes = ('Unknown or stale snapshot reference', 'Target is not visible and enabled',
                'Click target moved', 'Click target became obscured', 'Typing target is not editable')
            d.update(kind='interaction_unverified' if d.get('browser_message', '').startswith(prefixes)
                else 'browser_configuration_error', retryable=False)
    elif isinstance(error, KeyboardInterrupt):
        d['kind'] = 'interrupted'
    elif isinstance(error, InteractionError):
        d['kind'] = 'interaction_unverified'
    elif isinstance(error, EzOrderNowError):
        d['kind'] = ('unsupported_source' if code.startswith('unsupported') else
            'fulfillment_unverified' if any(s in code for s in ('fulfillment', 'native_', 'context')) else 'source_data_rejected')
    if code == 'source_http_error':
        status = getattr(error, 'http_status', None)
        retry = bool(status and (status >= 500 or status == 429))
        d.update(kind='source_transport_error' if retry else 'source_auth_error' if status in (401, 403)
            else 'source_data_rejected', http_status=status, retryable=retry and phase.endswith('_get'))
    return d


def scrape(args, client=None, *, browser_class=EzOrderNowBrowser):
    require_supported(args.order_mode, pickup_at=args.pickup_at)
    fresh(now(), args.max_age_hours)
    if args.max_source_requests < 1 or args.max_request_attempts < 1:
        raise EzOrderNowError('invalid_capture_limits')
    output, url = Path(args.output), canonical_url(args.url)
    rid = args.run_id or uuid.uuid4().hex
    if not re.fullmatch('[A-Za-z0-9_-]+', rid):
        raise EzOrderNowError('invalid_run_id')
    store = life.Store(output, rid)
    validation = ValidationControl(args.validation_control)
    pacing = Pacing({'request': args.request_delay, 'retry': args.retry_delay})
    pacing.draw('request'); pacing.draw('retry')
    checkpoint = Path(str(output) + '.checkpoint.json')
    report = {'schema_version': 1, 'platform': 'ezordernow', 'source_url': url,
        'order_mode': 'pickup', 'run_id': rid, 'started_at': now(), 'status': 'running', 'complete': False}
    browser = tab = catalog = None
    cleaned = False
    phase = 'checkpoint'
    with capture_lock(str(output) + '.lock'):
        if (store.root / rid / 'attempt-report.json').exists():
            raise EzOrderNowError('duplicate_run_id')
        work = load_checkpoint(checkpoint, schema_version=1, fields={'source_url': str, 'history': list}) or {
            'schema_version': 1, 'platform': 'ezordernow', 'source_url': url, 'history': [], 'attempt_history': [], 'stages': []}
        if work['source_url'] != url or work.get('platform') != 'ezordernow':
            raise EzOrderNowError('checkpoint_identity_mismatch')
        if work.get('last_attempt'):
            work['attempt_history'].append(work['last_attempt'])

        def persist():
            work['last_attempt'] = copy.deepcopy(report)
            atomic_json(checkpoint, work)
            atomic_json(str(output) + '.attempts.json', report)
            atomic_json(store.root / rid / 'attempt-report.json', report)

        def stage(name, action, retry=False):
            nonlocal phase
            phase = name
            report['phase'] = name
            def attempt():
                try:
                    return {'value': action(), 'diagnostic': {'outcome': 'success', 'retryable': False, 'recovery_required': False}}
                except (EzOrderNowError, requests.RequestException, InteractionError) as e:
                    return {'error': e, 'diagnostic': classify(e, name)}
            def save(value, diagnostics):
                work['stages'].append({'run_id': rid, 'phase': name, 'attempts': diagnostics})
                persist()
            result = run_capture(attempt, lambda v: v['diagnostic'], save,
                max_attempts=args.max_request_attempts if retry else 1, pacing=pacing)
            if result.value.get('error'):
                raise result.value['error']
            return result.value['value']

        def cleanup():
            nonlocal cleaned
            if browser:
                browser.close_owned_dialog()
            if tab:
                client.close_tab(tab, strict=True)
            client.close_session(strict=True)
            cleaned = True

        def observe(label, start, end, complete=False, native=None):
            if browser and browser.context and catalog:
                record_observation(str(output) + '.discovery-history.json',
                    scope={'provider': 'ezordernow', 'restaurant_id': browser.context['restaurant_id'],
                        'source_url': url, 'order_mode': 'pickup'}, items=observation_items(catalog),
                    categories={c['id']: c['name'] for c in catalog['categories']},
                    started_at=start, finished_at=end, timezone=browser.context['timezone'],
                    context={'source_schema': SCHEMA, 'schedule': browser.context['schedule'], 'surface': 'native_pickup_current_menu'},
                    complete=complete, stop_reason=label, warnings=catalog['warnings'],
                    diagnostics={'run_id': rid, 'source_acquired_at': work.get('acquired_at'),
                        'observed_availability': browser.availability(native) if native else None})

        try:
            persist()
            if client is None:
                client = CamoufoxRestClient(args.server, args.user)
                require_capture_proxy(client.proxy, 'EzOrderNow bulk worker')
                if os.environ.get('CAMOUFOX_PROXY_KIND', os.environ.get('CAMOFOX_PROXY_KIND')) not in ('static', 'datacenter'):
                    raise EzOrderNowError('datacenter_proxy_required')
                h = requests.get(args.server.rstrip('/') + '/health', timeout=10).json()
                if h.get('backend') != 'official-camoufox' or h.get('headless') is not False:
                    raise EzOrderNowError('official_headed_backend_required')
            if not client.proxy or not client.health():
                raise EzOrderNowError('official_proxied_backend_required')
            tab = stage('browser_open', lambda: client.open_tab(url, 42.28, -83.2, 'America/Detroit'))
            if not client.route_verified:
                raise EzOrderNowError('proxy_egress_unverified')
            runtime = store.save('runtime', {'backend': 'official-camoufox', 'profile': args.user, 'egress': client.egress_evidence})
            browser = browser_class(client, tab, url, restaurant_id=args.expected_restaurant_id,
                merchant_id=args.expected_merchant_id, pickup_at=args.pickup_at, pacing=pacing,
                save=store.save, max_requests=args.max_source_requests)
            stage('native_prepare', browser.prepare)
            context = browser.context
            if work.get('context') and work['context'] != context:
                raise EzOrderNowError('checkpoint_context_mismatch')
            work['context'] = context
            before = store.save('before-acquisition', browser.observation())
            if not life.read(before)['accepted']:
                raise EzOrderNowError('fulfillment_unverified')
            checked, rejected = life.scan(work, context, args.max_age_hours)
            work['reuse_rejections'] = rejected
            reused = bool(checked and not args.force_fresh)
            if reused:
                catalog, rec_ref = checked['catalog'], checked['reference']
                if not browser.cards_match(life.read(before)['native'], catalog):
                    reused = False
            acquisition_reused = False
            if not reused:
                acquisition = None
                if not args.force_fresh and work.get('acquisition'):
                    try:
                        candidate = life.acquisition(work['acquisition'], context, args.max_age_hours)
                        if browser.cards_match(life.read(before)['native'], candidate['catalog']):
                            acquisition = work['acquisition']
                            catalog = candidate['catalog']
                            acquisition_reused = True
                    except (ValueError, KeyError, TypeError) as e:
                        work.setdefault('acquisition_rejections', []).append({'reason': getattr(e, 'code', 'invalid_acquisition')})
                if acquisition is None:
                    def get():
                        validation.before()
                        return browser.get()
                    packet = stage('catalog_get', get, True)
                    source_ref = browser.last_reference
                    after = store.save('after-acquisition', browser.observation())
                    acquisition = {'context': context, 'response': source_ref, 'before': before,
                        'after': after, 'runtime': runtime, 'max_age_hours': args.max_age_hours}
                    work['acquisition'] = acquisition
                    work['source_reference'] = source_ref
                    persist()  # Durable source/context before parsing or publication.
                    packet = validation.response(packet, source_ref, store.save)
                    def parse_bulk():
                        try:
                            return parse_catalog(response_json(packet, context['restaurant_id']),
                                url, context['restaurant_id'], context['merchant_id'])
                        except EzOrderNowError as error:
                            error.injected = packet.get('validation_injected', False)
                            raise
                    catalog = stage('bulk_parse', parse_bulk)
                stage('acquisition_validation', lambda: life.acquisition(acquisition, context, args.max_age_hours))
                if not browser.cards_match(life.read(before)['native'], catalog):
                    raise EzOrderNowError('native_catalog_evidence_mismatch')
                rec_ref = store.save('bulk-receipt', {'kind': 'ezordernow_bulk', 'parser': PARSER,
                    'normalized_signature': digest(catalog), **acquisition})
                checked = stage('receipt_validation', lambda: life.receipt(rec_ref, context, args.max_age_hours))
                if work.get('receipt'):
                    work['history'].append(work['receipt'])
                work['receipt'] = rec_ref
            work['acquired_at'] = checked['acquired_at']
            report['progress'] = completion(catalog)
            persist()
            validation.after(rec_ref)
            observe('initial', life.read(before)['observed_at'], now(), not catalog['warnings'], life.read(before)['native'])
            final = store.save('final-native', browser.observation())
            if not life.read(final)['accepted'] or not browser.cards_match(life.read(final)['native'], catalog):
                raise EzOrderNowError('native_final_context_unverified')
            observe('final', life.read(final)['observed_at'], life.read(final)['observed_at'], not catalog['warnings'], life.read(final)['native'])
            atomic_write(store.root / rid / 'native-final.png', client.screenshot(tab))
            stage('cleanup', cleanup)
            progress = completion(catalog)
            if progress['pending_products']:
                raise EzOrderNowError('unsupported_option_rules')
            cap = {'schema_version': 1, 'platform': 'ezordernow', 'source_url': url, 'order_mode': 'pickup',
                'context': context, 'receipt': rec_ref, 'run': {'run_id': rid, 'started_at': report['started_at'],
                    'finished_at': now(), 'backend': 'official-camoufox', 'proxy_verified': True, 'cleanup_verified': True},
                'evidence': {'before': before, 'after': final, 'runtime': runtime},
                'completion': progress, 'complete': progress['served_menu_complete'],
                'status': 'complete' if progress['served_menu_complete'] else 'partial',
                'max_age_hours': args.max_age_hours, 'new_successful': 0 if reused else progress['successful'],
                'bulk_reused': reused, 'acquisition_reused': acquisition_reused,
                'observed_availability': browser.availability(life.read(final)['native']), **life.projection(catalog)}
            stage('publication_validation', lambda: life.validate_publication(cap))
            atomic_json(output, cap)
            capture_ref = store.save('publication', cap)
            report.update(status=cap['status'], complete=cap['complete'], capture=capture_ref,
                progress=progress, source_requests=browser.requests, cleanup_verified=True, finished_at=now())
            persist()
            return cap
        except BaseException as e:
            report.update(status='interrupted' if isinstance(e, KeyboardInterrupt) else 'failed', complete=False,
                diagnostic=classify(e, phase), source_requests=browser.requests if browser else 0, finished_at=now())
            if browser and tab and not cleaned:
                try:
                    store.save('failure-native', browser.state())
                    atomic_write(store.root / rid / 'failure-native.png', client.screenshot(tab))
                except Exception:
                    pass
            if catalog:
                try:
                    observe('incomplete', report['started_at'], now(), False)
                except Exception as history_error:
                    report['history_error_type'] = type(history_error).__name__
            raise
        finally:
            if not cleaned and client is not None:
                try:
                    cleanup()
                except Exception as e:
                    report['cleanup_error_type'] = type(e).__name__
            report['cleanup_verified'] = cleaned
            persist()


def parser():
    p = argparse.ArgumentParser(__doc__)
    p.add_argument('url'); p.add_argument('output', type=Path); p.add_argument('--user', required=True)
    p.add_argument('--run-id'); p.add_argument('--expected-restaurant-id', type=identifier)
    p.add_argument('--expected-merchant-id', type=identifier); p.add_argument('--order-mode', default='pickup')
    p.add_argument('--pickup-at'); p.add_argument('--server', default='http://localhost:9377')
    p.add_argument('--max-age-hours', type=float, default=24)
    p.add_argument('--max-source-requests', type=int, default=4); p.add_argument('--max-request-attempts', type=int, default=2)
    p.add_argument('--request-delay', type=float, nargs=2, default=(1, 2)); p.add_argument('--retry-delay', type=float, nargs=2, default=(3, 6))
    p.add_argument('--force-fresh', action='store_true'); p.add_argument('--validation-control', type=Path)
    return p


def main():
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        cap = scrape(parser().parse_args())
        print(json.dumps({'status': cap['status'], 'completion': cap['completion']}))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        print(json.dumps({'error': getattr(e, 'code', type(e).__name__)}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
