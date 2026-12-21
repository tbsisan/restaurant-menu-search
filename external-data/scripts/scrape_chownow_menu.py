#!/usr/bin/env python3
"""Capture a scoped ChowNow bulk pickup menu with official Camoufox REST."""
from __future__ import annotations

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
from chownow_browser import ChowNowBrowser, iso_now, verify_native
from chownow_contract import (PROVIDER, SCHEMA_VERSION, SOURCE_SCHEMA, ChowNowError, api_url, aware,
                              local_time, storefront, target_key, validate_request)
from chownow_menu_data import parse_menu, selected_output, verify_native_cards
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, atomic_write, capture_lock, load_checkpoint, read_artifact
from menu_observation_history import record_observation
from menu_target_identity import normalized_address
from scrape_network_policy import require_capture_proxy

SERVER = 'http://localhost:9377'
DEFAULT_MAX_AGE = 24
TRANSPORT = {'proxy_verification_error', 'browser_transport_error', 'official_backend_unavailable',
             'headed_backend_required', 'profile_busy', 'datacenter_proxy_required', 'route_configuration_error'}
TRANSIENT_SOURCE = {'source_transport_error', 'source_unavailable', 'native_hydration_timeout'}


def side(output, suffix):
    return output.with_name(output.name + '.' + suffix + '.json')


def save_body(output, content):
    data = content.encode('utf-8')
    digest = hashlib.sha256(data).hexdigest()
    path = output.parent / 'source' / (digest + '.json')
    ref = {'path': str(path.resolve()), 'sha256': digest}
    if path.exists():
        read_artifact(ref)
        return ref
    return atomic_write(path, data)


def failure(error):
    if isinstance(error, ChowNowError):
        if error.code == 'source_http_error' and str(error).endswith((' 429', ' 500', ' 502', ' 503', ' 504')):
            return 'source_unavailable'
        return error.code
    if isinstance(error, ProxyVerificationError):
        return 'proxy_verification_error'
    if isinstance(error, requests.RequestException):
        return 'browser_transport_error'
    if isinstance(error, KeyboardInterrupt):
        return 'interrupted'
    if isinstance(error, InteractionError):
        return 'native_interaction_failed'
    return 'capture_evidence_error'


def preflight(client, args):
    try:
        require_capture_proxy(client.proxy, 'ChowNow browser capture')
    except RuntimeError:
        raise ChowNowError('datacenter_proxy_required') from None
    if args.proxy_kind not in ('static', 'datacenter'):
        raise ChowNowError('datacenter_proxy_required')
    response = requests.get(args.server.rstrip('/') + '/health', timeout=5)
    response.raise_for_status()
    health = response.json()
    if health.get('backend') != 'official-camoufox':
        raise ChowNowError('official_backend_unavailable')
    if args.require_headed and health.get('headless') is not False:
        raise ChowNowError('headed_backend_required')
    if client.current_tab() is not None:
        raise ChowNowError('profile_busy')
    return health['headless']


def scoped_identity(identity, args):
    expected = storefront(args.url)
    if (any(identity.get(key) != value for key, value in expected.items())
            or identity.get('timezone') != args.timezone):
        raise ChowNowError('identity_mismatch', 'receipt target')


def validate_stage(stage, args, *, clock=None):
    if (stage.get('schema_version') != SCHEMA_VERSION or stage.get('source_schema') != SOURCE_SCHEMA
            or stage.get('target_key') != args.target_key or stage.get('requested') != args.pickup_at):
        raise ChowNowError('invalid_receipt_scope')
    receipt = stage['receipt']
    identity, context = receipt['identity'], receipt['context']
    scoped_identity(identity, args)
    if (normalized_address(identity['street']) != normalized_address(args.street)
            or normalized_address(identity['city']) != normalized_address(args.city)):
        raise ChowNowError('identity_mismatch', 'receipt address')
    kind, token = context['kind'], context['token']
    if kind == 'scheduled':
        accepted = local_time(token, identity['timezone'])
        if context['accepted_at'] != accepted.isoformat():
            raise ChowNowError('pickup_time_mismatch')
        if args.pickup_at and (args.pickup_at == 'asap' or aware(args.pickup_at) != accepted):
            raise ChowNowError('pickup_time_mismatch')
    elif kind == 'asap' and token is None and args.pickup_at in (None, 'asap'):
        accepted = None
        if receipt['pickup_capability'].get('is_available_now') is not True:
            raise ChowNowError('pickup_unverified', 'ASAP source capability')
    else:
        raise ChowNowError('pickup_unverified')
    current = clock or datetime.now(timezone.utc)
    start, end = aware(receipt['started_at']), aware(receipt['finished_at'])
    age = (current - end).total_seconds() / 3600
    if start > end or not 0 <= age <= args.max_age_hours or (accepted and accepted <= current):
        raise ChowNowError('stale_evidence')
    for state in (receipt['native_before'], receipt['native_after']):
        verify_native(state, identity, kind, token)
    if (receipt['source_egress'].get('verified') is not True or receipt['native_before']['when']
            != receipt['native_after']['when']):
        raise ChowNowError('pickup_unverified', 'acquisition changed context')
    validate_request(identity, receipt['request'], token)
    ref = receipt['source']
    expected_path = args.output.parent / 'source' / (ref['sha256'] + '.json')
    if Path(ref['path']).resolve() != expected_path.resolve():
        raise ChowNowError('invalid_receipt_scope')
    source = json.loads(read_artifact(ref))
    graph = parse_menu(source)
    if graph['menu_id'] != receipt['menu_id']:
        raise ChowNowError('invalid_receipt_scope', 'menu revision')
    verify_native_cards(source, graph, receipt['native_after']['cards'])
    return graph


def observation(output, report, receipt, graph, *, complete):
    context = receipt['context'] if receipt else {'kind': 'unverified'}
    ids = set(graph['eligible_item_ids']) if graph else set()
    items = [{'item_id': row['item_id'], 'category_ids': row['category_ids'],
              'fields': {'name': row['name'], 'price_cents': row['price_cents']}}
             for row in (graph['items'] if graph else []) if row['item_id'] in ids]
    categories = {row['category_id']: row['name'] for row in (graph['categories'] if graph else [])}
    start = receipt['started_at'] if receipt else report['started_at']
    end = receipt['finished_at'] if receipt else report['finished_at']
    record_observation(side(output, 'observations'),
        scope={'provider': PROVIDER, 'restaurant_id': report['target_key'], 'source_url': report['target_url'],
               'order_mode': 'pickup'}, items=items, categories=categories, started_at=start, finished_at=end,
        timezone=report['timezone'], context=context, complete=complete,
        stop_reason='bulk_inventory_validated' if complete else report.get('failure_kind', 'incomplete'),
        observation_id=receipt['acquisition_id'] if complete else report['run_id'] + '-incomplete',
        diagnostics={'source': receipt['source'] if receipt else report.get('rejected_source')})


def capture(args, *, client=None, after_stage=None):
    scope = storefront(args.url)
    if args.order_mode != 'pickup':
        raise ChowNowError('unsupported_order_mode')
    if args.pickup_at not in (None, 'asap'):
        aware(args.pickup_at)
    if args.limit_items < 0 or not math.isfinite(args.max_age_hours) or args.max_age_hours <= 0:
        raise ChowNowError('invalid_capture_limits')
    args.target_key = args.target_key or target_key(scope)
    output = args.output
    run_id = args.run_id or uuid.uuid4().hex
    if not run_id.isalnum():
        raise ChowNowError('invalid_run_id')
    attempt_path, checkpoint_path = side(output, 'attempt'), side(output, 'checkpoint')
    report = {'schema_version': SCHEMA_VERSION, 'provider': PROVIDER, 'run_id': run_id,
              'target_key': args.target_key, 'target_url': scope['url'], 'timezone': args.timezone,
              'requested': args.pickup_at, 'status': 'running', 'started_at': iso_now(), 'attempts': []}
    tab = browser = graph = receipt = None
    observed = False

    def save():
        atomic_json(attempt_path, report)

    def attempt():
        nonlocal browser, tab
        menu_packet = None
        try:
            if tab is None:
                tab = client.open_tab(scope['url'], args.latitude, args.longitude, args.timezone)
                if not client.route_verified:
                    raise ChowNowError('proxy_verification_error')
                report['egress'] = client.egress_evidence
            browser = ChowNowBrowser(client, tab, scope)
            identity, headers, context, capability = browser.prepare(
                street=args.street, city=args.city, timezone_name=args.timezone, requested=args.pickup_at)
            before = browser.state()
            kind, token = context['kind'], context['token']
            url = api_url(identity, menu=True, token=token)
            data = browser.get(url, headers)
            menu_packet = browser.last_packet
            after = browser.state()
            report['source'] = save_body(output, menu_packet['body'])
            report['request'] = menu_packet['request']
            report['context'] = context
            if kind == 'preview':
                raise ChowNowError('closed_store_preview' if data else 'empty_preview')
            validate_request(identity, menu_packet['request'], token)
            verify_native(before, identity, kind, token)
            verify_native(after, identity, kind, token)
            if before['when'] != after['when']:
                raise ChowNowError('pickup_time_mismatch', 'changed during acquisition')
            if not isinstance(data, dict) or not isinstance(data.get('id'), str) or not data['id']:
                raise ChowNowError('empty_preview' if data == {} else 'unsupported_menu_schema')
            acquired = {'acquisition_id': run_id, 'identity': identity, 'context': context,
                        'menu_id': data['id'], 'request': menu_packet['request'],
                        'source': report['source'], 'source_egress': report['egress'],
                        'started_at': menu_packet['started_at'], 'finished_at': menu_packet['finished_at'],
                        'native_before': before, 'native_after': after, 'pickup_capability': capability}
            return acquired, None
        except (ChowNowError, requests.RequestException, ProxyVerificationError, InteractionError) as error:
            packet = menu_packet or (browser.last_packet if browser else None)
            if packet and 'body' in packet:
                report['rejected_source'] = save_body(output, packet['body'])
                report['rejected_request'] = packet['request']
            if browser and browser.last_state:
                report['last_native_state'] = browser.last_state
            if (isinstance(error, requests.HTTPError) and error.response is not None
                    and error.response.status_code == 404 and client.current_tab() is None):
                tab = None
            return None, error

    def diagnose(value):
        error = value[1]
        if not error:
            return {'outcome': 'success'}
        kind = failure(error)
        return {'outcome': 'failure', 'kind': kind,
                'recovery_required': kind == 'native_hydration_timeout',
                'retryable': kind in TRANSIENT_SOURCE or kind == 'browser_transport_error'}

    def checkpoint(_value, diagnostics):
        report['attempts'] = diagnostics
        save()

    def recover(diagnostic):
        if diagnostic['kind'] == 'native_hydration_timeout':
            client.refresh(tab)
        return True

    with capture_lock(output.with_name(output.name + '.lock')):
        old_attempt = load_checkpoint(attempt_path)
        save()
        try:
            old_stage = load_checkpoint(checkpoint_path, schema_version=SCHEMA_VERSION, fields={'receipt': dict})
            resumable = old_attempt and (old_attempt['status'] in ('running', 'acquired', 'staged', 'interrupted')
                or old_attempt.get('failure_kind') in TRANSPORT | TRANSIENT_SOURCE)
            if old_stage and resumable and args.pickup_at not in (None, 'asap'):
                try:
                    graph = validate_stage(old_stage, args)
                except ChowNowError as error:
                    if error.code != 'stale_evidence':
                        raise
                else:
                    receipt = old_stage['receipt']
                    report['replayed'] = True
            if receipt is None:
                client = client or CamoufoxRestClient(args.server, args.profile or 'chownow-' + run_id,
                                                      geo_mode='session-location')
                report['headless'] = preflight(client, args)
                receipt, error = run_capture(attempt, diagnose, checkpoint, max_attempts=2,
                                             pacing=Pacing({'retry': 1}), recover=recover).value
                if error:
                    raise error
            elif args.require_headed:
                # Validate the newly assigned scheduler route without revisiting the merchant.
                client = client or CamoufoxRestClient(args.server, args.profile or 'chownow-' + run_id,
                                                      geo_mode='session-location')
                report['headless'] = preflight(client, args)
                tab = client.open_tab('about:blank', args.latitude, args.longitude, args.timezone)
                if client.route_verified is not True:
                    raise ChowNowError('proxy_verification_error')
                report['egress'] = client.egress_evidence
            stage = {'schema_version': SCHEMA_VERSION, 'source_schema': SOURCE_SCHEMA, 'target_key': args.target_key,
                     'requested': args.pickup_at, 'receipt': receipt, 'run_id': run_id}
            atomic_json(checkpoint_path, stage)
            report['stage'] = atomic_json(output.parent / 'receipts' / (run_id + '.json'), stage)
            report.update(status='acquired', acquisition_id=receipt['acquisition_id'])
            save()
            graph = validate_stage(stage, args)
            report['eligible_count'] = len(graph['eligible_item_ids'])
            report['staged_count'] = selected_output(graph, 0)['coverage']['validated_count']
            # Same observation ID and timestamps make checkpoint replay idempotent.
            observation(output, report, receipt, graph, complete=True)
            observed = True
            report['status'] = 'staged'
            save()
            if after_stage:
                after_stage()
            value = selected_output(graph, args.limit_items)
            if not value['items']:
                raise ChowNowError('no_validated_items')
            report['publication'] = atomic_json(output, {
                'provider': PROVIDER, 'order_mode': 'pickup', 'schema_version': SCHEMA_VERSION, 'run_id': run_id,
                'source_schema': SOURCE_SCHEMA, 'stage': report['stage'], 'limit_items': args.limit_items, **value,
            })
            report.update(status='complete' if value['coverage']['served_menu_complete'] else 'partial',
                          validated_count=value['coverage']['validated_count'], finished_at=iso_now())
            save()
            return 0
        except (ChowNowError, requests.RequestException, ProxyVerificationError, InteractionError,
                OSError, ValueError, KeyError, TypeError, KeyboardInterrupt) as error:
            kind = failure(error)
            report.update(status='interrupted' if kind == 'interrupted' else 'failed', failure_kind=kind,
                          finished_at=iso_now())
            if isinstance(error, ChowNowError):
                report['failure_detail'] = str(error)
            save()
            if not observed and not report.get('replayed'):
                observation(output, report, receipt, graph, complete=False)
            return 130 if kind == 'interrupted' else 2
        finally:
            if tab is not None:
                client.close_tab(tab, strict=True)


def parser():
    main = argparse.ArgumentParser(description=__doc__)
    main.add_argument('url')
    main.add_argument('--street', required=True)
    main.add_argument('--city', required=True)
    main.add_argument('--output', required=True, type=Path)
    main.add_argument('--order-mode', default='pickup')
    main.add_argument('--pickup-at')
    main.add_argument('--timezone', default='America/Detroit')
    main.add_argument('--latitude', type=float, default=42.25)
    main.add_argument('--longitude', type=float, default=-83.11)
    main.add_argument('--limit-items', type=int, default=1)
    main.add_argument('--max-age-hours', type=float, default=DEFAULT_MAX_AGE)
    main.add_argument('--profile')
    main.add_argument('--target-key')
    main.add_argument('--run-id')
    main.add_argument('--server', default=SERVER)
    main.add_argument('--require-headed', action='store_true')
    main.add_argument('--proxy-kind', choices=('static', 'datacenter'))
    return main


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(capture(parser().parse_args()))
