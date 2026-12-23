#!/usr/bin/env python3
"""Capture one verified Owner pickup menu through official Camoufox REST."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal
import uuid

import requests

from camoufox_rest_client import CamoufoxRestClient, EGRESS_URLS, ProxyVerificationError
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, atomic_write, capture_lock, load_checkpoint, read_artifact
from menu_observation_history import record_observation
from owner_browser import OwnerBrowser, entry_url
from owner_contract import OwnerError, SCHEMA_VERSION, SOURCE_SCHEMA, bulk_receipt, instant, native_id, storefront_url, verify_fulfillment
from owner_lifecycle import validate_stage, work_matches
from owner_menu_data import parse_menu
from scrape_network_policy import require_capture_proxy

PROVIDER = 'owner'
SERVER = 'http://localhost:9377'
TRANSPORT_FAILURES = {'browser_transport_error', 'proxy_verification_error', 'official_backend_unavailable',
                      'headed_backend_required', 'datacenter_proxy_required', 'proxy_configuration_required',
                      'profile_already_in_use'}


def now():
    return datetime.now(timezone.utc).isoformat()


def sibling(output, suffix):
    return output.with_name(output.name + suffix)


def source_artifact(output, source):
    # Optional trailing slash is transport spelling for the same Owner scope.
    if source.get('documentUrl'):
        source = dict(source, documentUrl=source['documentUrl'].rstrip('/'))
    content = json.dumps(source, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()
    checksum = hashlib.sha256(content).hexdigest()
    path = output.parent / 'source' / (checksum + '.json')
    reference = {'path': str(path.resolve()), 'sha256': checksum}
    if path.exists():
        read_artifact(reference)
        return reference
    return atomic_write(path, content)


def observe(output, report, *, catalog=None, fulfillment=None, failed=False):
    identity = catalog['identity'] if catalog else {}
    scope = {'provider': PROVIDER, 'restaurant_id': report['target_key'],
             'source_url': report['target_url'], 'order_mode': 'pickup'}
    basis = 'unverified_document'
    if fulfillment:
        basis = 'actual_time_asap_document' if fulfillment['kind'] == 'asap' else 'requested_time_pickup_document'
    window_start, window_end = report['started_at'], now()
    if report.get('replayed_stage'):
        basis = 'replayed_source_evidence'
        window_start = window_end = report['receipt']['acquired_at']
    context = {'basis': basis, 'requested_pickup_at': report['requested_pickup_at'],
               'fulfillment': fulfillment, 'menu_id': identity.get('menu_id'),
               'location_id': identity.get('location_id')}
    categories = {row['category_id']: row['name'] for row in catalog['categories']} if catalog else {}
    items = [{'item_id': row['item_id'], 'category_ids': row['category_ids'],
              'fields': {'name': row['name'], 'price_cents': row['price_cents']}}
             for row in catalog['items']] if catalog else []
    record_observation(sibling(output, '.observations.json'), scope=scope, items=items, categories=categories,
        started_at=window_start, finished_at=window_end, timezone=identity.get('timezone'),
        context=context, complete=bool(items) and not failed, stop_reason=report['status'],
        warnings=['time_specific_inventory_unverified'] if catalog else ['source_unavailable'],
        diagnostics={'run_id': report['run_id'], 'source': report.get('source')})


def selected_output(catalog, limit, item_slug=None):
    eligible_ids = set(catalog['eligible_item_ids'])
    eligible = [item for item in catalog['items'] if item['item_id'] in eligible_ids]
    ready = [item for item in eligible if item['options_complete']]
    if item_slug:
        ready = [item for item in ready if item['slug'] == item_slug]
        if not ready:
            raise OwnerError('requested_item_not_validated')
    items = ready[:limit] if limit else ready
    groups, choices = {}, {}

    def include(group_id):
        if group_id in groups:
            return
        group = groups[group_id] = catalog['modifier_groups'][group_id]
        for choice_id in group['choice_ids']:
            choice = choices[choice_id] = catalog['modifier_choices'][choice_id]
            for child_id in choice['child_group_ids']:
                include(child_id)

    for item in items:
        for group_id in item['group_ids']:
            include(group_id)
    IDs = {item['item_id'] for item in items}
    return {
        **{key: value for key, value in catalog.items() if key not in ('items', 'categories', 'modifier_groups', 'modifier_choices')},
        'items': items,
        'categories': [dict(row, item_ids=[key for key in row['item_ids'] if key in IDs])
                       for row in catalog['categories']],
        'modifier_groups': groups, 'modifier_choices': choices,
        'coverage': {'eligible_count': len(eligible), 'validated_count': len(items),
                     'unresolved_item_ids': [row['item_id'] for row in eligible if not row['options_complete']],
                     'served_menu_complete': bool(eligible) and len(items) == len(eligible),
                     'restaurant_complete': False},
    }


def classify(exc):
    if isinstance(exc, OwnerError):
        return exc.code
    if isinstance(exc, ProxyVerificationError):
        return 'proxy_verification_error'
    if isinstance(exc, requests.RequestException):
        return 'browser_transport_error'
    if isinstance(exc, InteractionError):
        return 'native_interaction_failed'
    if isinstance(exc, KeyboardInterrupt):
        return 'interrupted'
    return 'capture_evidence_error'


def browser_preflight(client, args):
    try:
        require_capture_proxy(client.proxy, 'Owner website capture')
    except RuntimeError:
        raise OwnerError('proxy_configuration_required') from None
    if args.proxy_kind not in ('static', 'datacenter'):
        raise OwnerError('datacenter_proxy_required')
    response = requests.get(args.server.rstrip('/') + '/health', timeout=5)
    response.raise_for_status()
    health = response.json()
    if health.get('backend') != 'official-camoufox':
        raise OwnerError('official_backend_unavailable')
    if type(health.get('headless')) is not bool:
        raise OwnerError('official_backend_unavailable')
    if args.require_headed and health['headless']:
        raise OwnerError('headed_backend_required')
    if client.current_tab() is not None:
        raise OwnerError('profile_already_in_use')
    return health['headless']


def capture(args, *, client=None, after_stage=None):
    target_url = storefront_url(args.url)
    if args.order_mode != 'pickup':
        raise OwnerError('unsupported_order_mode')
    if args.pickup_at not in (None, 'asap'):
        instant(args.pickup_at)
    output = Path(args.output)
    run_id = native_id(args.run_id or uuid.uuid4().hex)
    report = {
        'schema_version': SCHEMA_VERSION, 'provider': PROVIDER, 'run_id': run_id,
        'target_key': args.target_key or target_url, 'target_url': target_url,
        'expected_street': args.street, 'expected_city': args.city,
        'requested_pickup_at': args.pickup_at, 'started_at': now(),
        'status': 'running', 'validated_count': 0, 'attempts': [],
    }
    attempt_path = sibling(output, '.attempt.json')
    checkpoint_path = sibling(output, '.checkpoint.json')
    if args.limit_items < 0:
        raise OwnerError('invalid_capture_limits')
    catalog = fulfillment = browser = reusable = None
    with capture_lock(sibling(output, '.lock')):
        def persist():
            atomic_json(attempt_path, report)

        def attempt():
            nonlocal browser, catalog, fulfillment
            browser = None
            tab = None
            try:
                destination = EGRESS_URLS[0] if reusable else entry_url(target_url)
                tab = client.open_tab(destination, args.latitude, args.longitude, args.timezone)
                if client.route_verified is not True:
                    raise OwnerError('proxy_verification_error')
                report['egress'] = client.egress_evidence
                if reusable:
                    report['source'] = reusable['receipt']['source']
                    return {'receipt': reusable['receipt'], 'native_state': reusable['native_evidence']}, None
                browser = OwnerBrowser(client, tab, target_url)
                location, observed, native_state = browser.prepare(address=args.street, city=args.city,
                    location_id=args.location_id, pickup_at=args.pickup_at)
                source = browser.source()
                if source.get('error'):
                    raise OwnerError('unsupported_source_schema', source['error'])
                report['source'] = source_artifact(output, source)
                catalog = parse_menu(source, location=location, menu_id=args.menu_id, requested_url=target_url)
                fulfillment = verify_fulfillment(observed, catalog['identity'],
                                                  args.pickup_at if args.pickup_at != 'asap' else None)
                if args.pickup_at == 'asap' and fulfillment['kind'] != 'asap':
                    raise OwnerError('pickup_time_mismatch')
                receipt = bulk_receipt(identity=catalog['identity'], fulfillment=fulfillment,
                                       source=report['source'], acquired_at=now())
                return {'receipt': receipt, 'native_state': native_state}, None
            except (OwnerError, requests.RequestException, ProxyVerificationError, InteractionError) as exc:
                if browser and browser.last_source and not report.get('source'):
                    report['rejected_source'] = source_artifact(output, browser.last_source)
                if browser and browser.last_state:
                    report['last_native_state'] = browser.last_state
                return None, exc
            finally:
                if getattr(browser, 'bot_check_wait_s', None) is not None:
                    report['bot_check_wait_s'] = browser.bot_check_wait_s
                if tab is not None:
                    client.close_tab(tab, strict=True)

        def describe(packet):
            error = packet[1]
            if not error:
                return {'outcome': 'success', 'retryable': False}
            result = {'outcome': 'failure', 'kind': classify(error),
                      'retryable': isinstance(error, requests.RequestException)}
            if isinstance(error, OwnerError):
                result['detail'] = str(error)
            if isinstance(error, requests.HTTPError) and error.response is not None:
                result['http_status'] = error.response.status_code
                result['retryable'] = result['http_status'] in (429, 500, 502, 503, 504)
            return result

        def remember(packet, diagnostics):
            report['attempts'] = diagnostics
            persist()

        last_attempt = load_checkpoint(attempt_path)
        persist()
        try:
            previous = load_checkpoint(checkpoint_path, schema_version=SCHEMA_VERSION, fields={'receipt': dict})
            validation = dict(output=output, target_key=report['target_key'], target_url=target_url,
                              address=args.street, city=args.city, requested=args.pickup_at,
                              location_id=args.location_id, menu_id=args.menu_id, age_hours=args.max_age_hours)
            prior_incomplete = last_attempt and (last_attempt.get('status') in ('staged', 'interrupted')
                or last_attempt.get('failure_kind') in TRANSPORT_FAILURES)
            if previous and prior_incomplete and args.pickup_at not in (None, 'asap'):
                try:
                    catalog = validate_stage(previous, **validation)
                except OwnerError as error:
                    if error.code != 'stale_evidence':
                        raise
                else:
                    reusable = previous
                    fulfillment = reusable['receipt']['fulfillment']
            if client is None:
                client = CamoufoxRestClient(args.server, args.profile or 'owner-' + run_id)
            report['headless'] = browser_preflight(client, args)
            captured = run_capture(attempt, describe, remember, max_attempts=2, pacing=Pacing({'retry': 1})).value
            value, error = captured
            if error:
                raise error
            eligible = set(catalog['eligible_item_ids'])
            stage = {
                'schema_version': SCHEMA_VERSION, 'source_schema': SOURCE_SCHEMA,
                'target_key': report['target_key'], 'requested_pickup_at': args.pickup_at,
                'run_id': run_id, 'receipt': value['receipt'], 'native_evidence': value['native_state'],
                'egress': report['egress'], 'eligible_count': len(eligible),
                'validated_option_count': sum(item['item_id'] in eligible and item['options_complete']
                                              for item in catalog['items']),
            }
            if reusable:
                stage['source_egress'] = reusable.get('source_egress', reusable['egress'])
                report['replayed_stage'] = True
            catalog = validate_stage(stage, **validation)
            report['reused_stage'] = bool(previous and work_matches(previous, stage, args.max_age_hours))
            atomic_json(checkpoint_path, stage)
            stage_ref = atomic_json(output.parent / 'receipts' / (run_id + '.json'), stage)
            report.update(receipt=stage['receipt'], native_evidence=stage['native_evidence'],
                          stage=stage_ref, status='staged')
            persist()
            if after_stage:
                after_stage()
            payload = selected_output(catalog, args.limit_items, args.item_slug)
            if not payload['items']:
                raise OwnerError('no_validated_items')
            report['validated_count'] = payload['coverage']['validated_count']
            report['eligible_count'] = payload['coverage']['eligible_count']
            report['status'] = 'complete' if payload['coverage']['served_menu_complete'] else 'partial'
            observe(output, report, catalog=catalog, fulfillment=fulfillment)
            report['publication'] = atomic_json(output, {
                'schema_version': SCHEMA_VERSION, 'source_schema': SOURCE_SCHEMA, 'provider': PROVIDER,
                'run_id': run_id, 'receipt': value['receipt'], 'fulfillment': fulfillment,
                'selection': {'limit_items': args.limit_items, 'item_slug': args.item_slug}, **payload,
            })
            report['finished_at'] = now()
            persist()
            return 0
        except (OwnerError, requests.RequestException, ProxyVerificationError, InteractionError,
                OSError, ValueError, KeyError, TypeError, KeyboardInterrupt) as exc:
            report.update(status='interrupted' if isinstance(exc, KeyboardInterrupt) else 'failed',
                          failure_kind=classify(exc), finished_at=now())
            if isinstance(exc, OwnerError):
                report['failure_detail'] = str(exc)
            persist()
            observe(output, report, catalog=catalog, fulfillment=fulfillment, failed=True)
            return 130 if isinstance(exc, KeyboardInterrupt) else 2


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('url')
    p.add_argument('--street', required=True)
    p.add_argument('--city', required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--order-mode', default='pickup')
    p.add_argument('--pickup-at')
    p.add_argument('--location-id')
    p.add_argument('--menu-id')
    p.add_argument('--limit-items', type=int, default=0, help='0 publishes every validated item')
    p.add_argument('--max-age-hours', type=float, default=24)
    p.add_argument('--item-slug')
    p.add_argument('--target-key')
    p.add_argument('--run-id')
    p.add_argument('--proxy-kind', choices=('static', 'datacenter'))
    p.add_argument('--server', default=SERVER)
    p.add_argument('--profile')
    p.add_argument('--require-headed', action='store_true', help='reject a headless browser service')
    p.add_argument('--latitude', type=float, default=42.25)
    p.add_argument('--longitude', type=float, default=-83.11)
    p.add_argument('--timezone', default='America/Detroit')
    return p


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def main():
    args = parser().parse_args()
    if args.limit_items < 0:
        raise SystemExit('--limit-items must be nonnegative')
    signal.signal(signal.SIGTERM, interrupt)
    return capture(args)


if __name__ == '__main__':
    raise SystemExit(main())
