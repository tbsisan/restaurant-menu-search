#!/usr/bin/env python3
"""Capture a public MealKeyWay bulk catalog after verifying native pickup."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import signal
import uuid

import requests

from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from mealkeyway_browser import MealKeyWayBrowser, iso_now
from mealkeyway_contract import (PROVIDER, SCHEMA_VERSION, SOURCE_SCHEMA, MealKeywayError, aware,
                                 bind_location, capture_receipt, json_hash, pickup_context, storefront)
from mealkeyway_menu_data import parse_menu
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, atomic_write, capture_lock, load_checkpoint, read_artifact
from menu_observation_history import record_observation
from scrape_network_policy import require_capture_proxy

SERVER = 'http://localhost:9377'
DEFAULT_MAX_AGE = 24
TRANSPORT = {'proxy_verification_error', 'browser_transport_error', 'official_backend_unavailable',
             'headed_backend_required', 'profile_busy', 'datacenter_proxy_required', 'route_configuration_error'}
RETRYABLE = {'browser_transport_error', 'native_hydration_timeout', 'source_unavailable'}


def side(output, suffix):
    return output.with_name(output.name + '.' + suffix + '.json')


def save_source(output, body):
    data = (json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()
    digest = hashlib.sha256(data).hexdigest()
    path = output.parent / 'source' / (digest + '.json')
    if path.exists():
        ref = {'path': str(path.resolve()), 'sha256': digest}
        read_artifact(ref)
        return ref
    return atomic_write(path, data)


def failure(exc):
    if isinstance(exc, MealKeywayError):
        if exc.code == 'source_http_error' and str(exc).split()[-1] in {'429', '500', '502', '503', '504'}:
            return 'source_unavailable'
        return exc.code
    if isinstance(exc, ProxyVerificationError):
        return 'proxy_verification_error'
    if isinstance(exc, requests.RequestException):
        return 'browser_transport_error'
    if isinstance(exc, KeyboardInterrupt):
        return 'interrupted'
    return 'capture_evidence_error'


def preflight(client, args):
    if args.proxy_kind not in ('static', 'datacenter'):
        raise MealKeywayError('datacenter_proxy_required')
    try:
        require_capture_proxy(client.proxy, 'MealKeyWay capture')
    except RuntimeError:
        raise MealKeywayError('datacenter_proxy_required') from None
    response = requests.get(args.server.rstrip('/') + '/health', timeout=5)
    response.raise_for_status()
    health = response.json()
    if health.get('backend') != 'official-camoufox':
        raise MealKeywayError('official_backend_unavailable')
    if args.require_headed and health.get('headless') is not False:
        raise MealKeywayError('headed_backend_required')
    if client.current_tab() is not None:
        raise MealKeywayError('profile_busy')
    return health['headless']


def served_inventory(graph, receipt):
    """Resolve native category identity and counts against the bulk catalog."""
    labels, ids = receipt['native_category_labels'], receipt['native_category_ids']
    if len(labels) != len(ids) or len(ids) != len(set(ids)):
        raise MealKeywayError('invalid_native_inventory')
    served = {}
    for key, label in zip(ids, labels):
        if key == 'popularCate':
            continue
        row = graph['categories'].get(key)
        match = re.fullmatch(r'(.*) \((\d+)\)', label)
        if row is None or row['hidden'] or not match or match[1] != row['name']:
            raise MealKeywayError('native_catalog_mismatch', label)
        members = [item_id for item_id in row['item_ids'] if not graph['items'][item_id]['hidden']]
        if len(members) != int(match[2]):
            raise MealKeywayError('native_catalog_mismatch', label)
        served[key] = members
    if not served:
        raise MealKeywayError('invalid_native_inventory')
    return served


def selection(graph, limit, receipt):
    served = served_inventory(graph, receipt)
    served_ids = sorted({key for ids in served.values() for key in ids})
    complete_items = [key for key in served_ids
                      if all(entry['options_complete'] for entry in graph['items'][key]['memberships']
                             if entry['category_id'] in served)]
    picked = complete_items[:limit] if limit else complete_items
    return {'items': {key: graph['items'][key] for key in picked},
            'categories': graph['categories'], 'served_category_item_ids': served,
            'declared_schedules': graph['declared_schedules'],
            'disabled_dates': graph['disabled_dates'],
            'coverage': {'bulk_catalog_count': len(graph['catalog_item_ids']), 'published_count': len(picked),
                         'served_count': len(served_ids), 'options_pending_count': len(served_ids) - len(complete_items),
                         'served_menu_complete': len(picked) == len(served_ids) > 0,
                         'scope': 'native_served_pickup_categories', 'item_orderability_verified': False}}


def observation(output, receipt, graph):
    served = served_inventory(graph, receipt)
    categories = {key: graph['categories'][key]['name'] for key in served}
    memberships = {}
    for category_id, item_ids in served.items():
        for item_id in item_ids:
            memberships.setdefault(item_id, []).append(category_id)
    items = [{'item_id': key, 'category_ids': category_ids, 'fields': {'name': graph['items'][key]['name']}}
             for key, category_ids in memberships.items()]
    asap = receipt['context']['kind'] == 'asap'
    record_observation(side(output, 'observations'),
        scope={'provider': PROVIDER, 'restaurant_id': receipt['identity']['merchant_id'],
               'source_url': receipt['identity']['url'], 'order_mode': 'pickup'},
        items=items, categories=categories, started_at=receipt['started_at'],
        finished_at=receipt['acquired_at'], timezone=receipt['identity']['timezone'],
        context={**receipt['context'], 'kind_of_evidence': 'actual_asap' if asap else 'requested_schedule'},
        complete=asap, stop_reason='native_inventory_matched',
        observation_id=receipt['acquisition_id'], diagnostics={'source_sha256': receipt['source_sha256']})


def validate_stage(receipt, args, *, clock=None):
    identity, context = receipt['identity'], receipt['context']
    expected = bind_location(storefront(args.url), address=args.street, city=args.city,
                             timezone=args.timezone, native_address=receipt['native_address'])
    if receipt.get('source_schema') != SOURCE_SCHEMA or identity != expected or not receipt['egress']['verified']:
        raise MealKeywayError('invalid_receipt_scope')
    requested = args.pickup_at
    if requested == 'asap' and context['kind'] != 'asap':
        raise MealKeywayError('invalid_receipt_scope')
    pickup_context(context['mode'], None if requested == 'asap' else requested, context['accepted_at'],
                   kind=context['kind'], verified=context['verified'])
    if context['requested_at'] != (None if requested == 'asap' else requested):
        raise MealKeywayError('invalid_receipt_scope')
    acquired = aware(receipt['acquired_at'])
    now = clock or datetime.now(timezone.utc)
    accepted = context['accepted_at']
    age = (now - acquired).total_seconds() / 3600
    if not 0 <= age <= args.max_age_hours or (accepted and aware(accepted) <= now):
        raise MealKeywayError('stale_evidence')
    ref = receipt['source']
    if Path(ref['path']).resolve() != (args.output.parent / 'source' / (ref['sha256'] + '.json')).resolve():
        raise MealKeywayError('invalid_receipt_scope')
    body = json.loads(read_artifact(ref))
    reconstructed = capture_receipt(identity, context, body, actual_url=receipt['source_url'],
                                   status=200, acquired_at=receipt['acquired_at'])
    if reconstructed['source_sha256'] != receipt['source_sha256']:
        raise MealKeywayError('invalid_receipt_hash')
    return parse_menu(body)


def capture(args, *, client=None, after_stage=None):
    identity = storefront(args.url)
    if args.order_mode != 'pickup':
        raise MealKeywayError('unsupported_fulfillment', args.order_mode)
    if args.pickup_at not in (None, 'asap'):
        aware(args.pickup_at)
    if args.limit_items < 0 or not math.isfinite(args.max_age_hours) or args.max_age_hours <= 0:
        raise MealKeywayError('invalid_capture_limits')
    output = args.output
    run_id = args.run_id or uuid.uuid4().hex
    if not run_id.isalnum():
        raise MealKeywayError('invalid_run_id')
    report = {'schema_version': SCHEMA_VERSION, 'provider': PROVIDER, 'run_id': run_id, 'status': 'running',
              'started_at': iso_now(), 'merchant_id': identity['merchant_id'], 'requested': args.pickup_at}
    report_path = side(output, 'attempt')
    stage_path = side(output, 'checkpoint')
    tab = None

    def attempt():
        nonlocal tab
        try:
            if tab is None:
                tab = client.open_tab(identity['url'], args.latitude, args.longitude, args.timezone)
                if not client.route_verified:
                    raise ProxyVerificationError('MealKeyWay route not verified')
                report['egress'] = client.egress_evidence
            browser = MealKeyWayBrowser(client, tab)
            return browser.prepare(identity, address=args.street, city=args.city, zone=args.timezone,
                                   requested=args.pickup_at), None
        except (MealKeywayError, ProxyVerificationError, requests.RequestException) as exc:
            return None, exc

    def checkpoint(_value, diagnostics):
        report['attempts'] = diagnostics
        atomic_json(report_path, report)

    def describe(value):
        error = value[1]
        kind = failure(error) if error else None
        return {'outcome': 'failure' if error else 'success', 'kind': kind, 'retryable': kind in RETRYABLE}

    with capture_lock(output.with_name(output.name + '.lock')):
        prior = load_checkpoint(report_path)
        atomic_json(report_path, report)
        try:
            receipt = graph = None
            resumable = prior and prior['status'] in ('running', 'acquired', 'staged', 'interrupted')
            if resumable and args.pickup_at not in (None, 'asap'):
                previous = load_checkpoint(stage_path, schema_version=SCHEMA_VERSION)
                if previous:
                    try:
                        graph = validate_stage(previous, args)
                    except MealKeywayError as error:
                        if error.code != 'stale_evidence':
                            raise
                    else:
                        receipt = previous
                        report['replayed'] = True
            if receipt is None or args.require_headed:
                client = client or CamoufoxRestClient(args.server, args.profile or 'mealkeyway-' + run_id,
                                                      geo_mode='explicit-wins')
                report['headless'] = preflight(client, args)
            if receipt is None:
                acquired, error = run_capture(attempt, describe, checkpoint, max_attempts=2,
                                              pacing=Pacing({'retry': 1})).value
                if error:
                    raise error
                bound, context, before, after, native = acquired
                body = after['body']
                receipt = capture_receipt(bound, context, body, actual_url=after['url'], status=after['status'],
                                          acquired_at=after['acquired_at'])
                receipt.update(started_at=after['started_at'], preview_sha256=json_hash(before['body']),
                               native_category_labels=native['categories'], native_category_ids=native['categoryIds'],
                               native_order_summary=native['orderWhen'], native_address=native['address'],
                               source=save_source(output, body), acquisition_id=run_id, egress=report['egress'])
                atomic_json(stage_path, receipt)
            elif args.require_headed:
                tab = client.open_tab('about:blank', args.latitude, args.longitude, args.timezone)
                if not client.route_verified:
                    raise ProxyVerificationError('MealKeyWay replay route not verified')
                report['egress'] = client.egress_evidence
            receipt_path = output.parent / 'receipts' / (run_id + '.json')
            report['receipt'] = atomic_json(receipt_path, receipt)
            report['status'] = 'acquired'
            atomic_json(report_path, report)
            graph = graph or validate_stage(receipt, args)
            result = selection(graph, args.limit_items, receipt)
            if not result['items']:
                raise MealKeywayError('no_validated_items')
            observation(output, receipt, graph)
            full = selection(graph, 0, receipt)['coverage']
            report.update(status='staged', staged_count=full['published_count'])
            atomic_json(report_path, report)
            if after_stage:
                after_stage()
            report['publication'] = atomic_json(output, {
                'schema_version': SCHEMA_VERSION, 'provider': PROVIDER, 'run_id': run_id,
                'merchant_id': identity['merchant_id'], 'order_mode': 'pickup',
                'receipt': report['receipt'], 'limit_items': args.limit_items, **result})
            report.update(status='complete' if result['coverage']['served_menu_complete'] else 'partial',
                          coverage=result['coverage'], finished_at=iso_now())
            atomic_json(report_path, report)
            return 0
        except (ValueError, KeyError, TypeError, OSError, ProxyVerificationError, requests.RequestException,
                KeyboardInterrupt) as error:
            kind = failure(error)
            report.update(failure_kind=kind, status='interrupted' if kind == 'interrupted' else 'failed',
                          finished_at=iso_now())
            if isinstance(error, MealKeywayError):
                report['failure_detail'] = str(error)
            atomic_json(report_path, report)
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
    main.add_argument('--latitude', type=float, default=42.28)
    main.add_argument('--longitude', type=float, default=-83.18)
    main.add_argument('--limit-items', type=int, default=1)
    main.add_argument('--max-age-hours', type=float, default=DEFAULT_MAX_AGE)
    main.add_argument('--profile')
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
