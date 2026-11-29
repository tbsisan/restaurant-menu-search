#!/usr/bin/env python3
"""Opt-in Heartland adapter for the shared menu harvest scheduler."""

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
from heartland_browser import aware
from heartland_capture_state import DEFAULT_SETUP_AGE, DEFAULT_STOCK_AGE, publication_data, verify_receipt
from heartland_menu_data import HeartlandError, PROVIDER, storefront
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint, read_artifact
from menu_harvest_orchestrator_core import HarvestProvider, iso
from menu_observation_history import digest
from menu_target_identity import address_index
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_heartland_menu import SERVER, STALE, TRANSPORT, TRANSIENT, capture, interrupt, parser as capture_parser, side
from scrape_network_policy import require_resolved_route

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / 'external-data'
DEFAULT_OUTPUT_DIR = DATA / 'menu-scraping' / 'heartland'
DEFAULT_TARGETS = DATA / 'menu-scraping' / 'provider-discovery-state.jsonl'


@dataclass(frozen=True)
class Target:
    name: str
    city: str
    street: str
    ordering_url: str
    timezone: str = 'America/Detroit'
    latitude: float = 42.27
    longitude: float = -83.35

    @property
    def key(self):
        return storefront(self.ordering_url)['subdomain']


def discover(path):
    if path.suffix == '.jsonl':
        with path.open() as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
    else:
        document = json.loads(path.read_text())
        if document.get('provider') != PROVIDER or not isinstance(document.get('targets'), list):
            raise ValueError('Expected Heartland target manifest')
        rows = document['targets']
    candidates = []
    for row in rows:
        if row.get('result') in ('permanently_closed', 'temporarily_closed', 'resolution_failed'):
            continue
        try:
            identity = storefront(row.get('ordering_url') or row.get('pos_url'))
        except HeartlandError:
            continue
        candidates.append((row, identity))
    addresses = address_index([row for row, _ in candidates], DATA)
    targets = {}
    for row, identity in candidates:
        street = row.get('street') or addresses.get(str(row.get('osm_id') or row.get('source_id') or ''))
        if not all(isinstance(value, str) and value.strip() for value in (street, row.get('name'), row.get('city'))):
            continue
        target = Target(row['name'], row['city'], street, identity['url'], row.get('timezone', 'America/Detroit'),
                        row.get('latitude', 42.27), row.get('longitude', -83.35))
        targets.setdefault(target.key, target)
    return list(targets.values())


def output_path(root, target, requested):
    return Path(root) / 'pickup' / (digest([target.key, requested]) + '.json')


def metrics(output, target, *, requested, run_id=None, sample_item=None,
            setup_age=DEFAULT_SETUP_AGE, stock_age=DEFAULT_STOCK_AGE):
    result = {'state': 'missing', 'accepted': False, 'successful': 0, 'staged_count': 0,
              'menu_complete': False, 'restaurant_complete': False, 'latest_attempt': None,
              'failure_kind': None, 'unproductive': False, 'target_failure': None}
    try:
        report = load_checkpoint(side(output, 'attempt'))
        if report is None:
            return result
        if report.get('target_key') != target.key or report.get('requested') != requested:
            raise HeartlandError('invalid_receipt_scope')
        result.update(state=report['status'], latest_attempt=report, failure_kind=report.get('failure_kind'))
        verification = argparse.Namespace(output=output, street=target.street, city=target.city,
            timezone=target.timezone, pickup_at=requested, url=target.ordering_url,
            sample_item=sample_item, setup_age_hours=setup_age, stock_age_hours=stock_age)
        stage = (json.loads(read_artifact(report['stage'])) if report.get('stage') else
                 load_checkpoint(side(output, 'checkpoint')) if report.get('staged_count') else None)
        if stage:
            graph, stock = verify_receipt(stage, verification)
            result['staged_count'] = len(stage['matched'])
        if result['state'] in ('partial', 'complete') and (run_id is None or report['run_id'] == run_id):
            if not stage:
                raise HeartlandError('invalid_evidence_receipt')
            published = json.loads(read_artifact(report['publication']))
            if (published.get('run_id') != report['run_id'] or published.get('stage') != report.get('stage')
                    or not published.get('items')):
                raise HeartlandError('invalid_publication')
            expected = publication_data(stage, graph, stock, published['limit_items'])
            if any(published.get(key) != value for key, value in expected.items()):
                raise HeartlandError('invalid_publication')
            result.update(accepted=True, successful=len(expected['items']),
                          menu_complete=expected['coverage']['served_menu_complete'])
    except HeartlandError as error:
        if error.code in STALE:
            if result['state'] in ('partial', 'complete', 'staged', 'acquired'):
                result.update(state='stale')
        else:
            result.update(state='damaged', failure_kind='evidence_invalid')
    except (OSError, ValueError, KeyError, TypeError):
        result.update(state='damaged', failure_kind='evidence_invalid')
    failure = result['failure_kind']
    if failure in TRANSPORT:
        result['unproductive'] = True
    elif failure and failure not in TRANSIENT | {'interrupted', 'pickup_unavailable', 'pickup_time_mismatch'}:
        result['target_failure'] = {'reason': failure}
    return result


def add_options(parser):
    parser.add_argument('--heartland-targets', type=Path, default=DEFAULT_TARGETS)
    parser.add_argument('--heartland-pickup-at')
    parser.add_argument('--heartland-sample-item')
    parser.add_argument('--heartland-limit-items', type=int, default=1)
    parser.add_argument('--heartland-setup-age-hours', type=float, default=DEFAULT_SETUP_AGE)
    parser.add_argument('--heartland-stock-age-hours', type=float, default=DEFAULT_STOCK_AGE)
    parser.add_argument('--heartland-server', default=SERVER)
    parser.add_argument('--heartland-require-headed', action='store_true')


def worker(args):
    signal.signal(signal.SIGTERM, interrupt)
    target = Target(**json.loads(args.target_json))
    try:
        route = resolve_profile(json.loads(args.pool.read_text()), json.loads(args.profile_map.read_text()),
                                args.profile, load_export_file(args.secrets))
        require_resolved_route(route, 'Heartland worker')
        kind = route['CAMOFOX_PROXY_KIND']
        if kind not in ('static', 'datacenter'):
            raise HeartlandError('datacenter_proxy_required')
        proxy = {key: route['CAMOFOX_PROXY_' + key.upper()] for key in ('host', 'port', 'username', 'password')}
    except (OSError, ValueError, KeyError, RuntimeError):
        with capture_lock(args.output.with_name(args.output.name + '.lock')):
            atomic_json(side(args.output, 'attempt'), {'schema_version': 1, 'provider': PROVIDER,
                'target_key': target.key, 'url': target.ordering_url, 'requested': args.pickup_at,
                'run_id': args.run_id, 'status': 'failed', 'failure_kind': 'route_configuration_error',
                'started_at': iso(), 'finished_at': iso()})
        code = 2
    else:
        flags = {'street': target.street, 'city': target.city, 'timezone': target.timezone,
                 'latitude': target.latitude, 'longitude': target.longitude, 'output': args.output,
                 'run-id': args.run_id, 'proxy-kind': kind, 'pickup-at': args.pickup_at,
                 'sample-item': args.sample_item, 'server': args.server, 'limit-items': args.limit,
                 'setup-age-hours': args.setup_age, 'stock-age-hours': args.stock_age}
        cmd = [target.ordering_url]
        if args.require_headed:
            cmd.append('--require-headed')
        for flag, value in flags.items():
            if value is not None:
                cmd.extend(['--' + flag, str(value)])
        configured = capture_parser().parse_args(cmd)
        client = CamoufoxRestClient(args.server, args.profile, proxy, geo_mode='explicit-wins')
        try:
            code = capture(configured, client=client)
        except KeyboardInterrupt:
            code = 130
        except (OSError, RuntimeError, ValueError) as error:
            print(f'Heartland worker failed: {type(error).__name__}', flush=True)
            code = 2
    result = metrics(args.output, target, requested=args.pickup_at, run_id=args.run_id,
                     sample_item=args.sample_item, setup_age=args.setup_age, stock_age=args.stock_age)
    result.pop('latest_attempt')
    if code == 0 and not result['accepted']:
        code = 2
    atomic_json(args.done_file, {'finished_at': iso(), 'exit_code': code, 'metrics': result,
                                'unproductive': result['unproductive'], 'target_failure': result['target_failure']})
    return code


def launch(profile, target, mode, _mean, state, args):
    run_id = uuid.uuid4().hex
    job_id = run_id[:12]
    output = output_path(args.output_dir, target, args.heartland_pickup_at)
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log, done = (args.log_dir / f'{job_id}.{suffix}' for suffix in ('log', 'done.json'))
    flags = {'profile': profile, 'target-json': json.dumps(asdict(target)), 'output': output,
             'done-file': done, 'run-id': run_id, 'pool': args.pool, 'profile-map': args.profile_map,
             'secrets': args.secrets, 'pickup-at': args.heartland_pickup_at,
             'sample-item': args.heartland_sample_item, 'server': args.heartland_server,
             'limit': args.heartland_limit_items, 'setup-age': args.heartland_setup_age_hours,
             'stock-age': args.heartland_stock_age_hours}
    command = [sys.executable, str(Path(__file__).resolve())]
    if args.heartland_require_headed:
        command.append('--require-headed')
    for flag, value in flags.items():
        if value is not None:
            command.extend(['--' + flag, str(value)])
    with log.open('w') as handle:
        child = subprocess.Popen(command, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
    job = {'job_id': job_id, 'run_id': run_id, 'pid': child.pid, 'profile_id': profile, 'target_key': target.key,
           'target_name': target.name, 'city': target.city, 'mode': mode, 'started_at': iso(),
           'output': str(output), 'log': str(log), 'done_file': str(done), 'status': 'running'}
    state['jobs'][job_id] = job
    return job


def provider_adapter(args):
    if args.heartland_pickup_at not in (None, 'asap'):
        aware(args.heartland_pickup_at)
    if args.heartland_limit_items < 0 or not all(math.isfinite(age) and age > 0 for age in
                                                (args.heartland_setup_age_hours,
                                                 args.heartland_stock_age_hours)):
        raise HeartlandError('invalid_capture_limits')

    def current(target):
        return metrics(output_path(args.output_dir, target, args.heartland_pickup_at), target,
                       requested=args.heartland_pickup_at, sample_item=args.heartland_sample_item,
                       setup_age=args.heartland_setup_age_hours, stock_age=args.heartland_stock_age_hours)

    def recent(targets, cooldown):
        clock = datetime.now(timezone.utc)
        return {target.key for target in targets if (report := current(target)['latest_attempt'])
                and clock - cooldown <= aware(report['started_at']) <= clock}

    def blocked(targets):
        if args.clear_blocked_work:
            return {}
        return {(target.key, 'pickup'): reason for target in targets if (reason := current(target)['target_failure'])}

    return HarvestProvider(PROVIDER, ('pickup',), lambda: discover(args.heartland_targets),
        lambda targets: {(target.key, 'pickup') for target in targets if current(target)['menu_complete']},
        recent, lambda target, _mode: output_path(args.output_dir, target, args.heartland_pickup_at),
        lambda profile, target, mode, mean, state: launch(profile, target, mode, mean, state, args), blocked)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for name in ('profile', 'target-json', 'run-id'):
        ap.add_argument('--' + name, required=True)
    for name in ('output', 'done-file', 'pool', 'profile-map', 'secrets'):
        ap.add_argument('--' + name, type=Path, required=True)
    ap.add_argument('--pickup-at')
    ap.add_argument('--sample-item')
    ap.add_argument('--limit', type=int, default=1)
    ap.add_argument('--setup-age', type=float, default=DEFAULT_SETUP_AGE)
    ap.add_argument('--stock-age', type=float, default=DEFAULT_STOCK_AGE)
    ap.add_argument('--server', default=SERVER)
    ap.add_argument('--require-headed', action='store_true')
    return worker(ap.parse_args())


if __name__ == '__main__':
    raise SystemExit(main())
