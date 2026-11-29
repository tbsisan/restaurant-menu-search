#!/usr/bin/env python3
"""Capture a scoped Heartland/Genius pickup menu through official Camoufox REST."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import signal
import uuid

import requests

from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from heartland_browser import HeartlandBrowser, aware, pickup_context
from heartland_capture_state import DEFAULT_SETUP_AGE, DEFAULT_STOCK_AGE, SCHEMA_VERSION, publication_data, verify_receipt
from heartland_menu_data import HeartlandError, PROVIDER, SOURCE_SCHEMA, parse_setup, sold_out_ingredient_ids, stock_rows, storefront
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, atomic_write, capture_lock, load_checkpoint, read_artifact
from menu_observation_history import record_observation
from scrape_network_policy import require_capture_proxy

SERVER = 'http://localhost:9377'
TRANSPORT = {'proxy_verification_error', 'browser_transport_error', 'official_backend_unavailable',
             'headed_backend_required', 'profile_busy', 'datacenter_proxy_required', 'route_configuration_error'}
TRANSIENT = {'source_unavailable', 'native_hydration_timeout', 'browser_transport_error'}
STALE = {'stale_setup_evidence', 'stale_stock_evidence', 'stale_pickup_context'}


def now():
    return datetime.now(timezone.utc).isoformat()


def side(output, suffix):
    return output.with_name(output.name + '.' + suffix + '.json')


def save_source(output, data):
    content = json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False,
                         separators=(',', ':')).encode('utf-8') + b'\n'
    digest = hashlib.sha256(content).hexdigest()
    path = output.parent / 'source' / (digest + '.json')
    reference = {'sha256': digest, 'path': str(path.resolve())}
    if path.exists():
        read_artifact(reference)
        return reference
    return atomic_write(path, content)


def failure(error):
    if isinstance(error, HeartlandError):
        return error.code
    if isinstance(error, ProxyVerificationError):
        return 'proxy_verification_error'
    if isinstance(error, requests.RequestException):
        return 'browser_transport_error'
    if isinstance(error, KeyboardInterrupt):
        return 'interrupted'
    return 'capture_evidence_error'


def preflight(client, args):
    try:
        require_capture_proxy(client.proxy, 'Heartland browser capture')
    except RuntimeError:
        raise HeartlandError('datacenter_proxy_required') from None
    if args.proxy_kind not in ('static', 'datacenter'):
        raise HeartlandError('datacenter_proxy_required')
    response = requests.get(client.server + '/health', timeout=5)
    response.raise_for_status()
    health = response.json()
    if health.get('backend') != 'official-camoufox':
        raise HeartlandError('official_backend_unavailable')
    if args.require_headed and health.get('headless') is not False:
        raise HeartlandError('headed_backend_required')
    if client.current_tab() is not None:
        raise HeartlandError('profile_busy')
    return health['headless']


def record_menu_observation(output, report, receipt, graph=None, *, complete=False):
    matches = receipt['matched'] if receipt else {}
    group = graph['groups'][receipt['group_id']] if graph else {'categories': []}
    categories = {row['category_id']: row['name'] for row in group['categories']}
    items = [{'item_id': key, 'category_ids': [card['section_id']],
              'fields': {'name': card['name'], 'price': card['price']}} for key,card in matches.items()]
    acquisition = receipt.get('acquisition_id') if receipt else report['run_id'] + '-failed'
    record_observation(side(output, 'observations'), scope={
        'provider': PROVIDER, 'restaurant_id': report['target_key'], 'source_url': report['url'],
        'order_mode': 'pickup'}, items=items, categories=categories,
        started_at=receipt['started_at'] if receipt else report['started_at'],
        finished_at=receipt['finished_at'] if receipt else report['finished_at'],
        timezone=report['timezone'], context=receipt['context'] if receipt else {},
        complete=complete, stop_reason='served_menu_verified' if complete else
        ('native_item_sample' if graph else report['failure_kind']),
        observation_id=acquisition,
        diagnostics={'menu_id': receipt['group_id'], 'setup': receipt['setup']['source'],
                     'stock': receipt['stock']['source']} if receipt else None)


def capture(args, *, client=None, after_stage=None):
    expected = storefront(args.url)
    if args.order_mode != 'pickup':
        raise HeartlandError('unsupported_order_mode')
    if args.pickup_at not in (None, 'asap'):
        aware(args.pickup_at)
    if args.limit_items < 0 or not all(math.isfinite(age) and age > 0 for age in
                                       (args.setup_age_hours, args.stock_age_hours)):
        raise HeartlandError('invalid_capture_limits')
    run_id = args.run_id or uuid.uuid4().hex
    if not run_id.isalnum():
        raise HeartlandError('invalid_run_id')
    output = args.output
    report = {'provider': PROVIDER, 'schema_version': SCHEMA_VERSION, 'run_id': run_id,
              'target_key': expected['subdomain'], 'url': expected['url'], 'timezone': args.timezone,
              'requested': args.pickup_at, 'status': 'running', 'started_at': now(), 'attempts': []}
    attempt_path, checkpoint_path = side(output, 'attempt'), side(output, 'checkpoint')
    client = client or CamoufoxRestClient(args.server, args.profile or 'heartland-' + run_id,
                                         geo_mode='explicit-wins')
    tab = None
    receipt = None
    refresh_from = None

    def save_report():
        atomic_json(attempt_path, report)

    def attempt():
        nonlocal tab
        try:
            started_at = now()
            if tab is None:
                tab = client.open_tab(expected['url'], args.latitude, args.longitude, args.timezone)
                if not client.route_verified:
                    raise HeartlandError('proxy_verification_error')
                report['egress'] = client.egress_evidence
            browser = HeartlandBrowser(client, tab)
            packets, identity, context, group_id, matched, evidence = browser.acquire(
                expected, street=args.street, city=args.city, zone=args.timezone, requested=args.pickup_at)
            setup_packet = packets['setup_request']
            stock_packet = packets['stock_packet']
            setup = dict(setup_packet, source=save_source(output, packets['setup']))
            stock = {key: stock_packet[key] for key in ('url', 'status', 'finished_at')}
            stock['source'] = save_source(output, stock_packet['source'])
            for packet in (setup, stock):
                packet.update(identity=identity, context=context, group_id=group_id)
            if (refresh_from and refresh_from['setup']['source'] == setup['source']
                    and refresh_from['context'] == context and refresh_from['identity'] == identity
                    and refresh_from['group_id'] == group_id):
                setup = refresh_from['setup']
                started_at = refresh_from['started_at']
                report['setup_reused'] = True
            acquired = {'schema_version': SCHEMA_VERSION, 'source_schema': SOURCE_SCHEMA,
                        'acquisition_id': run_id, 'identity': identity, 'context': context,
                        'group_id': group_id, 'setup': setup, 'stock': stock, 'matched': matched,
                        'service': packets['service'],
                        'native': evidence, 'egress': report['egress'],
                        'started_at': min((started_at, setup['finished_at']), key=aware),
                        'finished_at': evidence['observed_at']}
            atomic_json(checkpoint_path, acquired)
            report['status'] = 'acquired'
            report['staged_count'] = len(matched)
            save_report()
            sold_out = sold_out_ingredient_ids(stock_rows(stock_packet['source']))
            acquired['sample'] = browser.validate_sample(parse_setup(packets['setup']), matched, args.sample_item,
                                                         sold_out=sold_out)
            if pickup_context(browser.state(), args.pickup_at, args.timezone) != context:
                raise HeartlandError('pickup_time_mismatch', 'detail changed context')
            return (acquired, None)
        except (HeartlandError, requests.RequestException, ProxyVerificationError) as error:
            return (None, error)

    def describe(result):
        error = result[1]
        if error is None:
            return {'outcome': 'success'}
        code = failure(error)
        return {'outcome': 'failure', 'kind': code, 'retryable': code in TRANSIENT,
                'recovery_required': code in TRANSIENT}

    def save_diagnostics(_result, history):
        report['attempts'] = history
        save_report()

    def recover(_diagnostic):
        nonlocal tab
        if tab is not None and client.current_tab() is not None:
            client.refresh(tab)
        else:
            tab = None
        return True

    with capture_lock(output.with_name(output.name + '.lock')):
        previous = load_checkpoint(attempt_path)
        save_report()
        try:
            staged = load_checkpoint(checkpoint_path, schema_version=SCHEMA_VERSION)
            resumable = (previous and previous.get('target_key') == report['target_key']
                         and previous.get('requested') == args.pickup_at
                         and (previous['status'] in ('running', 'acquired', 'staged', 'interrupted')
                              or previous.get('failure_kind') in TRANSIENT | TRANSPORT))
            if staged and resumable:
                try:
                    verify_receipt(staged, args, require_fresh_stock=False)
                    refresh_from = staged
                    verify_receipt(staged, args)
                except HeartlandError as error:
                    if error.code not in STALE:
                        raise
                else:
                    if staged.get('sample'):
                        receipt = staged
                        report['replayed'] = True
                        report['stock_reused'] = True
            if receipt is None:
                report['headless'] = preflight(client, args)
                receipt, error = run_capture(attempt, describe, save_diagnostics, max_attempts=2,
                                             pacing=Pacing({'retry': 1}), recover=recover).value
                if error:
                    raise error
            elif args.require_headed:
                report['headless'] = preflight(client, args)
                tab = client.open_tab('about:blank', args.latitude, args.longitude, args.timezone)
                if client.route_verified is not True:
                    raise HeartlandError('proxy_verification_error')
                report['egress'] = client.egress_evidence
            graph, stock_evidence = verify_receipt(receipt, args)
            atomic_json(checkpoint_path, receipt)
            report['stage'] = atomic_json(output.parent / 'receipts' / (run_id + '.json'), receipt)
            report['staged_count'] = len(receipt['matched'])
            report['acquisition_id'] = receipt['acquisition_id']
            result = publication_data(receipt, graph, stock_evidence, args.limit_items)
            coverage = result['coverage']
            observed_coverage = publication_data(receipt, graph, stock_evidence, 0)['coverage']
            record_menu_observation(output, report, receipt, graph,
                                    complete=observed_coverage['served_menu_complete'])
            report['status'] = 'staged'
            save_report()
            if after_stage:
                after_stage()
            verified_graph, verified_stock = verify_receipt(receipt, args)
            if result != publication_data(receipt, verified_graph, verified_stock, args.limit_items):
                raise HeartlandError('invalid_evidence_receipt', 'changed after validation')
            report['publication'] = atomic_json(output, {
                **result, 'run_id': run_id, 'limit_items': args.limit_items, 'stage': report['stage']})
            report.update(status='complete' if coverage['served_menu_complete'] else 'partial',
                          validated_count=coverage['validated_count'], finished_at=now())
            save_report()
            return 0
        except (HeartlandError, requests.RequestException, ProxyVerificationError, OSError,
                ValueError, TypeError, KeyError, KeyboardInterrupt) as error:
            code = failure(error)
            report.update(status='interrupted' if code == 'interrupted' else 'failed',
                          failure_kind=code, finished_at=now())
            if isinstance(error, HeartlandError):
                report['failure_detail'] = str(error)
            save_report()
            if receipt is None:
                record_menu_observation(output, report, None)
            return 130 if code == 'interrupted' else 2
        finally:
            if tab is not None:
                client.close_tab(tab, strict=True)


def parser():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('url')
    ap.add_argument('--street', required=True)
    ap.add_argument('--city', required=True)
    ap.add_argument('--output', required=True, type=Path)
    ap.add_argument('--order-mode', default='pickup')
    ap.add_argument('--pickup-at')
    ap.add_argument('--timezone', default='America/Detroit')
    ap.add_argument('--latitude', type=float, default=42.27)
    ap.add_argument('--longitude', type=float, default=-83.35)
    ap.add_argument('--sample-item')
    ap.add_argument('--limit-items', type=int, default=1)
    ap.add_argument('--setup-age-hours', type=float, default=DEFAULT_SETUP_AGE)
    ap.add_argument('--stock-age-hours', type=float, default=DEFAULT_STOCK_AGE)
    ap.add_argument('--profile')
    ap.add_argument('--run-id')
    ap.add_argument('--server', default=SERVER)
    ap.add_argument('--require-headed', action='store_true')
    ap.add_argument('--proxy-kind', choices=('static', 'datacenter'))
    return ap


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(capture(parser().parse_args()))
