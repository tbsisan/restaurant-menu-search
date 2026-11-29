#!/usr/bin/env python3
"""Opt-in KwickPOS bulk acquisition in the shared menu scheduler."""
import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import uuid

from kwickpos_capture import compatible_receipt, completion, context_for, instant, now, read_receipt, validate_age
from kwickpos_data import KwickError, canonical_url
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint
from menu_harvest_orchestrator_core import HarvestProvider, iso, run_dispatch, worker_profile_id
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_network_policy import require_resolved_route

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TARGETS = ROOT / 'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_OUTPUT_DIR = ROOT / 'external-data/menu-scraping/kwickpos_spike'


@dataclass(frozen=True)
class KwickTarget:
    name: str
    city: str
    ordering_url: str
    address: str | None = None

    @property
    def key(self):
        return canonical_url(self.ordering_url)


def discover_targets(paths):
    targets = {}
    for path in dict.fromkeys(path for path in paths if path and path.is_file()):
        if path.suffix == '.jsonl':
            entries = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        elif path.suffix == '.json':
            payload = json.loads(path.read_text())
            if payload.get('schema_version') != 1 or not isinstance(payload.get('targets'), list):
                raise KwickError('invalid_target_schema')
            entries = payload['targets']
        else:
            continue
        for row in entries:
            if row.get('result') in ('permanently_closed', 'temporarily_closed', 'resolution_failed'):
                continue
            link = row.get('ordering_url') or row.get('pos_url')
            if not link or not row.get('name') or not row.get('city'):
                continue
            try:
                url = canonical_url(link)
            except ValueError:
                continue
            current = KwickTarget(row['name'], row['city'], url, row.get('address'))
            previous = targets.get(url)
            if previous:
                if current.name != previous.name or current.city != previous.city or (
                        current.address and previous.address and current.address != previous.address):
                    raise KwickError('conflicting_target_identity')
                if not current.address:
                    continue
            targets[url] = current
    return list(targets.values())


def output_path(root, target, mode='pickup'):
    if mode != 'pickup':
        raise KwickError('unsupported_order_mode')
    return root / mode / (sha256(target.key.encode()).hexdigest() + '.json')


def failure_effect(kind):
    if kind in ('browser_transport_error', 'proxy_verification_error'):
        return 'profile'
    if kind in ('source_data_rejected', 'evidence_invalid'):
        return 'target'
    return 'neutral'


def metrics(output, target, age, run_id=None):
    result = {'successful': 0, 'new_successful': 0, 'accepted': False, 'runtime_verified': False,
              'menu_complete': False, 'batch_complete': False, 'latest_attempt': None,
              'failure_kind': None, 'failure_effect': 'neutral', 'state': 'missing'}
    try:
        attempt = load_checkpoint(str(output) + '.attempts.json')
        checkpoint = load_checkpoint(str(output) + '.checkpoint.json')
        publication = load_checkpoint(output)
        context = context_for(target.key, target.name, target.address)
        if attempt:
            if attempt.get('platform') != 'kwickpos' or attempt.get('source_url') != target.key:
                raise KwickError('wrong_attempt_identity')
            result.update(latest_attempt=attempt, state=attempt['status'],
                          failure_kind=attempt.get('diagnostic', {}).get('kind'))
        if checkpoint and checkpoint['context'] != context:
            raise KwickError('wrong_checkpoint_identity')
        receipt = checkpoint.get('receipt') if checkpoint else None
        if checkpoint and checkpoint.get('latest_acquisition'):
            try:
                pending, pending_catalog = read_receipt(checkpoint['latest_acquisition'], age=age)
                if pending['context'] == context:
                    progress = completion(pending_catalog, True)
                    result.update(successful=progress['successful'], progress=progress, acquisition_ready=True)
            except (KwickError, KeyError, TypeError):
                pass
        if receipt:
            try:
                evidence, catalog = read_receipt(receipt, age=age)
                if evidence['context'] != context:
                    raise KwickError('wrong_receipt_identity')
            except KwickError as error:
                if error.code not in ('expired_acquisition', 'incompatible_interpretation'):
                    raise
                result['receipt_rejection'] = error.code
                if not attempt or attempt['status'] == 'partial':
                    result['state'] = 'stale'
            else:
                progress = completion(catalog, True)
                result.update(successful=progress['successful'], progress=progress, acquisition_ready=True)
                if (publication and attempt and (not run_id or run_id == attempt['run_id'])
                        and publication['run_id'] == attempt['run_id']
                        and attempt['status'] == 'partial' and attempt.get('accepted') is True
                        and attempt.get('cleanup_verified') is True
                        and publication['context'] == context and publication['acquisition'] == receipt
                        and publication['completion'] == progress
                        and all(publication.get(key) == value for key, value in catalog.items())):
                    current = publication.get('current_acquisition')
                    if current:
                        if current != checkpoint['latest_acquisition']:
                            raise KwickError('wrong_latest_acquisition')
                        try:
                            proof, _ = compatible_receipt(current, context, evidence['graph_signature'], age=age)
                        except KwickError as error:
                            if error.code != 'expired_acquisition':
                                raise
                            result.update(state='stale', receipt_rejection=error.code)
                            proof = None
                        if proof and instant(proof['acquired_at']) < instant(attempt['started_at']):
                            raise KwickError('stale_current_proof')
                    if result['state'] != 'stale':
                        result.update(accepted=True, runtime_verified=True, batch_complete=True,
                                      menu_complete=progress['scoped_menu_complete'],
                                      new_successful=attempt.get('new_successful', progress['successful']))
        if attempt and attempt['status'] == 'browse_preview':
            result['failure_kind'] = 'fulfillment_unverified'
    except (KeyError, TypeError, ValueError, OSError):
        result.update(state='damaged', failure_kind='evidence_invalid')
    result['failure_effect'] = failure_effect(result['failure_kind'])
    result['unproductive'] = result['failure_effect'] == 'profile'
    result['target_failure'] = {'reason': result['failure_kind']} if result['failure_effect'] == 'target' else None
    result['profile_health_effect'] = 'negative' if result['unproductive'] else 'neutral'
    return result


def add_options(parser, *, mixed=False):
    parser.add_argument('--kwickpos-discovery-state', type=Path, default=DEFAULT_TARGETS if mixed else None)
    parser.add_argument('--kwickpos-cohort-only', action='store_true')
    parser.add_argument('--kwickpos-max-age-hours', type=float, default=24)
    parser.add_argument('--kwickpos-server', default='http://localhost:9377')
    parser.add_argument('--kwickpos-validation-control', type=Path, help=argparse.SUPPRESS)


def failure_report(output, target, run, started, kind):
    path = str(output) + '.attempts.json'
    with capture_lock(str(output) + '.lock'):
        current = load_checkpoint(path)
        if current and current['run_id'] == run and current['status'] in ('failed', 'interrupted'):
            return
        atomic_json(path, {'schema_version': 1, 'platform': 'kwickpos', 'source_url': target.key,
                           'run_id': run, 'order_mode': 'pickup', 'started_at': started, 'finished_at': now(),
                           'status': 'interrupted' if kind == 'interrupted' else 'failed',
                           'diagnostic': {'kind': kind}})


def worker(args):
    target = KwickTarget(**json.loads(args.target_json))
    profile = worker_profile_id(args.profile_id)
    output = Path(args.output)
    started = now()
    before = metrics(output, target, args.kwickpos_max_age_hours)
    code, error = 2, None
    try:
        config = resolve_profile(json.loads(args.pool.read_text()), json.loads(args.profile_map.read_text()),
                                 profile, load_export_file(args.secrets))
        require_resolved_route(config, 'KwickPOS worker')
        if config.get('CAMOFOX_PROXY_KIND') not in ('static', 'datacenter'):
            raise ValueError('datacenter proxy required')
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(('CAMOFOX_PROXY_', 'CAMOUFOX_PROXY_'))}
        env.update({key.replace('CAMOFOX_', 'CAMOUFOX_', 1): value for key, value in config.items()})
        command = [sys.executable, str(Path(__file__).with_name('scrape_kwickpos_menu.py')),
                   target.key, str(output), '--merchant', target.name, '--user', profile,
                   '--run-id', args.run_id, '--server', args.kwickpos_server,
                   '--max-age-hours', str(args.kwickpos_max_age_hours)]
        if args.kwickpos_validation_control:
            command.extend(['--validation-control', str(args.kwickpos_validation_control)])
        if target.address:
            command.extend(['--address', target.address])
        process = subprocess.Popen(command, env=env)
        try:
            code = process.wait()
        except KeyboardInterrupt:
            process.terminate()
            try:
                process.wait(timeout=25)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            raise
        current = load_checkpoint(str(output) + '.attempts.json')
        if not current or current.get('run_id') != args.run_id or current.get('status') == 'running':
            error = 'worker_process_failed'
    except KeyboardInterrupt:
        code, error = 130, 'interrupted'
    except (OSError, KeyError, ValueError):
        error = 'route_configuration_error'
    finally:
        if error:
            failure_report(output, target, args.run_id, started, error)
        final = metrics(output, target, args.kwickpos_max_age_hours, args.run_id)
        if code == 0 and not final['accepted']:
            code = 2
        final.update(successful_before=before['successful'], successful_after=final['successful'])
        atomic_json(args.done_file, {'finished_at': now(), 'exit_code': code, 'metrics': final,
                                    'unproductive': final['unproductive'], 'target_failure': final['target_failure']})
    return code


def launch(profile, target, mode, _sampling, args, state):
    run_id = uuid.uuid4().hex
    job_id = run_id[:12]
    output = output_path(args.output_dir, target, mode)
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log, done = (args.log_dir / (job_id + suffix) for suffix in ('.log', '.done.json'))
    cmd = [sys.executable, str(Path(__file__).resolve()), '--_worker', '--profile-id', profile,
           '--target-json', json.dumps(asdict(target)), '--output', str(output), '--done-file', str(done),
           '--mode', mode, '--run-id', run_id, '--pool', str(args.pool), '--profile-map', str(args.profile_map),
           '--secrets', str(args.secrets), '--kwickpos-server', args.kwickpos_server,
           '--kwickpos-max-age-hours', str(args.kwickpos_max_age_hours)]
    if args.kwickpos_validation_control:
        cmd.extend(['--kwickpos-validation-control', str(args.kwickpos_validation_control)])
    with log.open('w') as handle:
        process = subprocess.Popen(cmd, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
    job = {'job_id': job_id, 'run_id': run_id, 'pid': process.pid, 'profile_id': profile,
           'target_key': target.key, 'target_name': target.name, 'city': target.city, 'mode': mode,
           'started_at': iso(), 'output': str(output), 'log': str(log), 'done_file': str(done),
           'status': 'running', 'acquisition_scope': 'bulk'}
    state['jobs'][job_id] = job
    return job


def provider_adapter(args):
    validate_age(args.kwickpos_max_age_hours)
    if args.order_mode not in ('pickup', 'both'):
        raise KwickError('unsupported_order_mode')
    if args.run and not args.status and not args.once:
        raise KwickError('development_requires_once')

    def targets():
        paths = [args.restaurants]
        if not args.kwickpos_cohort_only:
            paths.append(args.kwickpos_discovery_state)
        return discover_targets(paths)

    def current(target):
        return metrics(output_path(args.output_dir, target), target, args.kwickpos_max_age_hours)

    def completed(all_targets):
        return {(target.key, 'pickup') for target in all_targets
                if (state := current(target))['accepted'] and state['menu_complete']}

    def recent(all_targets, cooldown):
        stamp = datetime.now(timezone.utc)
        return {target.key for target in all_targets if (row := current(target)['latest_attempt'])
                and stamp - cooldown <= instant(row['started_at']) <= stamp}

    def blocked(all_targets):
        return {(target.key, 'pickup'): {'reason': state['failure_kind']} for target in all_targets
                if (state := current(target))['failure_effect'] == 'target' and not args.clear_blocked_work}

    return HarvestProvider('kwickpos', ('pickup',), targets, completed, recent,
                           lambda target, mode: output_path(args.output_dir, target, mode),
                           lambda profile, target, mode, sample, state: launch(profile, target, mode, sample, args, state),
                           blocked)


def main():
    import orchestrate_doordash_harvests as doordash

    def interrupted(*_):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, interrupted)
    p = doordash.parser()
    p.description = __doc__
    p.set_defaults(restaurants=DEFAULT_TARGETS, output_dir=DEFAULT_OUTPUT_DIR, order_mode='pickup')
    add_options(p)
    p.add_argument('--target-json', help=argparse.SUPPRESS)
    p.add_argument('--run-id', help=argparse.SUPPRESS)
    args = p.parse_args()
    return worker(args) if args._worker else run_dispatch(args, [provider_adapter(args)])


if __name__ == '__main__':
    raise SystemExit(main())
