#!/usr/bin/env python3
"""Opt-in Owner.com worker for the shared menu scheduler."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import uuid

from camoufox_rest_client import CamoufoxRestClient
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint, read_artifact
from menu_harvest_orchestrator_core import HarvestProvider, iso
from menu_observation_history import digest
from menu_target_identity import address_index
from owner_contract import OwnerError, host_key, instant, normalized_address, required_text, storefront_url
from owner_lifecycle import validate_stage
from owner_menu_data import choose_location, location_listing, unpack
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_network_policy import require_resolved_route
from scrape_owner_menu import PROVIDER, TRANSPORT_FAILURES, capture, interrupt, now, parser as worker_parser, selected_output, sibling

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / 'external-data'
DEFAULT_OUTPUT_DIR = DATA / 'menu-scraping' / 'owner_spike'
DEFAULT_TARGETS = DATA / 'menu-scraping' / 'provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS = DATA / 'menu-scraping' / 'owner-target-supplements.json'


@dataclass(frozen=True)
class Target:
    name: str
    city: str
    street: str
    ordering_url: str
    location_id: str | None = None

    @property
    def key(self):
        return '/'.join((host_key(self.ordering_url), normalized_address(self.city), normalized_address(self.street)))


def read_rows(path, key='targets'):
    if path.suffix == '.jsonl':
        with path.open() as handle:
            return [json.loads(line) for line in handle if line.strip()]
    result = json.loads(path.read_text())
    if result.get('provider') != 'owner' or not isinstance(result.get(key), list):
        raise ValueError('Expected a provider=owner target document')
    return result[key]


def discover(path):
    rows = read_rows(path)
    explicit = path.suffix == '.json'
    candidates = [row for row in rows if explicit or str(row.get('pos', '')).casefold() in ('owner', 'owner.com')]
    addresses = address_index(candidates, DATA)
    supplements = {}
    if path.resolve() == DEFAULT_TARGETS and DEFAULT_SUPPLEMENTS.exists():
        for row in read_rows(DEFAULT_SUPPLEMENTS):
            try:
                evidence = ROOT / row['source_evidence']
                with gzip.open(evidence, 'rt') as handle:
                    url, brand, _ = unpack(json.load(handle))
                if host_key(url) != host_key(row['ordering_url']):
                    continue
                choose_location(location_listing(brand), address=row['street'], location_id=row['location_id'])
            except (OSError, ValueError, KeyError):
                continue
            supplements[str(row['osm_id'])] = row
    targets = {}
    for row in candidates:
        if row.get('result') in ('permanently_closed', 'temporarily_closed', 'resolution_failed'):
            continue
        override = supplements.get(str(row.get('osm_id', '')), {})
        try:
            url = storefront_url(row.get('ordering_url') or row.get('pos_url'))
            if override and host_key(url) != host_key(override['ordering_url']):
                override = {}
            street = required_text(override.get('street') or row.get('street') or addresses.get(
                str(row.get('osm_id') or row.get('source_id') or '')), 'target_missing_street')
            target = Target(required_text(row.get('name')), required_text(row.get('city')), street, url,
                            override.get('location_id') or row.get('location_id'))
        except OwnerError:
            continue
        targets.setdefault(target.key, target)
    return list(targets.values())


def batch_path(root, target, requested=None):
    name = re.sub(r'[^a-z0-9]+', '-', target.name.replace("'", '').casefold()).strip('-') or 'restaurant'
    return Path(root) / 'pickup' / f'{name}-{digest([target.key, requested])[:12]}.json'


def metrics(output, target, *, requested=None, age_hours=24, run_id=None):
    result = {'state': 'missing', 'accepted': False, 'successful': 0, 'menu_complete': False,
              'restaurant_complete': False, 'staged_validated_count': 0, 'latest_attempt': None,
              'failure_kind': None, 'unproductive': False, 'target_failure': None}

    def verify(stage):
        return validate_stage(stage, output=output, target_key=target.key, target_url=target.ordering_url,
            address=target.street, city=target.city, requested=requested, location_id=target.location_id,
            age_hours=age_hours, slot_must_be_ahead=False)

    try:
        report = load_checkpoint(sibling(output, '.attempt.json'))
        if report is None:
            return result
        if report.get('target_key') != target.key or report.get('requested_pickup_at') != requested:
            raise OwnerError('attempt_identity_mismatch')
        result.update(state=report['status'], latest_attempt=report, failure_kind=report.get('failure_kind'))
        checkpoint = load_checkpoint(sibling(output, '.checkpoint.json'))
        if checkpoint:
            verify(checkpoint)
            result['staged_validated_count'] = checkpoint['validated_option_count']
        if report['status'] in ('partial', 'complete') and (not run_id or run_id == report['run_id']):
            published = json.loads(read_artifact(report['publication']))
            stage = json.loads(read_artifact(report['stage']))
            if (published['run_id'] != report['run_id'] or stage['run_id'] != report['run_id']
                    or published['receipt'] != stage['receipt'] or report['receipt'] != stage['receipt']
                    or published['fulfillment'] != stage['receipt']['fulfillment']):
                raise OwnerError('publication_identity_mismatch')
            catalog = verify(stage)
            expected = selected_output(catalog, **{
                'limit': published['selection']['limit_items'], 'item_slug': published['selection']['item_slug']})
            if not expected['items'] or any(published.get(key) != value for key, value in expected.items()):
                raise OwnerError('invalid_publication')
            coverage = expected['coverage']
            result.update(accepted=True, successful=coverage['validated_count'],
                          menu_complete=coverage['served_menu_complete'])
            selection = published['selection']
            if coverage['unresolved_item_ids'] and not selection['limit_items'] and not selection['item_slug']:
                # The whole menu was read. Fetching it again cannot help until the parser learns these options.
                result['unsupported_items'] = len(coverage['unresolved_item_ids'])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if getattr(exc, 'code', None) == 'stale_evidence':
            if result['state'] in ('complete', 'partial', 'staged'):
                result.update(state='stale')
        else:
            result.update(state='damaged', failure_kind='evidence_invalid')
    failure = result['failure_kind']
    if failure in TRANSPORT_FAILURES or failure == 'route_configuration_error':
        result['unproductive'] = True
    elif failure and failure != 'interrupted':
        result['target_failure'] = {'reason': failure}
    elif result.get('unsupported_items'):
        result['target_failure'] = {'reason': 'unsupported_options', 'items': result['unsupported_items']}
    return result


def add_options(p, *, mixed=False):
    p.add_argument('--owner-targets', type=Path, default=DEFAULT_TARGETS)
    p.add_argument('--owner-pickup-at')
    p.add_argument('--owner-max-age-hours', type=float, default=24)
    p.add_argument('--owner-limit-items', type=int, default=0,
                   help='publish only this many items; 0 (default) publishes all. One page load returns the whole '
                        'menu, so --target-fraction, --max-per-section and --overlap-rate do not apply')
    p.add_argument('--owner-item-slug')
    p.add_argument('--owner-require-headed', action='store_true', help='reject a headless browser service')


def worker_failure(output, target, run_id, requested, kind):
    with capture_lock(sibling(output, '.lock')):
        atomic_json(sibling(output, '.attempt.json'), {
            'schema_version': 1, 'provider': PROVIDER, 'run_id': run_id, 'target_key': target.key,
            'target_url': target.ordering_url, 'requested_pickup_at': requested,
            'status': 'failed', 'failure_kind': kind, 'started_at': now(), 'finished_at': now(),
        })


def worker(args):
    signal.signal(signal.SIGTERM, interrupt)
    target = Target(**json.loads(args.target_json))
    try:
        route = resolve_profile(json.loads(args.pool.read_text()), json.loads(args.profile_map.read_text()),
                                args.profile, load_export_file(args.secrets))
        require_resolved_route(route, 'Owner worker')
        kind = route['CAMOFOX_PROXY_KIND']
        if kind not in ('static', 'datacenter'):
            raise OwnerError('datacenter_proxy_required')
        proxy = {key: route['CAMOFOX_PROXY_' + key.upper()] for key in ('host', 'port', 'username', 'password')}
    except (OSError, ValueError, KeyError, RuntimeError):
        worker_failure(args.output, target, args.run_id, args.pickup_at, 'route_configuration_error')
        code = 2
    else:
        command = [target.ordering_url, '--street', target.street, '--city', target.city]
        flags = {
            'output': args.output, 'pickup-at': args.pickup_at, 'location-id': target.location_id,
            'limit-items': args.limit_items, 'item-slug': args.item_slug, 'target-key': target.key,
            'run-id': args.run_id, 'proxy-kind': kind, 'profile': args.profile, 'max-age-hours': args.age_hours,
        }
        for key, value in flags.items():
            if value is not None:
                command.extend(['--' + key, str(value)])
        if args.require_headed:
            command.append('--require-headed')
        owner_args = worker_parser().parse_args(command)
        browser = CamoufoxRestClient(owner_args.server, args.profile, proxy, geo_mode=route['CAMOFOX_PROXY_GEO_MODE'])
        try:
            code = capture(owner_args, client=browser)
        except KeyboardInterrupt:
            code = 130
        except (OwnerError, OSError, ValueError, RuntimeError) as exc:
            print(f'Owner worker failed: {type(exc).__name__}', flush=True)
            code = 2
    result = metrics(args.output, target, requested=args.pickup_at, age_hours=args.age_hours, run_id=args.run_id)
    result.pop('latest_attempt')
    if code == 0 and not result['accepted']:
        code = 2
    atomic_json(args.done_file, {'finished_at': now(), 'exit_code': code, 'metrics': result,
                                'unproductive': result['unproductive'], 'target_failure': result['target_failure']})
    return code


def launch(profile, target, mode, _mean, state, args):
    run_id = uuid.uuid4().hex
    job_id = run_id[:12]
    output = batch_path(args.output_dir, target, args.owner_pickup_at)
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log, done = (args.log_dir / f'{job_id}.{suffix}' for suffix in ('log', 'done.json'))
    flags = {
        'profile': profile, 'target-json': json.dumps(asdict(target)), 'output': output,
        'done-file': done, 'run-id': run_id, 'pool': args.pool, 'profile-map': args.profile_map,
        'secrets': args.secrets, 'pickup-at': args.owner_pickup_at, 'age-hours': args.owner_max_age_hours,
        'limit-items': args.owner_limit_items, 'item-slug': args.owner_item_slug,
    }
    command = [sys.executable, str(Path(__file__).resolve())]
    for key, value in flags.items():
        if value is not None:
            command.extend(['--' + key, str(value)])
    if args.owner_require_headed:
        command.append('--require-headed')
    with log.open('w') as handle:
        child = subprocess.Popen(command, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
    job = {'job_id': job_id, 'run_id': run_id, 'pid': child.pid, 'profile_id': profile,
           'target_key': target.key, 'target_name': target.name, 'city': target.city,
           'mode': mode, 'started_at': iso(), 'output': str(output), 'log': str(log),
           'done_file': str(done), 'status': 'running'}
    state['jobs'][job_id] = job
    return job


def provider_adapter(args):
    from math import isfinite

    if args.owner_pickup_at not in (None, 'asap'):
        instant(args.owner_pickup_at)
    if args.owner_limit_items < 0 or not isfinite(args.owner_max_age_hours) or args.owner_max_age_hours <= 0:
        raise OwnerError('invalid_capture_limits')

    def current(target):
        return metrics(batch_path(args.output_dir, target, args.owner_pickup_at), target,
                       requested=args.owner_pickup_at, age_hours=args.owner_max_age_hours)

    def recent(targets, cooldown):
        clock = datetime.now(timezone.utc)
        return {target.key for target in targets if (report := current(target)['latest_attempt'])
                and clock - cooldown <= instant(report['started_at']) <= clock}

    def blocked(targets):
        if args.clear_blocked_work:
            return {}
        return {(target.key, 'pickup'): failure for target in targets
                if (failure := current(target)['target_failure'])}

    return HarvestProvider(PROVIDER, ('pickup',), lambda: discover(args.owner_targets),
        lambda targets: {(target.key, 'pickup') for target in targets if current(target)['menu_complete']},
        recent, lambda target, mode: batch_path(args.output_dir, target, args.owner_pickup_at),
        lambda profile, target, mode, mean, state: launch(profile, target, mode, mean, state, args), blocked)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for field in ('profile', 'target-json', 'run-id'):
        p.add_argument('--' + field, required=True)
    for field in ('output', 'done-file', 'pool', 'profile-map', 'secrets'):
        p.add_argument('--' + field, type=Path, required=True)
    p.add_argument('--pickup-at')
    p.add_argument('--item-slug')
    p.add_argument('--age-hours', type=float, required=True)
    p.add_argument('--limit-items', type=int, required=True)
    p.add_argument('--require-headed', action='store_true')
    return worker(p.parse_args())


if __name__ == '__main__':
    raise SystemExit(main())
