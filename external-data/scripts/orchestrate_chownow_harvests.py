#!/usr/bin/env python3
"""Opt-in ChowNow bulk capture adapter for the shared menu scheduler."""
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
from chownow_contract import PROVIDER, ChowNowError, aware, storefront, target_key
from chownow_daypart import verify_merged_publication
from chownow_menu_data import selected_output
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint, read_artifact
from menu_harvest_orchestrator_core import HarvestProvider, iso
from menu_observation_history import digest
from menu_target_identity import address_index
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_chownow_menu import DEFAULT_MAX_AGE, TRANSPORT, TRANSIENT_SOURCE, capture, interrupt, parser as capture_parser, side, validate_stage
from scrape_network_policy import require_resolved_route

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / 'external-data'
DEFAULT_OUTPUT_DIR = DATA / 'menu-scraping' / 'chownow'
DEFAULT_TARGETS = DATA / 'menu-scraping' / 'provider-discovery-state.jsonl'


@dataclass(frozen=True)
class Target:
    name: str
    city: str
    street: str
    ordering_url: str
    timezone: str = 'America/Detroit'
    latitude: float = 42.25
    longitude: float = -83.11
    restaurant_slug: str | None = None

    @property
    def key(self):
        return target_key(storefront(self.ordering_url))


def discover(path):
    if path.suffix == '.jsonl':
        with path.open() as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
    else:
        document = json.loads(path.read_text())
        if document.get('provider') != PROVIDER or not isinstance(document.get('targets'), list):
            raise ValueError('Expected ChowNow target manifest')
        rows = document['targets']
    candidates = []
    for row in rows:
        if row.get('result') in ('permanently_closed', 'temporarily_closed', 'resolution_failed'):
            continue
        try:
            scope = storefront(row.get('ordering_url') or row.get('pos_url'))
        except ChowNowError:
            continue
        candidates.append((row, scope))
    addresses = address_index([row for row, _ in candidates], DATA)
    targets = {}
    for row, scope in candidates:
        street = row.get('street') or addresses.get(str(row.get('osm_id') or row.get('source_id') or ''))
        if not all(isinstance(v, str) and v.strip() for v in (street, row.get('name'), row.get('city'))):
            continue
        slug = row.get('restaurant_slug') or row.get('slug')
        slug = slug.strip() if isinstance(slug, str) and slug.strip() else None
        target = Target(row['name'], row['city'], street, scope['url'],
                        row.get('timezone') or 'America/Detroit',
                        42.25 if row.get('latitude') is None else row['latitude'],
                        -83.11 if row.get('longitude') is None else row['longitude'],
                        slug)
        targets.setdefault(target.key, target)
    return list(targets.values())


def output_path(root, target, requested):
    return Path(root) / 'pickup' / (digest([target.key, requested]) + '.json')


def scope_args(output, target, requested, age):
    return argparse.Namespace(output=output, target_key=target.key, url=target.ordering_url, street=target.street,
                              city=target.city, timezone=target.timezone, pickup_at=requested, max_age_hours=age)


def metrics(output, target, *, requested, age=DEFAULT_MAX_AGE, run_id=None):
    result = {'state': 'missing', 'accepted': False, 'successful': 0, 'staged_count': 0,
              'menu_complete': False, 'restaurant_complete': False, 'latest_attempt': None,
              'failure_kind': None, 'unproductive': False, 'target_failure': None}
    try:
        report = load_checkpoint(side(output, 'attempt'))
        if report is None:
            return result
        if report.get('target_key') != target.key or report.get('requested') != requested:
            raise ChowNowError('invalid_receipt_scope')
        result.update(state=report['status'], latest_attempt=report, failure_kind=report.get('failure_kind'))
        validation = scope_args(output, target, requested, age)
        checkpoint = load_checkpoint(side(output, 'checkpoint'))
        if checkpoint:
            try:
                graph = validate_stage(checkpoint, validation)
            except ChowNowError as error:
                if error.code != 'stale_evidence' and report['status'] != 'failed':
                    raise
                if error.code == 'stale_evidence' and report['status'] in ('partial', 'complete', 'staged', 'acquired'):
                    result['state'] = 'stale'
                graph = None
            if graph is not None:
                result['staged_count'] = selected_output(graph, 0)['coverage']['validated_count']
        if (result['state'] in ('partial', 'complete') and (run_id is None or report['run_id'] == run_id)):
            published = json.loads(read_artifact(report['publication']))
            stage = json.loads(read_artifact(report['stage']))
            if (published.get('run_id') != report['run_id'] or stage['run_id'] != report['run_id']
                    or published.get('stage') != report['stage']):
                raise ChowNowError('invalid_publication')
            graph = validate_stage(stage, validation)
            if isinstance(published.get('daypart_coverage'), dict):
                verify_merged_publication(
                    output,
                    published,
                    scope={'provider': PROVIDER, 'restaurant_id': target.key, 'order_mode': 'pickup'},
                )
                coverage = published.get('coverage') or {}
                if not published.get('items') or not isinstance(coverage, dict):
                    raise ChowNowError('invalid_publication')
                result.update(
                    accepted=True,
                    successful=int(coverage.get('validated_count') or 0),
                    menu_complete=bool(coverage.get('served_menu_complete')),
                    restaurant_complete=bool(coverage.get('restaurant_complete')),
                    daypart_slices=int(published['daypart_coverage'].get('slice_count') or 0),
                )
            else:
                expected = selected_output(graph, published['limit_items'])
                if not expected['items'] or any(published.get(key) != value for key, value in expected.items()):
                    raise ChowNowError('invalid_publication')
                coverage = expected['coverage']
                result.update(accepted=True, successful=coverage['validated_count'],
                              menu_complete=coverage['served_menu_complete'])
    except (OSError, ValueError, KeyError, TypeError) as error:
        result.update(state='stale' if getattr(error, 'code', None) == 'stale_evidence' else 'damaged',
                      failure_kind=None if getattr(error, 'code', None) == 'stale_evidence' else 'evidence_invalid')
    failure = result['failure_kind']
    if failure in TRANSPORT:
        result['unproductive'] = True
    elif failure and failure not in TRANSIENT_SOURCE | {'interrupted', 'closed_store_preview', 'empty_preview',
                                                        'pickup_time_unavailable'}:
        result['target_failure'] = {'reason': failure}
    return result


def add_options(parser):
    parser.add_argument('--chownow-targets', type=Path, default=DEFAULT_TARGETS)
    parser.add_argument('--chownow-pickup-at')
    parser.add_argument('--chownow-max-age-hours', type=float, default=DEFAULT_MAX_AGE)
    parser.add_argument('--chownow-limit-items', type=int, default=0)
    parser.add_argument('--chownow-require-headed', action='store_true')
    parser.add_argument('--chownow-sweep-dayparts', action=argparse.BooleanOptionalAction, default=None,
                        help='Sweep minimal open scheduled ChowNow pickup windows (default: auto when --chownow-pickup-at is unset and --chownow-limit-items is 0)')
    parser.add_argument('--chownow-menu-scraping-root', type=Path, default=None,
                        help='Optional menu-scraping root for paired-provider daypart short-circuit checks')


def worker(args):
    signal.signal(signal.SIGTERM, interrupt)
    target = Target(**json.loads(args.target_json))
    try:
        route = resolve_profile(json.loads(args.pool.read_text()), json.loads(args.profile_map.read_text()),
                                args.profile, load_export_file(args.secrets))
        require_resolved_route(route, 'ChowNow worker')
        kind = route['CAMOFOX_PROXY_KIND']
        if kind not in ('static', 'datacenter'):
            raise ChowNowError('datacenter_proxy_required')
        proxy = {key: route['CAMOFOX_PROXY_' + key.upper()] for key in ('host', 'port', 'username', 'password')}
    except (OSError, ValueError, KeyError, RuntimeError):
        with capture_lock(args.output.with_name(args.output.name + '.lock')):
            atomic_json(side(args.output, 'attempt'), {'schema_version': 1, 'provider': PROVIDER,
                'target_key': target.key, 'target_url': target.ordering_url, 'requested': args.pickup_at,
                'run_id': args.run_id, 'status': 'failed', 'failure_kind': 'route_configuration_error',
                'started_at': iso(), 'finished_at': iso()})
        code = 2
    else:
        flags = {'street': target.street, 'city': target.city, 'timezone': target.timezone,
                 'latitude': target.latitude, 'longitude': target.longitude, 'output': args.output,
                 'target-key': target.key, 'run-id': args.run_id, 'max-age-hours': args.age,
                 'proxy-kind': kind, 'limit-items': args.limit, 'pickup-at': args.pickup_at,
                 'restaurant-slug': target.restaurant_slug,
                 'menu-scraping-root': getattr(args, 'menu_scraping_root', None)}
        cmd = [target.ordering_url]
        if args.require_headed:
            cmd.append('--require-headed')
        sweep_opt = getattr(args, 'sweep_dayparts', None)
        if sweep_opt is True:
            cmd.append('--sweep-dayparts')
        elif sweep_opt is False:
            cmd.append('--no-sweep-dayparts')
        for flag, value in flags.items():
            if value is not None:
                cmd.extend(['--' + flag, str(value)])
        configured = capture_parser().parse_args(cmd)
        # ChowNow renders relative pickup dates using the browser clock's timezone;
        # session-location applies the restaurant's timezone/location without conflicting
        # with warmed proxy-locked fleet profiles.
        client = CamoufoxRestClient(configured.server, args.profile, proxy, geo_mode='session-location')
        try:
            code = capture(configured, client=client)
        except KeyboardInterrupt:
            code = 130
        except (OSError, RuntimeError, ValueError) as error:
            print(f'ChowNow worker failed: {type(error).__name__}', flush=True)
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
    output = output_path(args.output_dir, target, args.chownow_pickup_at)
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log, done = (args.log_dir / f'{job_id}.{suffix}' for suffix in ('log', 'done.json'))
    flags = {'profile': profile, 'target-json': json.dumps(asdict(target)), 'output': output,
             'done-file': done, 'run-id': run_id, 'pool': args.pool, 'profile-map': args.profile_map,
             'secrets': args.secrets, 'pickup-at': args.chownow_pickup_at, 'age': args.chownow_max_age_hours,
             'limit': args.chownow_limit_items,
             'menu-scraping-root': getattr(args, 'chownow_menu_scraping_root', None)}
    command = [sys.executable, str(Path(__file__).resolve())]
    if args.chownow_require_headed:
        command.append('--require-headed')
    sweep_opt = getattr(args, 'chownow_sweep_dayparts', None)
    if sweep_opt is True:
        command.append('--sweep-dayparts')
    elif sweep_opt is False:
        command.append('--no-sweep-dayparts')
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
    if args.chownow_pickup_at not in (None, 'asap'):
        aware(args.chownow_pickup_at)
    if args.chownow_limit_items < 0 or not math.isfinite(args.chownow_max_age_hours) or args.chownow_max_age_hours <= 0:
        raise ChowNowError('invalid_capture_limits')

    def current(target):
        return metrics(output_path(args.output_dir, target, args.chownow_pickup_at), target,
                       requested=args.chownow_pickup_at, age=args.chownow_max_age_hours)

    def recent(targets, cooldown):
        clock = datetime.now(timezone.utc)
        return {target.key for target in targets if (report := current(target)['latest_attempt'])
                and clock - cooldown <= aware(report['started_at']) <= clock}

    def blocked(targets):
        if args.clear_blocked_work:
            return {}
        return {(target.key, 'pickup'): reason for target in targets if (reason := current(target)['target_failure'])}

    return HarvestProvider(PROVIDER, ('pickup',), lambda: discover(args.chownow_targets),
        lambda targets: {(target.key, 'pickup') for target in targets if current(target)['menu_complete']},
        recent, lambda target, _mode: output_path(args.output_dir, target, args.chownow_pickup_at),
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
    parser.add_argument('--sweep-dayparts', action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument('--menu-scraping-root', type=Path, default=None)
    return worker(parser.parse_args())


if __name__ == '__main__':
    raise SystemExit(main())
