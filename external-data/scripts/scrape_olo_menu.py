#!/usr/bin/env python3
"""Bounded Olo Serve Pickup/ASAP worker."""
import argparse
import json
import math
import os
from pathlib import Path
import re
import signal
import uuid

import requests

from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, atomic_write, capture_lock, load_checkpoint
from menu_observation_history import record_observation
from olo_browser import DEFAULT_HOST, DEFAULT_VENDOR, OloBrowser, canonical_url, utc_now
from olo_data import OloError, identifier, signature
import olo_lifecycle as life
from olo_validation_control import ValidationControl
from scrape_network_policy import require_capture_proxy


def classify(error, phase):
    kind = 'local_worker_error'
    retryable = False
    status = None
    if isinstance(error, KeyboardInterrupt):
        kind = 'interrupted'
    elif isinstance(error, ProxyVerificationError):
        kind = 'proxy_verification_error'
    elif isinstance(error, requests.RequestException):
        status = error.response.status_code if error.response is not None else None
        if status == 429:
            kind = 'browser_capacity_unavailable'
        elif phase in ('detail', 'close_detail'):
            kind = 'interaction_unverified'
        elif status == 409:
            kind = 'browser_configuration_error'
        else:
            kind = 'browser_transport_error'
            retryable = phase in ('initial_inventory', 'final_inventory') and (status is None or status >= 500)
    elif isinstance(error, InteractionError):
        kind = 'interaction_unverified'
    elif isinstance(error, (OloError, KeyError, TypeError, ValueError)):
        reason = str(error)
        if reason == 'source_access_rejected':
            kind = 'source_auth_error'
        elif reason.startswith('native_'):
            kind = 'fulfillment_unverified'
        elif reason == 'owned_profile_busy':
            kind = 'browser_capacity_unavailable'
        elif reason in ('datacenter_proxy_required', 'headed_official_backend_required', 'official_proxied_backend_required'):
            kind = 'browser_configuration_error'
        elif reason == 'proxy_egress_unverified':
            kind = 'proxy_verification_error'
        else:
            kind = 'source_data_rejected'
    return {'kind': kind, 'reason': str(error)[:180] if isinstance(error, (OloError, InteractionError)) else type(error).__name__,
            'validation_injected': getattr(error, 'validation_injected', False),
            'phase': phase, 'retryable': retryable, 'recovery_required': False, 'outcome': 'failure', 'http_status': status}


def append_observation(output, context, catalog, started, reason, run_id):
    categories = catalog['categories'] if catalog else []
    members = {}
    for category in categories:
        for pid in category['item_ids']:
            members.setdefault(pid, []).append(category['id'])
    items = [{'item_id': p['id'], 'category_ids': members[p['id']],
              'fields': {'name': p['name'], 'price_cents': p['price_cents'], 'disabled': p['disabled'],
                         'handoff_unavailable': context['handoff_mode'] in p['unavailable_handoff_modes']}}
             for p in catalog['items']] if catalog else []
    return record_observation(
        Path(str(output) + '.discovery-history.json'),
        scope={'provider': 'olo', 'restaurant_id': context['vendor_id'], 'source_url': context['source_url'], 'order_mode': 'pickup'},
        items=items, categories={c['id']: c['name'] for c in categories},
        started_at=started, finished_at=utc_now(), timezone=catalog['vendor']['timeZoneId'] if catalog else 'UTC',
        context=context, complete=bool(catalog) and reason != 'incomplete', stop_reason=reason,
        warnings=['incomplete_discovery'] if reason == 'incomplete' else [], diagnostics={'run_id': run_id})


def scrape(args, *, client=None, browser_class=OloBrowser):
    if args.order_mode != 'pickup' or args.pickup_at not in (None, 'asap'):
        raise OloError('unsupported_fulfillment')
    if not life.fresh(utc_now(), args.max_age_hours) or args.max_attempts < 1 or args.detail_limit < 1:
        raise OloError('invalid_capture_limits')
    requested = args.item_ids or ([args.item_id] if args.item_id else [])
    if not requested and args.per_category is None and args.mean_per_category is None:
        raise OloError('explicit_sampling_required')
    if (args.per_category is not None and args.per_category < 1
            or args.mean_per_category is not None and (not math.isfinite(args.mean_per_category) or args.mean_per_category <= 0)):
        raise OloError('invalid_sampling_limit')
    url = canonical_url(args.url, args.allowed_host)
    vendor_id = identifier(args.vendor_id)
    output = Path(args.output)
    run_id = args.run_id or uuid.uuid4().hex
    if not re.fullmatch(r'[A-Za-z0-9_-]+', run_id):
        raise OloError('invalid_run_id')
    validation = ValidationControl(args.validation_control)
    store = life.Evidence(output, run_id)
    attempt_path = Path(str(output) + '.attempts.json')
    checkpoint_path = Path(str(output) + '.checkpoint.json')
    pacing = Pacing({'retry': args.retry_delay})
    pacing.draw('retry')
    report = {'schema_version': 1, 'platform': 'olo', 'source_url': url, 'order_mode': 'pickup',
              'run_id': run_id, 'started_at': utc_now(), 'status': 'running', 'stages': {}}
    cleaned = False
    owns_session = False
    phase = 'checkpoint'
    tab = browser = catalog = None

    with capture_lock(str(output) + '.lock'):
        if (store.run / 'attempt.json').exists():
            raise OloError('duplicate_run_id')
        work = load_checkpoint(checkpoint_path, schema_version=1, fields={'entries': dict, 'source_url': str})
        if work is None:
            work = {'schema_version': 1, 'platform': 'olo', 'source_url': url, 'vendor_id': vendor_id, 'entries': {}}
        if work['platform'] != 'olo' or work['source_url'] != url or work['vendor_id'] != vendor_id:
            raise OloError('checkpoint_identity_mismatch')

        def persist():
            atomic_json(checkpoint_path, work)
            atomic_json(attempt_path, report)
            store.save('attempt', report)

        def stage(name, operation, *, retry=False):
            nonlocal phase
            phase = name

            def attempt():
                try:
                    return {'value': operation(), 'diagnostic': {'outcome': 'success'}}
                except (ValueError, KeyError, TypeError, requests.RequestException, ProxyVerificationError, InteractionError) as exc:
                    return {'error': exc, 'diagnostic': classify(exc, name)}

            def checkpoint(_, diagnostics):
                report['stages'][name] = diagnostics
                persist()

            result = run_capture(attempt, lambda row: row['diagnostic'], checkpoint,
                                 max_attempts=args.max_attempts if retry else 1, pacing=pacing)
            if 'error' in result.value:
                raise result.value['error']
            return result.value['value']

        def cleanup():
            nonlocal cleaned
            client.close_session(strict=True)
            if client.current_tab() is not None:
                raise InteractionError('Owned Olo session still has a tab')
            cleaned = True

        persist()
        try:
            if client is None:
                client = CamoufoxRestClient(args.server, args.user)
                require_capture_proxy(client.proxy, 'Olo capture')
                if os.environ.get('CAMOUFOX_PROXY_KIND', os.environ.get('CAMOFOX_PROXY_KIND')) not in ('datacenter', 'static'):
                    raise OloError('datacenter_proxy_required')
                response = requests.get(args.server.rstrip('/') + '/health', timeout=10)
                response.raise_for_status()
                health = response.json()
                if health.get('backend') != 'official-camoufox' or health.get('headless') is not False:
                    raise OloError('headed_official_backend_required')
            if not client.proxy or not client.health():
                raise OloError('official_proxied_backend_required')
            if client.current_tab() is not None:
                raise OloError('owned_profile_busy')
            owns_session = True
            tab = stage('browser_open', lambda: client.open_tab(url, 42.2, -83.2, 'America/Detroit'))
            if not client.route_verified:
                raise OloError('proxy_egress_unverified')
            runtime = store.save('runtime', {'backend': 'official-camoufox', 'egress': client.egress_evidence})
            browser = browser_class(client, tab, url, vendor_id)
            context = browser.context
            def initial_inventory():
                validation.before_initial_inventory()
                return browser.inventory()

            catalog, packet, native = stage('initial_inventory', initial_inventory, retry=True)
            initial = store.save('catalog-initial', life.capture_packet(store, native, [packet]))
            work.update(context=context, inventory=initial)
            append_observation(output, context, catalog, report['started_at'], 'initial', run_id)
            by_id = {p['id']: p for p in catalog['items']}
            results, rejected = life.scan_receipts(work, catalog, args.max_age_hours)
            report['reuse_rejections'] = rejected
            baseline = set(results)
            selection = life.choose_batch(work, catalog, results, requested=requested,
                                          per_category=args.per_category, mean=args.mean_per_category,
                                          seed=args.sample_seed, run_id=run_id)
            selected, deferred = selection['selected_keys'], selection['deferred_keys']
            report['completion'] = life.progress(catalog, selected, results, deferred)
            persist()
            for pid in selection['pending_keys'][:args.detail_limit]:
                detail, detail_packets, detail_native = stage('detail', lambda: browser.detail(by_id[pid]))
                captured = life.capture_packet(store, detail_native, detail_packets)
                evidence = store.save('detail-' + pid, captured)
                ref = store.save('receipt-' + pid, {
                    'context': context, 'product_id': pid, 'product_signature': signature(by_id[pid]),
                    'acquired_at': life.packet_time(captured).isoformat(), 'max_age_hours': args.max_age_hours,
                    'inventory': initial, 'runtime': runtime, 'evidence': evidence, 'detail_signature': signature(detail),
                })
                results[pid] = life.receipt(ref, catalog, context, args.max_age_hours)
                work['entries'][pid] = ref
                report['completion'] = life.progress(catalog, selected, results, deferred)
                persist()
                validation.after_receipt(pid, ref)
                stage('close_detail', browser.close_detail)
            final_catalog, packet, native = stage('final_inventory', browser.inventory, retry=True)
            final = store.save('catalog-final', life.capture_packet(store, native, [packet]))
            if final_catalog['inventory_signature'] != catalog['inventory_signature']:
                raise OloError('inventory_drift')
            append_observation(output, context, final_catalog, report['started_at'], 'final', run_id)
            stage('cleanup', cleanup)
            completion = life.progress(catalog, selected, results, deferred)
            value = {'schema_version': 1, 'platform': 'olo', 'source_url': url, 'order_mode': 'pickup', 'context': context,
                     'run': {'run_id': run_id, 'started_at': report['started_at'], 'cleanup_verified': cleaned},
                     'evidence': {'initial': initial, 'final': final, 'runtime': runtime}, 'selection': selection,
                     'receipts': {pid: work['entries'][pid] for pid in results}, 'completion': completion, 'complete': completion['served_menu_complete'],
                     'status': 'complete' if completion['served_menu_complete'] else 'partial',
                     'new_successful': len(set(results) - baseline), 'max_age_hours': args.max_age_hours, **life.projection(catalog, results)}
            stage('publication_validation', lambda: life.validate_publication(value))
            atomic_json(output, value)
            report.update(status=value['status'], capture=store.save('publication', value), completion=completion)
            return value
        except BaseException as error:
            report.update(status='interrupted' if isinstance(error, KeyboardInterrupt) else 'failed', diagnostic=classify(error, phase))
            if browser is not None:
                try:
                    append_observation(output, browser.context, catalog, report['started_at'], 'incomplete', run_id)
                except (ValueError, OSError) as history_error:
                    report['history_error'] = type(history_error).__name__
                if not cleaned:
                    try:
                        store.save('failure-native', getattr(browser, 'last_native', {}))
                        atomic_write(store.run / 'failure-native.png', client.screenshot(tab))
                    except Exception:
                        pass
            raise
        finally:
            if not cleaned and owns_session:
                try:
                    cleanup()
                except Exception as error:
                    report['cleanup_error'] = type(error).__name__
            report.update(finished_at=utc_now(), cleanup_verified=cleaned)
            persist()


def parser():
    p = argparse.ArgumentParser(__doc__)
    p.add_argument('url')
    p.add_argument('output', type=Path)
    p.add_argument('--user', required=True)
    p.add_argument('--server', default='http://localhost:9377')
    p.add_argument('--vendor-id', default=DEFAULT_VENDOR)
    p.add_argument('--allowed-host', default=DEFAULT_HOST)
    selection = p.add_mutually_exclusive_group(required=True)
    selection.add_argument('--item-id', type=identifier)
    selection.add_argument('--item-ids', nargs='+', type=identifier)
    selection.add_argument('--per-category', type=int)
    selection.add_argument('--mean-per-category', type=float)
    p.add_argument('--sample-seed', type=int)
    p.add_argument('--detail-limit', type=int, default=1)
    p.add_argument('--order-mode', default='pickup')
    p.add_argument('--pickup-at')
    p.add_argument('--run-id')
    p.add_argument('--validation-control', type=Path)
    p.add_argument('--max-age-hours', type=float, default=24)
    p.add_argument('--max-attempts', type=int, default=2)
    p.add_argument('--retry-delay', type=float, nargs=2, default=(3, 6))
    return p


def main():
    def stop(*_):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, stop)
    try:
        capture = scrape(parser().parse_args())
        print(json.dumps({'status': capture['status'], 'completion': capture['completion']}))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(json.dumps({'error': str(error) if isinstance(error, OloError) else type(error).__name__}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
