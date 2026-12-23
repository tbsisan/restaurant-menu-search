#!/usr/bin/env python3
"""Capture a scoped ChowNow bulk pickup menu with official Camoufox REST."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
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
from chownow_daypart import (assess_chownow_dayparting, chownow_slice_identity, covered_canonical_windows,
                             graph_inventory_signature, graphs_differ, plan_chownow_daypart_probes,
                             publish_merged_chownow_slice, update_probe_state_and_republish)
from chownow_menu_data import parse_menu, selected_output, verify_native_cards
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, atomic_write, capture_lock, load_checkpoint, read_artifact
from menu_daypart_merge import ledger_path, read_ledger
from menu_daypart_policy import DEFAULT_POLICY, collect_paired_daypart_assessments, format_utc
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


def _load_observations_safe(output):
    path = side(output, 'observations')
    try:
        return json.loads(path.read_text(encoding='utf-8')) if path.exists() else None
    except (OSError, ValueError):
        return None


def _save_assessment_sidecar(output, assessment, *, identity, target_key_value, sweep_summary=None):
    payload = {
        **assessment.to_dict(),
        'target_key': target_key_value,
        'identity': {
            k: identity.get(k)
            for k in ('company_id', 'location_id', 'name', 'street', 'city', 'state', 'timezone', 'url')
            if isinstance(identity, dict) and k in identity
        },
    }
    if sweep_summary is not None:
        payload['sweep_summary'] = sweep_summary
    return atomic_json(side(output, 'daypart-assessment'), payload)


def sweep_chownow_dayparts(
    *,
    args,
    output,
    run_id,
    report,
    browser,
    headers,
    identity,
    capability,
    restaurant_source,
    initial_receipt,
    initial_graph,
    initial_slice_id,
    initial_accepted_local,
    initial_assessment,
    policy=DEFAULT_POLICY,
):
    """Sweep minimal open scheduled ChowNow pickup slots in the active verified tab and merge slices."""
    scope = {'provider': PROVIDER, 'restaurant_id': args.target_key, 'order_mode': 'pickup'}
    now_utc = aware(initial_receipt['finished_at'])
    slices_dir = output.parent / 'daypart-slices'

    slug = getattr(args, 'restaurant_slug', None)
    ms_root = getattr(args, 'menu_scraping_root', None) or (Path(__file__).resolve().parents[1] / 'menu-scraping')
    paired = collect_paired_daypart_assessments(slug, menu_scraping_root=ms_root, order_mode='pickup') if slug else []

    existing_ledger = read_ledger(ledger_path(output), scope=scope)
    cached_probe = (existing_ledger or {}).get('probe_state') or None
    existing_slices = (existing_ledger or {}).get('slices') or {}

    plan = plan_chownow_daypart_probes(
        chownow_assessment=initial_assessment,
        pickup_capability=capability,
        reference_now=now_utc,
        timezone_name=identity['timezone'],
        restaurant_source=restaurant_source,
        paired_assessments=paired,
        initial_accepted_local=initial_accepted_local,
        cached_probe_state=cached_probe,
        existing_slices=existing_slices,
        policy=policy,
    )

    observed_menu_ids = [initial_graph['menu_id']]
    initial_sig = graph_inventory_signature(initial_graph)
    probed_window_ids = list(plan['windows'].get('covered_by_initial') or covered_canonical_windows(initial_accepted_local))
    windows_with_delta = []
    if plan['action'] == 'probe_deferred_horizon_windows' and isinstance(cached_probe, dict):
        probed_window_ids = list(dict.fromkeys([*(cached_probe.get('probed_window_ids') or []), *probed_window_ids]))
        windows_with_delta = list(cached_probe.get('windows_with_delta') or [])
    elif plan['action'] == 'fresh_probe_cached' and isinstance(cached_probe, dict):
        probed_window_ids = list(dict.fromkeys([*(cached_probe.get('probed_window_ids') or []), *probed_window_ids]))
        windows_with_delta = list(cached_probe.get('windows_with_delta') or [])

    windows_captured = []
    picker_unavailable = []
    errors = []
    latest_merged = None
    egress = initial_receipt.get('source_egress') or report.get('egress') or {}

    if plan['action'] in ('probe_scheduled_windows', 'probe_deferred_horizon_windows') and browser is not None:
        for win in plan['windows']['runnable']:
            wid = win['window_id']
            try:
                win_ctx = browser.select_scheduled_slot(
                    identity=identity,
                    pickup=capability,
                    source=restaurant_source,
                    token=win['token'],
                    range_start_min=win.get('range_start_min'),
                    range_end_min=win.get('range_end_min'),
                )
                before = browser.state()
                actual_token = win_ctx['token']
                url = api_url(identity, menu=True, token=actual_token)
                data = browser.get(url, headers)
                menu_packet = browser.last_packet
                win_source_ref = save_body(output, menu_packet['body'])
                validate_request(identity, menu_packet['request'], actual_token)
                verify_native(before, identity, 'scheduled', actual_token)
                win_graph = parse_menu(data)
                if hasattr(browser, 'wait_for_native_cards'):
                    after = browser.wait_for_native_cards(data, win_graph, expected_when=before['when'])
                else:
                    after = browser.state()
                    verify_native_cards(data, win_graph, after['cards'])
                verify_native(after, identity, 'scheduled', actual_token)
                if before['when'] != after['when']:
                    raise ChowNowError('pickup_time_mismatch', 'changed during window acquisition')

                win_receipt = {
                    'acquisition_id': f'{run_id}-{wid}',
                    'identity': identity,
                    'context': win_ctx,
                    'menu_id': win_graph['menu_id'],
                    'request': menu_packet['request'],
                    'source': win_source_ref,
                    'source_egress': egress,
                    'started_at': menu_packet['started_at'],
                    'finished_at': menu_packet['finished_at'],
                    'native_before': before,
                    'native_after': after,
                    'pickup_capability': capability,
                }
                win_stage = {
                    'schema_version': SCHEMA_VERSION,
                    'source_schema': SOURCE_SCHEMA,
                    'target_key': args.target_key,
                    'requested': win_ctx['accepted_at'],
                    'receipt': win_receipt,
                    'run_id': run_id,
                    'window_id': wid,
                }
                win_stage_ref = atomic_json(output.parent / 'receipts' / f'{run_id}-{wid}.json', win_stage)
                observation(output, report, win_receipt, win_graph, complete=True)

                win_value = selected_output(win_graph, 0)
                win_doc = {
                    'provider': PROVIDER,
                    'order_mode': 'pickup',
                    'schema_version': SCHEMA_VERSION,
                    'run_id': run_id,
                    'source_schema': SOURCE_SCHEMA,
                    'stage': win_stage_ref,
                    'limit_items': 0,
                    **win_value,
                }
                if win_graph['menu_id'] not in observed_menu_ids:
                    observed_menu_ids.append(win_graph['menu_id'])

                diff = graphs_differ(initial_sig, graph_inventory_signature(win_graph))
                for covered_id in win.get('covers_window_ids') or [wid]:
                    if covered_id not in probed_window_ids:
                        probed_window_ids.append(covered_id)
                if diff['has_delta'] and wid not in windows_with_delta:
                    windows_with_delta.append(wid)

                latest_merged, _, _ = publish_merged_chownow_slice(
                    output,
                    scope=scope,
                    slice_id=win['slice_id'],
                    kind='window',
                    label=win['label'],
                    document=win_doc,
                    observed_at=win_receipt['finished_at'],
                    complete=bool(win_value['coverage']['served_menu_complete']),
                    slices_dir=slices_dir,
                    scheduled_for={
                        'token': actual_token,
                        'accepted_at': win_ctx['accepted_at'],
                        'local_date': win['local_date'],
                        'local_start': actual_token[8:10] + ':' + actual_token[10:12],
                        'weekday': win['weekday'],
                        'timezone': identity['timezone'],
                        'snapped': bool(win_ctx.get('snapped')),
                    },
                    menu_ids=[win_graph['menu_id']],
                    stage_ref=win_stage_ref,
                    restaurant_complete=False,
                    policy=policy,
                )
                windows_captured.append({
                    'window_id': wid,
                    'covers_window_ids': list(win.get('covers_window_ids') or [wid]),
                    'slice_id': win['slice_id'],
                    'token': actual_token,
                    'menu_id': win_graph['menu_id'],
                    'item_count': len(win_value['items']),
                    'has_delta': diff['has_delta'],
                    'added_categories': diff['added_categories'],
                    'removed_categories': diff['removed_categories'],
                    'stage': win_stage_ref,
                })
            except ChowNowError as err:
                if err.code == 'pickup_time_unavailable':
                    picker_unavailable.append({'window_id': wid, 'token': win['token'], 'reason': str(err)})
                else:
                    errors.append({'window_id': wid, 'token': win['token'], 'reason': err.code, 'detail': str(err)})
            except (requests.RequestException, InteractionError, ValueError, KeyError, TypeError) as err:
                errors.append({'window_id': wid, 'token': win['token'], 'reason': failure(err), 'detail': str(err)})

    remaining_deferred = list(plan['windows'].get('deferred_horizon') or [])
    for skipped in picker_unavailable:
        remaining_deferred.append({
            'window_id': skipped['window_id'],
            'reason': 'picker_time_unavailable',
            'token': skipped['token'],
        })
    all_open_probed = bool(
        plan['action'] in (
            'probe_scheduled_windows',
            'probe_deferred_horizon_windows',
            'initial_covers_all_open_windows',
            'fresh_probe_cached',
        )
        and not remaining_deferred
        and not errors
    )
    exempt_no_dp = plan['action'] == 'skip_proven_no_dayparting'
    restaurant_complete = bool(all_open_probed or exempt_no_dp)

    history = _load_observations_safe(output)
    final_assessment = assess_chownow_dayparting(
        graph=latest_merged or initial_graph,
        pickup_capability=capability,
        restaurant_source=restaurant_source,
        history=history,
        observed_menu_ids=observed_menu_ids,
        windows_with_delta=windows_with_delta,
        probed_window_ids=sorted(set(probed_window_ids)),
        all_open_windows_probed=all_open_probed,
        observed_at=iso_now(),
    )
    has_dayparting = bool(
        final_assessment.verdict == 'confirmed_dayparting'
        or any(a.verdict == 'confirmed_dayparting' for a in paired)
    )
    recheck_days = policy.dayparting_recheck_days if has_dayparting else policy.no_dayparting_recheck_days
    now_done = datetime.now(timezone.utc)
    probe_state = {
        'last_probed_at': (
            (cached_probe or {}).get('last_probed_at', format_utc(now_done))
            if plan['action'] == 'fresh_probe_cached'
            else format_utc(now_done)
        ),
        'last_evaluated_at': format_utc(now_done),
        'action': plan['action'],
        'reason': plan['reason'],
        'order_ahead_available': bool(plan.get('order_ahead_available')),
        'proof_providers': list(plan.get('proof_providers') or []),
        'has_dayparting': has_dayparting,
        'all_open_windows_probed': all_open_probed,
        'restaurant_complete': restaurant_complete,
        'probed_window_ids': sorted(set(probed_window_ids)),
        'windows_captured': windows_captured,
        'windows_with_delta': sorted(set(windows_with_delta)),
        'distinct_menu_ids': observed_menu_ids,
        'pruned_closed': list(plan['windows'].get('pruned_closed') or []),
        'deferred_horizon': remaining_deferred,
        'picker_unavailable': picker_unavailable,
        'next_recheck_at': format_utc(now_done + timedelta(days=recheck_days)),
        'paired_summary': [
            {'provider': a.provider, 'tier': a.tier, 'verdict': a.verdict, 'observed_at': a.observed_at}
            for a in paired
        ],
        'errors': errors,
    }
    merged_doc, pub_receipt, _ = update_probe_state_and_republish(
        output,
        scope=scope,
        primary_slice_id=initial_slice_id,
        probe_state=probe_state,
        restaurant_complete=restaurant_complete,
        assessment=final_assessment,
        policy=policy,
    )
    return merged_doc, pub_receipt, probe_state, final_assessment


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
    tab = browser = graph = receipt = headers_ref = None
    observed = False

    def save():
        atomic_json(attempt_path, report)

    def attempt():
        nonlocal browser, tab, headers_ref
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
            headers_ref = headers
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
            single_doc = {
                'provider': PROVIDER, 'order_mode': 'pickup', 'schema_version': SCHEMA_VERSION, 'run_id': run_id,
                'source_schema': SOURCE_SCHEMA, 'stage': report['stage'], 'limit_items': args.limit_items, **value,
            }
            restaurant_source = getattr(browser, 'last_restaurant', None)
            history = _load_observations_safe(output)
            assessment = assess_chownow_dayparting(
                graph=graph,
                pickup_capability=receipt.get('pickup_capability'),
                restaurant_source=restaurant_source,
                history=history,
                observed_at=receipt['finished_at'],
            )
            sweep_flag = getattr(args, 'sweep_dayparts', None)
            sweep_enabled = bool(
                args.limit_items == 0
                and (sweep_flag if sweep_flag is not None else (args.pickup_at is None))
            )
            explicit_slice_id = getattr(args, 'daypart_slice_id', None)
            use_daypart_ledger = bool(
                args.limit_items == 0
                and (sweep_enabled or explicit_slice_id or ledger_path(output).exists())
            )
            if use_daypart_ledger:
                dp_scope = {'provider': PROVIDER, 'restaurant_id': args.target_key, 'order_mode': 'pickup'}
                init_sid, init_kind, init_label, init_sched, init_local = chownow_slice_identity(
                    receipt,
                    explicit_slice_id=explicit_slice_id,
                    explicit_kind=getattr(args, 'daypart_slice_kind', None),
                    explicit_label=getattr(args, 'daypart_slice_label', None),
                )
                merged_doc, pub_receipt, _ = publish_merged_chownow_slice(
                    output,
                    scope=dp_scope,
                    slice_id=init_sid,
                    kind=init_kind,
                    label=init_label,
                    document=single_doc,
                    observed_at=receipt['finished_at'],
                    complete=bool(value['coverage']['served_menu_complete']),
                    slices_dir=output.parent / 'daypart-slices',
                    scheduled_for=init_sched,
                    menu_ids=[graph['menu_id']],
                    stage_ref=report['stage'],
                    restaurant_complete=False,
                    assessment=assessment,
                )
                sweep_summary = None
                if sweep_enabled:
                    merged_doc, pub_receipt, sweep_summary, assessment = sweep_chownow_dayparts(
                        args=args,
                        output=output,
                        run_id=run_id,
                        report=report,
                        browser=browser,
                        headers=headers_ref or receipt['request']['headers'],
                        identity=receipt['identity'],
                        capability=receipt['pickup_capability'],
                        restaurant_source=restaurant_source,
                        initial_receipt=receipt,
                        initial_graph=graph,
                        initial_slice_id=init_sid,
                        initial_accepted_local=init_local,
                        initial_assessment=assessment,
                    )
                    report['daypart_sweep'] = sweep_summary
                report['daypart_assessment'] = _save_assessment_sidecar(
                    output, assessment, identity=receipt['identity'], target_key_value=args.target_key,
                    sweep_summary=sweep_summary,
                )
                report['publication'] = pub_receipt
                final_coverage = merged_doc['coverage']
                report.update(
                    status='complete' if final_coverage['served_menu_complete'] else 'partial',
                    validated_count=final_coverage['validated_count'],
                    restaurant_complete=bool(final_coverage.get('restaurant_complete')),
                    finished_at=iso_now(),
                )
            else:
                report['daypart_assessment'] = _save_assessment_sidecar(
                    output, assessment, identity=receipt['identity'], target_key_value=args.target_key,
                )
                report['publication'] = atomic_json(output, single_doc)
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
    main.add_argument('--sweep-dayparts', action=argparse.BooleanOptionalAction, default=None,
                      help='Sweep minimal open scheduled pickup windows in one session (default: auto when --pickup-at is unset and --limit-items is 0)')
    main.add_argument('--restaurant-slug', default=None,
                      help='Optional restaurant slug for Tier-A paired-provider no-dayparting short-circuit checks')
    main.add_argument('--menu-scraping-root', type=Path, default=None,
                      help='Root directory of saved menu-scraping artifacts for paired-provider checks')
    main.add_argument('--daypart-slice-id', default=None,
                      help='Optional explicit daypart slice ID for the shared daypart ledger')
    main.add_argument('--daypart-slice-kind', choices=('menu', 'window', 'full_catalog', 'live'), default=None)
    main.add_argument('--daypart-slice-label', default=None)
    return main


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(capture(parser().parse_args()))
