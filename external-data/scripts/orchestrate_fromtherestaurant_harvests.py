#!/usr/bin/env python3
"""Opt-in FOX Ordering worker adapter for the shared menu harvest fleet."""
from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import signal
import subprocess
import sys
import uuid

from camoufox_rest_client import CamoufoxRestClient
from fromtherestaurant_contract import FoxError, FoxTarget, PROVIDER, iid
from fromtherestaurant_data import catalog
from fromtherestaurant_lifecycle import artifact_html, context_fresh, coverage, fresh, validated_receipts
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint, read_artifact
from menu_harvest_orchestrator_core import HarvestProvider, iso
from menu_observation_history import digest
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_fromtherestaurant_menu import BROWSER_FAILURES, DEFAULT_AGE, DEFAULT_SERVER, capture, interrupt, side
from scrape_network_policy import require_resolved_route

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT_DIR = ROOT / 'external-data/menu-scraping/fromtherestaurant'
DEFAULT_TARGETS = ROOT / 'external-data/menu-scraping/fromtherestaurant-targets.json'


def discover(path):
    document = json.loads(Path(path).read_text())
    if document.get('provider') != PROVIDER or document.get('schema_version') != 1:
        raise FoxError('invalid_target_manifest')
    targets = {}
    for record in document['targets']:
        target = FoxTarget(**{key: record[key] for key in ('url', 'name', 'street', 'city', 'postal_code')})
        previous = targets.setdefault(target.key, target)
        if previous != target:
            raise FoxError('conflicting_target_manifest', target.key)
    return list(targets.values())


def output_path(root, target, requested):
    return Path(root) / 'pickup' / (digest([target.key, requested]) + '.json')


def metrics(output, target, *, requested, age=DEFAULT_AGE, run_id=None):
    result = {'state': 'missing', 'accepted': False, 'successful': 0, 'preview_details': 0,
              'menu_complete': False, 'batch_complete': False, 'latest_attempt': None,
              'failure_kind': None, 'unproductive': False, 'target_failure': None}
    try:
        report = load_checkpoint(side(output, 'attempt'))
        if report is None:
            return result
        if report['target'] != asdict(target) or report['requested'] != requested:
            raise FoxError('invalid_receipt_scope')
        result.update(state=report['status'], latest_attempt=report, failure_kind=report.get('failure_kind'),
                      preview_details=report.get('preview_details', 0))
        context = report.get('context', {})
        work_state = load_checkpoint(side(output, 'checkpoint'), schema_version=1, fields={'streams': dict})
        work = work_state['streams'].get(digest([asdict(target), context, report.get('source_schema')])) if work_state else None
        accepted = {}
        if work and context.get('mode') == 'pickup':
            accepted = validated_receipts(output, work, work['catalog'], target, context, age)
            result['successful'] = len(accepted)
        if report['status'] in ('partial', 'complete') and (run_id is None or report['run_id'] == run_id):
            if not fresh(report['finished_at'], age) or not context_fresh(context):
                result['state'] = 'stale'
                return result
            if not work:
                raise FoxError('missing_checkpoint')
            publication = json.loads(read_artifact(report['publication']))
            if (publication['run_id'] != report['run_id'] or publication['context'] != context
                    or publication['target'] != asdict(target) or publication['catalog'] != work['catalog']
                    or publication['bookend_artifact'] != work['bookend_artifact']):
                raise FoxError('invalid_publication')
            initial = catalog(artifact_html(work['catalog_artifact'], output), target.url, target)
            final = catalog(artifact_html(work['bookend_artifact'], output), target.url, target)
            if initial != final or initial != work['catalog']:
                raise FoxError('invalid_catalog_bookends')
            if set(publication['details']) - set(accepted):
                result['state'] = 'stale'
                return result
            if publication['details'] != accepted:
                raise FoxError('invalid_publication')
            eligible = [key for key, row in initial['items'].items() if row['availability'] != 'disabled']
            summary = coverage(work, eligible, accepted)
            if summary != publication['coverage']:
                raise FoxError('invalid_publication')
            result.update(accepted=True, **summary)
    except (OSError, ValueError, TypeError, KeyError):
        result.update(state='damaged', failure_kind='evidence_invalid')
    kind = result['failure_kind']
    if kind in BROWSER_FAILURES:
        result['unproductive'] = True
    elif kind and kind not in ('interrupted', 'source_transient', 'route_configuration_error'):
        result['target_failure'] = {'reason': kind}
    return result


def add_options(parser):
    parser.add_argument('--fromtherestaurant-targets', type=Path, default=DEFAULT_TARGETS)
    parser.add_argument('--fromtherestaurant-max-age-hours', type=float, default=DEFAULT_AGE)
    parser.add_argument('--fromtherestaurant-detail-limit', type=int, default=1)
    parser.add_argument('--fromtherestaurant-item-id')
    parser.add_argument('--fromtherestaurant-pickup-at')
    parser.add_argument('--fromtherestaurant-server', default=DEFAULT_SERVER)
    parser.add_argument('--fromtherestaurant-require-headed', action='store_true')


def execute_worker(args):
    signal.signal(signal.SIGTERM, interrupt)
    target = FoxTarget(**json.loads(args.target_json))
    try:
        route = resolve_profile(json.loads(args.pool.read_text()), json.loads(args.profile_map.read_text()),
                                args.profile, load_export_file(args.secrets))
        require_resolved_route(route, 'FromTheRestaurant worker')
        kind = route['CAMOFOX_PROXY_KIND']
        if kind not in ('static', 'datacenter'):
            raise FoxError('datacenter_proxy_required')
        proxy = {key: route['CAMOFOX_PROXY_' + key.upper()] for key in ('host','port','username','password')}
    except (OSError, ValueError, KeyError, RuntimeError):
        with capture_lock(str(args.output) + '.lock'):
            atomic_json(side(args.output, 'attempt'), {'schema_version': 1, 'provider': PROVIDER,
                'target': asdict(target), 'requested': args.pickup_at, 'run_id': args.run_id,
                'status': 'failed', 'failure_kind': 'route_configuration_error',
                'started_at': iso(), 'finished_at': iso()})
        code = 2
    else:
        client = CamoufoxRestClient(args.server, args.profile, proxy, geo_mode='explicit-wins')
        try:
            code = capture(target, args.output, client, proxy_kind=kind, run_id=args.run_id,
                           item_id=args.item_id, requested=args.pickup_at, limit=args.limit,
                           age=args.age, require_headed=args.require_headed, mean=args.mean)
        except KeyboardInterrupt:
            code = 130
        except (OSError, RuntimeError, ValueError) as error:
            print(f'FOX worker failed: {type(error).__name__}', flush=True)
            code = 2
    result = metrics(args.output, target, requested=args.pickup_at, age=args.age, run_id=args.run_id)
    result.pop('latest_attempt')
    if code == 0 and not result['accepted']:
        code = 2
    atomic_json(args.done_file, {'finished_at': iso(), 'exit_code': code, 'metrics': result,
                                'unproductive': result['unproductive'], 'target_failure': result['target_failure']})
    return code


def launch(profile, target, mode, mean, state, args):
    run_id = uuid.uuid4().hex
    job_id = run_id[:12]
    output = output_path(args.output_dir, target, args.fromtherestaurant_pickup_at)
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log, done = (args.log_dir / f'{job_id}.{suffix}' for suffix in ('log', 'done.json'))
    flags = {'profile': profile, 'target-json': json.dumps(asdict(target)), 'output': output,
             'done-file': done, 'run-id': run_id, 'pool': args.pool, 'profile-map': args.profile_map,
             'secrets': args.secrets, 'pickup-at': args.fromtherestaurant_pickup_at,
             'age': args.fromtherestaurant_max_age_hours, 'limit': args.fromtherestaurant_detail_limit,
             'item-id': args.fromtherestaurant_item_id, 'server': args.fromtherestaurant_server, 'mean': mean}
    command = [sys.executable, str(Path(__file__).resolve())]
    if args.fromtherestaurant_require_headed:
        command.append('--require-headed')
    for flag, value in flags.items():
        if value is not None:
            command.extend(['--' + flag, str(value)])
    with log.open('w') as handle:
        child = subprocess.Popen(command, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
    job = {'job_id': job_id, 'run_id': run_id, 'pid': child.pid, 'profile_id': profile,
           'target_key': target.key, 'target_name': target.name, 'city': target.city, 'mode': mode,
           'mean_per_section': mean, 'started_at': iso(), 'output': str(output),
           'log': str(log), 'done_file': str(done), 'status': 'running'}
    state['jobs'][job_id] = job
    return job


def provider_adapter(args):
    age = args.fromtherestaurant_max_age_hours
    requested = args.fromtherestaurant_pickup_at
    if args.run and not args.status and not args.once:
        raise FoxError('development_requires_once')
    if args.fromtherestaurant_detail_limit < 1 or not math.isfinite(age) or age <= 0:
        raise FoxError('invalid_capture_limits')
    if args.fromtherestaurant_item_id:
        iid(args.fromtherestaurant_item_id)

    def current(target):
        return metrics(output_path(args.output_dir, target, requested), target, requested=requested, age=age)

    def recent(targets, cooldown):
        clock = datetime.now(timezone.utc)
        return {target.key for target in targets if (r := current(target)['latest_attempt'])
                and clock - cooldown <= datetime.fromisoformat(r['started_at']) <= clock}

    def blocked(targets):
        if args.clear_blocked_work:
            return {}
        return {(target.key, 'pickup'): reason for target in targets if (reason := current(target)['target_failure'])}

    return HarvestProvider(PROVIDER, ('pickup',), lambda: discover(args.fromtherestaurant_targets),
        lambda targets: {(target.key, 'pickup') for target in targets if current(target)['menu_complete']},
        recent, lambda target, mode: output_path(args.output_dir, target, requested),
        lambda profile, target, mode, mean, state: launch(profile, target, mode, mean, state, args), blocked)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('profile', 'target-json', 'run-id', 'server'):
        parser.add_argument('--' + name, required=True)
    for name in ('output', 'done-file', 'pool', 'profile-map', 'secrets'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--age', type=float, required=True)
    parser.add_argument('--mean', type=float, required=True)
    parser.add_argument('--limit', type=int, required=True)
    parser.add_argument('--pickup-at')
    parser.add_argument('--item-id')
    parser.add_argument('--require-headed', action='store_true')
    return execute_worker(parser.parse_args())


if __name__ == '__main__':
    raise SystemExit(main())
