#!/usr/bin/env python3
"""Capture an observed KwickMenu merchant's bulk pickup graph."""
import argparse
import os
from pathlib import Path
import re
import signal
from urllib.parse import urlsplit
import uuid

import requests

from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from kwickpos_browser import KwickBrowser, graph_maps, graph_signature
from kwickpos_capture import (compatible_receipt, completion, context_for, evidence, now,
                             save_graph, validate_age, verify_window)
from kwickpos_data import INTERPRETATION_VERSION, KwickError, SCHEMA, canonical_url, parse_catalog
from kwickpos_validation import Validation
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, atomic_write, capture_lock, load_checkpoint
from menu_observation_history import record_observation
from scrape_network_policy import require_capture_proxy


def classify(error, phase):
    reason = getattr(error, 'code', type(error).__name__)
    status = None
    retry = False
    if isinstance(error, KeyboardInterrupt):
        kind = 'interrupted'
    elif isinstance(error, ProxyVerificationError):
        kind = 'proxy_verification_error'
    elif isinstance(error, InteractionError):
        kind = 'interaction_unverified'
    elif isinstance(error, requests.RequestException):
        status = error.response.status_code if error.response is not None else None
        if phase == 'native_prepare':
            kind = 'interaction_unverified'
        elif status == 429:
            kind = 'browser_capacity_unavailable'
        else:
            kind = 'browser_transport_error'
            retry = phase == 'source_graph' and (status is None or status >= 500)
    elif isinstance(error, (KeyError, TypeError, ValueError)):
        kind = 'source_data_rejected'
    else:
        kind = 'local_worker_error'
    return {'kind': kind, 'reason': reason, 'phase': phase, 'outcome': 'failure',
            'retryable': retry, 'recovery_required': False, 'http_status': status,
            'validation_injected': getattr(error, 'validation_injected', False)}


def observations(catalog):
    if catalog is None:
        return [], {}
    categories = {category['id']: category['name'] for category in catalog['categories']
                  if category['name'].strip()}
    rows = [
        {'item_id': item['id'], 'category_ids': [key for key in item['category_ids'] if key in categories],
         'fields': {'name': item['name'], 'price_cents': item['price_cents'],
                    'enabled': item['online'],
                    'sold_out': True if item.get('observed_inventory_count') == 0 else item['sold_out']}}
        for item in catalog['items'] if item['online'] and item['live'] is not False
    ]
    return rows, categories


def capture(args, client=None):
    validate_age(args.max_age_hours)
    url = canonical_url(args.url)
    validation = Validation(getattr(args, 'validation_control', None))
    rid = args.run_id or uuid.uuid4().hex
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', rid):
        raise KwickError('invalid_run_id')
    output = Path(args.output)
    root = output.parent / (output.stem + '-raw')
    run = root / rid
    attempt_file = Path(str(output) + '.attempts.json')
    checkpoint_file = Path(str(output) + '.checkpoint.json')
    context = context_for(url, args.merchant, args.address)
    report = {'schema_version': 1, 'platform': 'kwickpos', 'run_id': rid, 'source_url': url,
              'order_mode': 'pickup', 'started_at': now(), 'status': 'running'}
    tab = catalog = None
    phase = 'bootstrap'
    cleaned = False

    with capture_lock(str(output) + '.lock'):
        work = load_checkpoint(checkpoint_file, schema_version=1) or {
            'schema_version': 1, 'context': context, 'stages': []}
        if work['context'] != context or (run / 'attempt-report.json').exists():
            raise KwickError('incompatible_checkpoint')

        def persist():
            atomic_json(attempt_file, report)
            atomic_json(run / 'attempt-report.json', report)
            atomic_json(checkpoint_file, work)

        def stage(name, operation, retry=False):
            nonlocal phase
            phase = name

            def attempt():
                try:
                    result = operation()
                    return {'value': result, 'diagnostic': {'outcome': 'success'}}
                except (ValueError, TypeError, KeyError, requests.RequestException, InteractionError, ProxyVerificationError) as error:
                    return {'error': error, 'diagnostic': classify(error, name)}

            def checkpoint(_, diagnostics):
                work['stages'].append({'run_id': rid, 'phase': name, 'attempts': diagnostics})
                persist()

            result = run_capture(attempt, lambda value: value['diagnostic'], checkpoint,
                                 max_attempts=2 if retry else 1, pacing=Pacing({'retry': (1, 2)}))
            if 'error' in result.value:
                raise result.value['error']
            return result.value['value']

        def observe(label, complete=False):
            items, categories = observations(catalog)
            return record_observation(str(output) + '.discovery-history.json',
                scope={'provider': 'kwickpos', 'restaurant_id': urlsplit(url).hostname,
                       'source_url': url, 'order_mode': 'pickup'},
                items=items, categories=categories, started_at=report['started_at'],
                finished_at=now(), timezone=context['timezone'], context=context,
                complete=complete, stop_reason=label, diagnostics={'run_id': rid})

        def cleanup():
            nonlocal cleaned
            if not cleaned and client is not None:
                try:
                    if tab:
                        client.close_tab(tab, strict=True)
                finally:
                    client.close_session(strict=True)
                    if client.current_tab():
                        raise KwickError('owned_tab_cleanup_unverified')
                    cleaned = True

        persist()
        try:
            if client is None:
                client = CamoufoxRestClient(args.server, args.user)
                require_capture_proxy(client.proxy, 'KwickPOS pickup bulk capture')
                route_kind = os.environ.get('CAMOUFOX_PROXY_KIND', os.environ.get('CAMOFOX_PROXY_KIND'))
                if route_kind not in ('static', 'datacenter'):
                    raise KwickError('datacenter_proxy_required')
                health = requests.get(args.server.rstrip('/') + '/health', timeout=10).json()
                if health.get('backend') != 'official-camoufox' or health.get('headless') is not False:
                    raise KwickError('headed_official_backend_required')
            if not client.proxy or not client.health():
                raise KwickError('official_proxied_backend_required')
            tab = stage('browser_open', lambda: client.open_tab(url, 42.25, -83.21, context['timezone']))
            if not client.route_verified:
                raise KwickError('proxy_egress_unverified')
            runtime = atomic_json(run / 'runtime.json', {'backend': 'official-camoufox',
                                  'egress': client.egress_evidence, 'profile': args.user})
            browser = KwickBrowser(client, tab, url, args.merchant, args.address)
            before = stage('native_prepare', browser.prepare)
            def read_graph():
                validation.before_read()
                return browser.graph()

            packet = stage('source_graph', read_graph, retry=True)
            after = browser.state()
            if packet['navigation'] != before['navigation'] or packet['navigation'] != after['navigation']:
                raise KwickError('navigation_changed_during_acquisition')
            accepted = verify_window(context, before, after)
            source = save_graph(root, packet)
            graph = graph_signature(packet, url)
            old_acquisition = work.get('latest_acquisition')
            metadata = {'schema_version': 1, 'source_schema': SCHEMA, 'context': context,
                        'interpretation_version': INTERPRETATION_VERSION,
                        'source': source, 'runtime': runtime, 'graph_signature': graph,
                        'acquired_at': packet['observed_at'], 'navigation': packet['navigation'],
                        'max_age_hours': args.max_age_hours,
                        'before': atomic_json(run / 'before.json', before),
                        'after': atomic_json(run / 'after.json', after)}
            reference = atomic_json(run / 'acquisition.json', metadata)
            work['latest_acquisition'] = reference
            persist()
            validation.acquired(reference)
            reused = False
            if accepted:
                candidates = {entry['sha256']: entry for entry in (old_acquisition, work.get('receipt')) if entry}
                for old in reversed(candidates.values()):
                    try:
                        _, catalog = compatible_receipt(old, context, graph, age=args.max_age_hours)
                    except (KwickError, KeyError, TypeError) as error:
                        report.setdefault('reuse_rejections', []).append(getattr(error, 'code', type(error).__name__))
                    else:
                        reference, reused = old, True
                        break
            if catalog is None:
                catalog = stage('parse_graph', lambda: parse_catalog(
                    *graph_maps(evidence(source), url), inventory=packet.get('inventory')))
            observe('initial_bulk')
            progress = completion(catalog, accepted)
            report['progress'] = progress
            if accepted:
                if not reused:
                    reference = atomic_json(run / 'receipt.json', {
                        **metadata, 'inventory_signature': catalog['inventory_signature']})
                work['receipt'] = reference
            persist()
            observe('verified_pickup_bulk' if accepted else 'browse_preview')
            atomic_write(run / 'native-final.png', client.screenshot(tab))
            cleanup()
            result = {'schema_version': 1, 'platform': 'kwickpos', 'context': context,
                      'run_id': rid, 'status': 'partial' if accepted else 'browse_preview',
                      'accepted': accepted, 'complete': False, 'completion': progress,
                      'acquisition': reference, 'current_acquisition': work['latest_acquisition'],
                      'source_reused': reused, 'finished_at': now(), **catalog}
            atomic_json(output if accepted else str(output) + '.preview.json', result)
            report.update(status=result['status'], finished_at=now(), accepted=accepted,
                          cleanup_verified=True, source_reused=reused,
                          new_successful=0 if reused else progress['successful'])
            return result
        except BaseException as error:
            report.update(status='interrupted' if isinstance(error, KeyboardInterrupt) else 'failed',
                          finished_at=now(), diagnostic=classify(error, phase))
            try:
                observe('incomplete')
            except (OSError, ValueError) as history_error:
                report['observation_error'] = type(history_error).__name__
            raise
        finally:
            try:
                cleanup()
            finally:
                report['cleanup_verified'] = cleaned
                persist()


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('url')
    p.add_argument('output', type=Path)
    p.add_argument('--merchant', required=True)
    p.add_argument('--address')
    p.add_argument('--user', required=True)
    p.add_argument('--run-id')
    p.add_argument('--server', default='http://localhost:9377')
    p.add_argument('--max-age-hours', type=float, default=24)
    p.add_argument('--validation-control', type=Path, help=argparse.SUPPRESS)
    return p


def main():
    def interrupted(*_):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, interrupted)
    try:
        result = capture(parser().parse_args())
        print(result['status'], result['completion'])
        return 0 if result['accepted'] else 2
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(getattr(error, 'code', type(error).__name__))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
