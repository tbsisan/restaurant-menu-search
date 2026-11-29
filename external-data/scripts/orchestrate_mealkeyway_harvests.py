#!/usr/bin/env python3
"""Opt-in MealKeyWay bulk capture adapter for the shared scheduler."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import signal
import subprocess
import sys
import uuid

from camoufox_rest_client import CamoufoxRestClient
from mealkeyway_contract import PROVIDER, MealKeywayError, aware, storefront
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint, read_artifact
from menu_harvest_orchestrator_core import HarvestProvider, iso
from menu_observation_history import digest
from menu_target_identity import address_index
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_mealkeyway_menu import DEFAULT_MAX_AGE, RETRYABLE, TRANSPORT, capture, interrupt, selection, side, validate_stage
from scrape_network_policy import require_resolved_route

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / 'external-data'
DEFAULT_OUTPUT_DIR = DATA / 'menu-scraping' / PROVIDER
DEFAULT_TARGETS = DATA / 'menu-scraping' / 'provider-discovery-state.jsonl'


@dataclass(frozen=True)
class Target:
    name: str
    city: str
    street: str
    ordering_url: str
    timezone: str = 'America/Detroit'
    latitude: float = 42.28
    longitude: float = -83.18

    @property
    def key(self):
        return storefront(self.ordering_url)['merchant_id']


def discover(path):
    if path.suffix == '.jsonl':
        with path.open() as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
    else:
        document = json.loads(path.read_text())
        if document.get('provider') != PROVIDER or not isinstance(document.get('targets'), list):
            raise ValueError('Expected MealKeyWay target manifest')
        rows = document['targets']
    candidates = []
    for row in rows:
        if row.get('result') in ('permanently_closed', 'temporarily_closed', 'resolution_failed'):
            continue
        try:
            scope = storefront(row.get('ordering_url') or row.get('pos_url'))
        except MealKeywayError:
            continue
        candidates.append((row, scope))
    addresses = address_index([row for row, _ in candidates], DATA)
    targets = {}
    for row, scope in candidates:
        street = row.get('street') or addresses.get(str(row.get('osm_id') or row.get('source_id') or ''))
        if not all(isinstance(v, str) and v.strip() for v in (street, row.get('name'), row.get('city'))):
            continue
        target = Target(row['name'], row['city'], street, scope['url'], row.get('timezone', 'America/Detroit'),
                        row.get('latitude', 42.28), row.get('longitude', -83.18))
        targets.setdefault(target.key, target)
    return list(targets.values())


def output_path(root, target, requested):
    return Path(root) / 'pickup' / (digest([target.key, requested]) + '.json')


def metrics(output, target, *, requested, age=DEFAULT_MAX_AGE, run_id=None):
    result = {'state': 'missing', 'accepted': False, 'published_count': 0, 'staged_count': 0,
              'menu_complete': False, 'latest_attempt': None,
              'failure_kind': None, 'unproductive': False, 'target_failure': None}
    try:
        report = load_checkpoint(side(output, 'attempt'))
        if report is None:
            return result
        if report.get('merchant_id') != target.key or report.get('requested') != requested:
            raise MealKeywayError('invalid_receipt_scope')
        result.update(state=report['status'], latest_attempt=report, failure_kind=report.get('failure_kind'),
                      staged_count=report.get('staged_count', 0))
        if result['state'] in ('partial', 'complete') and (run_id is None or report['run_id'] == run_id):
            published = json.loads(read_artifact(report['publication']))
            receipt = json.loads(read_artifact(report['receipt']))
            args = argparse.Namespace(url=target.ordering_url, street=target.street, city=target.city,
                                      timezone=target.timezone, output=output, pickup_at=requested, max_age_hours=age)
            graph = validate_stage(receipt, args)
            expected = selection(graph, published['limit_items'], receipt)
            if (published.get('run_id') != report['run_id'] or published.get('receipt') != report['receipt']
                    or not expected['items'] or any(published.get(key) != value for key, value in expected.items())):
                raise MealKeywayError('invalid_publication')
            result.update(accepted=True, published_count=len(published['items']),
                          menu_complete=published['coverage']['served_menu_complete'])
    except (ValueError, OSError, KeyError, TypeError) as error:
        if getattr(error, 'code', None) == 'stale_evidence':
            result.update(state='stale', staged_count=0)
        else:
            result.update(state='damaged', failure_kind='evidence_invalid')
    kind = result['failure_kind']
    if kind in TRANSPORT:
        result['unproductive'] = True
    elif kind and kind not in RETRYABLE | {'interrupted', 'pickup_unavailable'}:
        result['target_failure'] = {'reason': kind}
    return result


def add_options(parser):
    parser.add_argument('--mealkeyway-targets', type=Path, default=DEFAULT_TARGETS)
    parser.add_argument('--mealkeyway-pickup-at')
    parser.add_argument('--mealkeyway-max-age-hours', type=float, default=DEFAULT_MAX_AGE)
    parser.add_argument('--mealkeyway-limit-items', type=int, default=1)
    parser.add_argument('--mealkeyway-require-headed', action='store_true')


def worker(args):
    signal.signal(signal.SIGTERM, interrupt)
    target = Target(**json.loads(args.target_json))
    try:
        route = resolve_profile(json.loads(args.pool.read_text()), json.loads(args.profile_map.read_text()),
                                args.profile, load_export_file(args.secrets))
        require_resolved_route(route, 'MealKeyWay worker')
        kind = route['CAMOFOX_PROXY_KIND']
        if kind not in ('static', 'datacenter'):
            raise MealKeywayError('datacenter_proxy_required')
        proxy = {key: route['CAMOFOX_PROXY_' + key.upper()] for key in ('host', 'port', 'username', 'password')}
    except (OSError, ValueError, KeyError, RuntimeError):
        with capture_lock(args.output.with_name(args.output.name + '.lock')):
            atomic_json(side(args.output, 'attempt'), {'schema_version': 1, 'provider': PROVIDER,
                'merchant_id': target.key, 'requested': args.pickup_at, 'run_id': args.run_id,
                'status': 'failed', 'failure_kind': 'route_configuration_error',
                'started_at': iso(), 'finished_at': iso()})
        code = 2
    else:
        configured = argparse.Namespace(**{**vars(args), 'url': target.ordering_url, 'street': target.street,
            'city': target.city, 'timezone': target.timezone, 'latitude': target.latitude,
            'longitude': target.longitude, 'server': 'http://localhost:9377', 'order_mode': 'pickup',
            'proxy_kind': kind, 'limit_items': args.limit, 'max_age_hours': args.age})
        client = CamoufoxRestClient(configured.server, args.profile, proxy, geo_mode='explicit-wins')
        try:
            code = capture(configured, client=client)
        except KeyboardInterrupt:
            code = 130
        except (OSError, RuntimeError, ValueError) as error:
            print(f'MealKeyWay worker failed: {type(error).__name__}', flush=True)
            code = 2
    result = metrics(args.output, target, requested=args.pickup_at, age=args.age, run_id=args.run_id)
    result.pop('latest_attempt')
    if code == 0 and not result['accepted']:
        code = 2
    atomic_json(args.done_file, {'finished_at': iso(), 'exit_code': code, 'metrics': result,
                                'unproductive': result['unproductive'], 'target_failure': result['target_failure']})
    return code


def launch(profile, target, mode, _mean, state, args):
    run_id = uuid.uuid4().hex
    job_id = run_id[:12]
    output = output_path(args.output_dir, target, args.mealkeyway_pickup_at)
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log, done = (args.log_dir / f'{job_id}.{suffix}' for suffix in ('log', 'done.json'))
    flags = {'profile': profile, 'target-json': json.dumps(asdict(target)), 'output': output,
             'done-file': done, 'run-id': run_id, 'pool': args.pool, 'profile-map': args.profile_map,
             'secrets': args.secrets, 'pickup-at': args.mealkeyway_pickup_at,
             'age': args.mealkeyway_max_age_hours, 'limit': args.mealkeyway_limit_items}
    command = [sys.executable, str(Path(__file__).resolve())]
    if args.mealkeyway_require_headed:
        command.append('--require-headed')
    for flag, value in flags.items():
        if value is not None:
            command.extend(['--' + flag, str(value)])
    with log.open('w') as handle:
        child = subprocess.Popen(command, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
    job = {'job_id': job_id, 'run_id': run_id, 'pid': child.pid, 'profile_id': profile,
           'target_key': target.key, 'target_name': target.name, 'city': target.city, 'mode': mode,
           'started_at': iso(), 'output': str(output), 'log': str(log), 'done_file': str(done), 'status': 'running'}
    state['jobs'][job_id] = job
    return job


def provider_adapter(args):
    if args.run and not args.status and not args.once:
        raise MealKeywayError('development_requires_once')
    if args.mealkeyway_pickup_at not in (None, 'asap'):
        aware(args.mealkeyway_pickup_at)
    if args.mealkeyway_limit_items < 0 or not math.isfinite(args.mealkeyway_max_age_hours) or args.mealkeyway_max_age_hours <= 0:
        raise MealKeywayError('invalid_capture_limits')

    def current(target):
        return metrics(output_path(args.output_dir, target, args.mealkeyway_pickup_at), target,
                       requested=args.mealkeyway_pickup_at, age=args.mealkeyway_max_age_hours)

    def recent(targets, cooldown):
        clock = datetime.now(timezone.utc)
        return {target.key for target in targets if (report := current(target)['latest_attempt'])
                and clock - cooldown <= aware(report['started_at']) <= clock}

    def blocked(targets):
        if args.clear_blocked_work:
            return {}
        return {(target.key, 'pickup'): reason for target in targets if (reason := current(target)['target_failure'])}

    return HarvestProvider(PROVIDER, ('pickup',), lambda: discover(args.mealkeyway_targets),
        lambda targets: {(target.key, 'pickup') for target in targets if current(target)['menu_complete']},
        recent, lambda target, _mode: output_path(args.output_dir, target, args.mealkeyway_pickup_at),
        lambda profile, target, mode, mean, state: launch(profile, target, mode, mean, state, args), blocked)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('profile', 'target-json', 'run-id'):
        parser.add_argument('--' + name, required=True)
    for name in ('output', 'done-file', 'pool', 'profile-map', 'secrets'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--age', type=float, required=True)
    parser.add_argument('--limit', type=int, required=True)
    parser.add_argument('--pickup-at')
    parser.add_argument('--require-headed', action='store_true')
    return worker(parser.parse_args())


if __name__ == '__main__':
    raise SystemExit(main())
