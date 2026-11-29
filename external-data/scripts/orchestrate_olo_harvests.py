#!/usr/bin/env python3
"""Opt-in Olo Serve adapter for the shared pickup scheduler."""
import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from urllib.parse import urlsplit
import uuid

from menu_capture_storage import atomic_json, load_checkpoint
from menu_harvest_orchestrator_core import HarvestProvider, iso, run_dispatch, worker_profile_id
from olo_browser import canonical_url, utc_now
from olo_data import OloError, identifier, signature
import olo_lifecycle as life
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_network_policy import require_resolved_route
from scrape_olo_menu import parser as capture_parser, scrape

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TARGETS = ROOT / 'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS = ROOT / 'external-data/menu-scraping/olo-target-supplements.json'
DEFAULT_OUTPUT_DIR = ROOT / 'external-data/menu-scraping/olo_spike'


@dataclass(frozen=True)
class Target:
    name: str
    city: str
    vendor_id: str
    ordering_url: str
    evidence: str

    @property
    def key(self):
        return f'{self.ordering_url}#vendor={self.vendor_id}'

    @property
    def host(self):
        return urlsplit(self.ordering_url).netloc


def targets_from(discovery, supplements, *, cohort_only=False):
    proof = load_checkpoint(supplements, schema_version=1, fields={'targets': list})
    if not proof:
        raise OloError('missing_olo_target_proof')
    direct, aliases = {}, {}
    for row in proof['targets']:
        url = row['ordering_url']
        host = urlsplit(url).netloc
        url = canonical_url(url, host)
        evidence = row['evidence']
        if not (ROOT / evidence).is_file():
            raise OloError('missing_olo_target_evidence')
        target = Target(row['name'], row['city'], identifier(row['vendor_id']), url, evidence)
        if url in direct and direct[url] != target:
            raise OloError('conflicting_olo_vendor_alias')
        direct[url] = target
        for alias in [url, *row.get('verified_aliases', [])]:
            key = canonical_url(alias, urlsplit(alias).netloc)
            if key in aliases and aliases[key] != target:
                raise OloError('conflicting_olo_vendor_alias')
            aliases[key] = target
    if cohort_only:
        return list(direct.values())
    found = {}
    for path in dict.fromkeys(path for path in discovery if path and path.exists()):
        if path.suffix != '.jsonl':
            continue
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            urls = [row.get('pos_url'), row.get('ordering_url'), row.get('olo_url')]
            for url in filter(None, urls):
                try:
                    key = canonical_url(url, urlsplit(url).netloc)
                except (ValueError, TypeError):
                    continue
                target = aliases.get(key)
                if target is not None and row.get('result') not in ('permanently_closed', 'temporarily_closed', 'resolution_failed'):
                    found[target.key] = target
    found.update((target.key, target) for target in direct.values())
    return list(found.values())


def output_path(root, target, mode):
    if mode != 'pickup':
        raise OloError('unsupported_fulfillment')
    return Path(root) / mode / (signature(target.key) + '.json')


def phase_effect(kind):
    if kind in ('proxy_verification_error', 'browser_transport_error', 'route_configuration_error'):
        return 'profile'
    if kind in ('source_auth_error', 'source_data_rejected', 'unsupported_source', 'evidence_invalid'):
        return 'target'
    return 'neutral'


def metrics(output, target, age, run_id=None):
    result = {'accepted': False, 'runtime_verified': False, 'artifact_complete': False, 'batch_complete': False,
              'successful': 0, 'new_successful': 0, 'latest_attempt': None, 'active_batch_items': 0,
              'failure_kind': None, 'failure_effect': 'neutral'}
    try:
        attempt = load_checkpoint(str(output) + '.attempts.json', schema_version=1)
        result['latest_attempt'] = attempt
        if attempt and attempt.get('source_url') != target.ordering_url:
            raise OloError('wrong_attempt_identity')
        work = load_checkpoint(str(output) + '.checkpoint.json', schema_version=1)
        if work and work.get('inventory'):
            context = work['context']
            if context['vendor_id'] != target.vendor_id or context['source_url'] != target.ordering_url:
                raise OloError('wrong_checkpoint_identity')
            inventory = life.catalog_evidence(work['inventory'], context)
            scanned, rejected = life.scan_receipts(work, inventory, age)
            result.update(successful=len(scanned), reuse_rejections=rejected)
        if attempt and attempt['status'] in ('failed', 'interrupted'):
            result['failure_kind'] = attempt['diagnostic']['kind']
        if run_id and (not attempt or run_id != attempt['run_id']):
            result['failure_kind'] = 'missing_current_attempt'
        elif attempt and attempt['status'] in ('complete', 'partial'):
            value = load_checkpoint(output, schema_version=1)
            if not value or value['run']['run_id'] != attempt['run_id'] or life.read(attempt['capture']) != value:
                raise OloError('wrong_current_publication')
            if value['context']['vendor_id'] != target.vendor_id or value['source_url'] != target.ordering_url:
                raise OloError('wrong_publication_identity')
            try:
                validated = life.validate_publication(value, age)
            except OloError as error:
                if not str(error).startswith('expired_'):
                    raise
                result['failure_kind'] = 'expired_evidence'
            else:
                complete = value['completion']
                result.update(accepted=True, runtime_verified=True, artifact_complete=value['complete'],
                              batch_complete=complete['batch_complete'], successful=len(validated),
                              new_successful=value['new_successful'], active_batch_items=complete['selected_batch']['selected_items'])
    except (ValueError, KeyError, OSError, TypeError):
        result['failure_kind'] = 'evidence_invalid'
    kind = result['failure_kind']
    effect = phase_effect(kind)
    result.update(failure_effect=effect, unproductive=effect == 'profile',
                  target_failure={'reason': kind} if effect == 'target' else None,
                  profile_health_effect='negative' if effect == 'profile' else 'neutral')
    return result


def add_options(parser, *, mixed=False):
    parser.add_argument('--olo-supplements', type=Path, default=DEFAULT_SUPPLEMENTS)
    parser.add_argument('--olo-cohort-only', action='store_true')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--olo-item-id', type=identifier)
    selection.add_argument('--olo-item-ids', nargs='+', type=identifier)
    selection.add_argument('--olo-per-category', type=int)
    selection.add_argument('--olo-mean-per-category', type=float)
    parser.add_argument('--olo-sample-seed', type=int)
    parser.add_argument('--olo-max-option-items', type=int, default=1)
    parser.add_argument('--olo-validation-control', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--olo-server', default='http://localhost:9377')
    parser.add_argument('--olo-max-age-hours', type=float, default=24)


def worker(args):
    target = Target(**json.loads(args.target_json))
    pid = worker_profile_id(args.profile_id)
    output = Path(args.output)
    before = metrics(output, target, args.olo_max_age_hours)
    exit_code = 2
    startup = None
    try:
        routes = resolve_profile(json.loads(args.pool.read_text()), json.loads(args.profile_map.read_text()),
                                 pid, load_export_file(args.secrets))
        require_resolved_route(routes, 'Olo worker')
        if routes.get('CAMOFOX_PROXY_KIND') not in ('static', 'datacenter'):
            raise OloError('datacenter_proxy_required')
        for key in tuple(os.environ):
            if key.startswith(('CAMOFOX_PROXY_', 'CAMOUFOX_PROXY_')):
                del os.environ[key]
        os.environ.update({key.replace('CAMOFOX_', 'CAMOUFOX_', 1): value for key, value in routes.items()})
    except (ValueError, OSError, KeyError, RuntimeError):
        startup = 'route_configuration_error'
    else:
        capture_args = capture_parser().parse_args([
            target.ordering_url, str(output),
            '--order-mode', args.mode, '--user', pid, '--vendor-id', target.vendor_id,
            '--allowed-host', target.host, '--server', args.olo_server, '--run-id', args.run_id,
            '--max-age-hours', str(args.olo_max_age_hours), '--detail-limit', str(args.olo_max_option_items),
            *selection_arguments(args, prefix='', mean=args.olo_mean_per_category),
            *(['--validation-control', str(args.olo_validation_control)] if args.olo_validation_control else [])])
        try:
            scrape(capture_args)
            exit_code = 0
        except KeyboardInterrupt:
            exit_code = 130
        except Exception as exc:
            print(json.dumps({'error_type': type(exc).__name__, 'reason': str(exc) if isinstance(exc, OloError) else None}))
    result = metrics(output, target, args.olo_max_age_hours, run_id=args.run_id)
    if startup:
        result.update(failure_kind=startup, failure_effect='profile', unproductive=True, profile_health_effect='negative')
    if exit_code != 0:
        result.update(accepted=False, artifact_complete=False, batch_complete=False, runtime_verified=False)
    if exit_code == 0 and not result['accepted']:
        exit_code = 2
    result.update(successful_before=before['successful'], successful_after=result['successful'])
    atomic_json(args.done_file, {'finished_at': utc_now(), 'exit_code': exit_code, 'metrics': result,
                                 'unproductive': result['unproductive'], 'target_failure': result['target_failure']})
    return exit_code


def selection_arguments(args, *, prefix, mean):
    if args.olo_item_id:
        selection = [f'--{prefix}item-id', args.olo_item_id]
    elif args.olo_item_ids:
        selection = [f'--{prefix}item-ids', *args.olo_item_ids]
    elif args.olo_per_category is not None:
        selection = [f'--{prefix}per-category', str(args.olo_per_category)]
    else:
        selection = [f'--{prefix}mean-per-category', str(args.olo_mean_per_category or mean)]
    if args.olo_sample_seed is not None:
        selection.extend([f'--{prefix}sample-seed', str(args.olo_sample_seed)])
    return selection


def launch(args, profile, target, mode, mean, state):
    run_id = uuid.uuid4().hex
    job_id = run_id[:12]
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log = args.log_dir / (job_id + '.log')
    done = args.log_dir / (job_id + '.done.json')
    output = output_path(args.output_dir, target, mode)
    command = [sys.executable, str(Path(__file__).resolve()), '--_worker', '--profile-id', profile,
               '--target-json', json.dumps(asdict(target)), '--output', str(output), '--done-file', str(done),
               '--mode', mode, '--run-id', run_id, '--pool', str(args.pool), '--secrets', str(args.secrets),
               '--profile-map', str(args.profile_map), '--olo-server', args.olo_server,
               '--olo-max-age-hours', str(args.olo_max_age_hours), '--olo-max-option-items', str(args.olo_max_option_items),
               *selection_arguments(args, prefix='olo-', mean=mean),
               *(['--olo-validation-control', str(args.olo_validation_control)] if args.olo_validation_control else [])]
    with log.open('w') as handle:
        process = subprocess.Popen(command, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
    job = {'job_id': job_id, 'pid': process.pid, 'run_id': run_id, 'profile_id': profile, 'target_key': target.key,
           'target_name': target.name, 'city': target.city, 'mode': mode, 'started_at': iso(),
           'output': str(output), 'log': str(log), 'done_file': str(done), 'status': 'running'}
    state['jobs'][job_id] = job
    return job


def provider_adapter(args):
    if args.run and not args.status and not args.once:
        raise OloError('olo_development_requires_once')
    life.fresh(utc_now(), args.olo_max_age_hours)
    if args.olo_max_option_items < 1:
        raise OloError('invalid_capture_limits')

    def report(target):
        return metrics(output_path(args.output_dir, target, 'pickup'), target, args.olo_max_age_hours)

    def recent(targets, cooldown):
        return {target.key for target in targets if (attempt := report(target)['latest_attempt'])
                and datetime.now(timezone.utc) - cooldown <= life.instant(attempt['started_at']) <= datetime.now(timezone.utc)}

    def blocked(targets):
        return {(t.key, 'pickup'): failure for t in targets if not args.clear_blocked_work
                and (failure := report(t)['target_failure'])}

    return HarvestProvider('olo', ('pickup',), lambda: targets_from(
        (args.restaurants, DEFAULT_TARGETS), args.olo_supplements, cohort_only=args.olo_cohort_only),
        lambda ts: {(t.key, 'pickup') for t in ts if (m := report(t))['accepted'] and m['artifact_complete']},
        recent, lambda t, mode: output_path(args.output_dir, t, mode),
        lambda profile, target, mode, mean, state: launch(args, profile, target, mode, mean, state), blocked)


def parser():
    from orchestrate_doordash_harvests import parser as base_parser
    p = base_parser()
    p.set_defaults(restaurants=DEFAULT_TARGETS, output_dir=DEFAULT_OUTPUT_DIR,
                   state=ROOT / 'external-data/raw-untracked/olo-orchestrator-state.local.json',
                   log_dir=ROOT / 'external-data/raw-untracked/olo-orchestrator-logs', order_mode='pickup')
    add_options(p)
    p.add_argument('--target-json', help=argparse.SUPPRESS)
    p.add_argument('--run-id', help=argparse.SUPPRESS)
    return p


def main():
    def stop(*_):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, stop)
    args = parser().parse_args()
    return worker(args) if args._worker else run_dispatch(args, [provider_adapter(args)])


if __name__ == '__main__':
    raise SystemExit(main())
