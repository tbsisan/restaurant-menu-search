#!/usr/bin/env python3
"""Opt-in SpotOn persistent-batch adapter for the shared harvest scheduler."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import uuid
from zoneinfo import ZoneInfo

from menu_capture_control import Pacing
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint, CaptureLockedError
from menu_harvest_orchestrator_core import HarvestProvider, iso, run_dispatch, worker_profile_id
from resolve_proxy_env import resolve_profile, load_export_file
from scrape_network_policy import require_resolved_route
from spoton_contract import native_id
from spoton_harvest_targets import SpotOnTarget, discover_targets, batch_path
from spoton_harvest_metrics import harvest_metrics, assess_attempt, failure_effect, instant, matches_requested
from spoton_lifecycle import DEFAULT_MAX_AGE_HOURS, validate_age

ROOT = Path(__file__).resolve().parents[2]
SCRAPER = Path(__file__).with_name('scrape_spoton_menu.py')
DEFAULT_TARGETS = ROOT / 'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS = ROOT / 'external-data/menu-scraping/spoton-target-supplements.json'
DEFAULT_OUTPUT_DIR = ROOT / 'external-data/menu-scraping/spoton_spike'
DEFAULT_STATE = ROOT / 'external-data/raw-untracked/spoton-orchestrator-state.local.json'
DEFAULT_LOG_DIR = ROOT / 'external-data/raw-untracked/spoton-orchestrator-logs'
SCALAR_OPTIONS = ('server', 'max-request-attempts', 'latitude', 'longitude', 'timezone', 'max-age-hours')


def now(): return datetime.now(timezone.utc).isoformat()


def add_options(p, *, mixed=False):
    p.add_argument('--spoton-discovery-state', type=Path, default=DEFAULT_TARGETS if mixed else None)
    p.add_argument('--spoton-supplements', type=Path, default=DEFAULT_SUPPLEMENTS)
    p.add_argument('--spoton-cohort-only', action='store_true')
    p.add_argument('--spoton-pickup-at')
    p.add_argument('--spoton-item-location-id', help='restrict new batches to one root instead of category sampling')
    p.add_argument('--spoton-max-option-items', type=int, default=0, help='per-run request cap; preserves the full committed selection')
    p.add_argument('--spoton-max-age-hours', type=float, default=DEFAULT_MAX_AGE_HOURS)
    p.add_argument('--spoton-sample-seed', type=int)
    p.add_argument('--spoton-server', default='http://localhost:9377', help='official Camoufox REST endpoint')
    p.add_argument('--spoton-request-delay', nargs=2, type=float, default=(1., 2.))
    p.add_argument('--spoton-retry-delay', nargs=2, type=float, default=(3., 6.))
    p.add_argument('--spoton-max-request-attempts', type=int, default=2)
    p.add_argument('--spoton-latitude', type=float, default=42.214)
    p.add_argument('--spoton-longitude', type=float, default=-83.15)
    p.add_argument('--spoton-timezone', default='America/Detroit')


def validate_settings(args):
    if args.run and not args.status and not args.once: raise ValueError('SpotOn development dispatch requires --once')
    if args.spoton_item_location_id is not None: native_id(args.spoton_item_location_id)
    validate_age(args.spoton_max_age_hours)
    if type(args.spoton_max_option_items) is not int or args.spoton_max_option_items < 0: raise ValueError('Detail limit must be nonnegative')
    if args._worker and not args.spoton_item_location_id and (args.mean_per_section is None or not math.isfinite(args.mean_per_section) or args.mean_per_section <= 0):
        raise ValueError('Sampled SpotOn worker needs a positive category mean')
    if type(args.spoton_max_request_attempts) is not int or args.spoton_max_request_attempts < 1: raise ValueError('Attempts must be positive')
    pacing = Pacing({'request': args.spoton_request_delay, 'retry': args.spoton_retry_delay})
    pacing.draw('request'); pacing.draw('retry')
    for value, limit in ((args.spoton_latitude, 90), (args.spoton_longitude, 180)):
        if not math.isfinite(value) or not -limit <= value <= limit: raise ValueError('Invalid SpotOn geolocation')
    ZoneInfo(args.spoton_timezone)
    if args.spoton_pickup_at not in (None, 'asap'): instant(args.spoton_pickup_at)


def forward_options(args, *, prefix=''):
    command = []
    for option in SCALAR_OPTIONS: command += ['--' + prefix + option, str(getattr(args, 'spoton_' + option.replace('-', '_')))]
    for option in ('pickup-at', 'item-location-id'):
        if value := getattr(args, 'spoton_' + option.replace('-', '_')): command += ['--' + prefix + option, value]
    for option in ('request-delay', 'retry-delay'): command += ['--' + prefix + option, *map(str, getattr(args, 'spoton_' + option.replace('-', '_')))]
    command += ['--' + prefix + ('max-option-items' if prefix else 'detail-limit'), str(args.spoton_max_option_items)]
    if args.spoton_sample_seed is not None: command += ['--' + prefix + 'sample-seed', str(args.spoton_sample_seed)]
    return command


def record_worker_failure(output, target, run_id, started, kind):
    """Invalidate previous success even if the scraper never started/wrote."""
    try:
        with capture_lock(str(output) + '.lock'):
            work = load_checkpoint(str(output) + '.checkpoint.json')
            reports = [r for r in (load_checkpoint(str(output) + '.attempts.json'), (work or {}).get('last_attempt')) if r]
            # A resolved alias can legitimately change source_url after fulfillment.
            allowed = {target.ordering_url, *target.entry_urls, (work or {}).get('source_url')}
            if any(r.get('platform') != 'spoton' or r.get('source_url') not in allowed for r in reports): raise ValueError('Foreign attempt')
            report = max(reports, key=lambda r: instant(r['started_at'])) if reports else None
            if report and report.get('run_id') != run_id and instant(report['started_at']) >= instant(started): return 'newer_attempt_owns_output'
            report = copy.deepcopy(report) if report and report.get('run_id') == run_id else {}
            report.update(schema_version=1, platform='spoton', source_url=report.get('source_url', target.ordering_url),
                order_mode='pickup', run_id=run_id, started_at=report.get('started_at', started), finished_at=now(), complete=False,
                status='interrupted' if kind == 'interrupted' else 'failed', diagnostic={'kind': kind, 'phase': 'fleet_worker'})
            if work is not None:
                work.update(last_attempt=report, status=report['status']); atomic_json(str(output) + '.checkpoint.json', work)
            atomic_json(str(output) + '.attempts.json', report)
    except (OSError, ValueError, KeyError, TypeError, CaptureLockedError) as error: return type(error).__name__
    return None


def run_scraper(command, *, env):
    child = subprocess.Popen(command, env=env)
    try: return child.wait()
    except KeyboardInterrupt:
        child.terminate()
        try: child.wait(timeout=30)
        except subprocess.TimeoutExpired: child.kill(); child.wait(timeout=5)
        raise


def worker(args):
    try:
        target = SpotOnTarget(**json.loads(args.target_json))
    except (OSError, ValueError, KeyError, TypeError) as error:
        # Changed/invalid saved identity is a target error, before any browser use.
        atomic_json(args.done_file, {'finished_at': iso(), 'exit_code': 2, 'unproductive': False,
            'target_failure': {'reason': 'evidence_invalid'}, 'attempt_report_write_error': None,
            'metrics': {'accepted': False, 'runtime_verified': False, 'state': 'damaged',
                'failure_kind': 'evidence_invalid', 'failure_effect': 'target', 'profile_health_effect': 'neutral',
                'evidence_issues': [{'area': 'saved_target', 'reason': type(error).__name__}]}})
        return 2
    profile = worker_profile_id(args.profile_id)
    output = Path(args.output); run_id = args.run_id or uuid.uuid4().hex; started = now()
    reader_age = args.spoton_max_age_hours
    try: validate_age(reader_age)
    except ValueError: reader_age = DEFAULT_MAX_AGE_HOURS
    before = harvest_metrics(output, target, max_age_hours=reader_age); code = 1; kind = write_error = None
    try:
        validate_settings(args)
        if args.mode != 'pickup': code, kind = 2, 'unsupported_order_mode'
        elif before['state'] == 'damaged': code, kind = 3, 'evidence_invalid'
        else:
            try:
                values = resolve_profile(json.loads(Path(args.pool).read_text()), json.loads(Path(args.profile_map).read_text()), profile, load_export_file(Path(args.secrets)))
                require_resolved_route(values, 'SpotOn worker')
                if values.get('CAMOUFOX_PROXY_KIND', values.get('CAMOFOX_PROXY_KIND')) not in ('static', 'datacenter'): raise ValueError('Datacenter route required')
            except (OSError, ValueError, KeyError, TypeError, RuntimeError): code, kind = 5, 'route_configuration_error'
            else:
                env = {k: v for k, v in os.environ.items() if not k.startswith(('CAMOUFOX_PROXY_', 'CAMOFOX_PROXY_')) and k not in ('CAMOUFOX_USER_ID', 'CAMOFOX_USER_ID')}
                env.update({k.replace('CAMOFOX_', 'CAMOUFOX_', 1): v for k, v in values.items()})
                command = [sys.executable, str(SCRAPER), target.request_url, str(output), '--user', profile, '--run-id', run_id, '--order-mode', 'pickup'] + forward_options(args)
                if not args.spoton_item_location_id: command += ['--mean-per-category', str(args.mean_per_section)]
                for key in ('merchant', 'location'):
                    if value := getattr(target, 'expected_' + key + '_id'): command += ['--expected-' + key + '-id', value]
                code = run_scraper(command, env=env)
                check = assess_attempt(output, target, run_id, code, max_age_hours=reader_age, requested_pickup_at=args.spoton_pickup_at); report = check['latest_attempt'] or {}
                if code == 0 and not check['accepted']: code, kind = 2, 'evidence_invalid' if check['state'] == 'damaged' else 'current_run_not_verified'
                elif code != 0 and (report.get('run_id') != run_id or report.get('status') == 'running'):
                    kind = 'interrupted' if code in (130, -2, -15) else 'worker_process_failed'
    except KeyboardInterrupt: code, kind = 130, 'interrupted'
    except OSError: code, kind = 3, 'worker_process_failed'
    except (ValueError, RuntimeError): code, kind = 2, 'worker_configuration_error'
    finally:
        if kind: write_error = 'evidence_invalid' if before['state'] == 'damaged' else record_worker_failure(output, target, run_id, started, kind)
        check = assess_attempt(output, target, run_id, code, max_age_hours=reader_age, requested_pickup_at=args.spoton_pickup_at)
        if kind:
            effect = failure_effect(kind)
            check.update(accepted=False, failure_kind=kind, failure_effect=effect, unproductive=False, profile_health_effect='neutral', target_failure={'reason': kind} if effect == 'target' else None)
        check.update(successful_before=before['successful'], successful_after=check['successful'])
        atomic_json(args.done_file, {'finished_at': iso(), 'exit_code': code, 'metrics': check, 'unproductive': check['unproductive'],
            'target_failure': check['target_failure'], 'attempt_report_write_error': write_error})
    return code


def launch_worker(*, profile_id, target, mode, mean_per_section, args, state):
    if mode != 'pickup': raise ValueError('SpotOn supports pickup only')
    output = batch_path(args.output_dir, target); run_id = uuid.uuid4().hex; job_id = run_id[:12]
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log = args.log_dir / (job_id + '.log'); done = args.log_dir / (job_id + '.done.json')
    command = [sys.executable, str(Path(__file__).resolve()), '--_worker', '--profile-id', profile_id, '--target-json', json.dumps(target.__dict__),
        '--output', str(output), '--done-file', str(done), '--mode', mode, '--run-id', run_id,
        '--mean-per-section', str(mean_per_section),
        '--pool', str(args.pool), '--profile-map', str(args.profile_map), '--secrets', str(args.secrets)] + forward_options(args, prefix='spoton-')
    seed = args.spoton_sample_seed if args.spoton_sample_seed is not None else int(run_id[:16], 16)
    if args.spoton_sample_seed is None: command += ['--spoton-sample-seed', str(seed)]
    with log.open('w') as handle: process = subprocess.Popen(command, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
    job = {'job_id': job_id, 'run_id': run_id, 'pid': process.pid, 'profile_id': profile_id, 'target_key': target.key, 'target_name': target.name,
        'city': target.city, 'mode': mode, 'worker_scope': 'persistent_batch', 'sampling_applied': not bool(args.spoton_item_location_id),
        'mean_per_section': mean_per_section, 'sample_seed': seed,
        'started_at': iso(), 'output': str(output), 'log': str(log), 'done_file': str(done), 'status': 'running'}
    state['jobs'][job_id] = job
    return job


def provider_adapter(args):
    validate_settings(args)
    def targets():
        paths = [args.restaurants] if args.spoton_cohort_only else [args.restaurants, args.spoton_discovery_state, args.spoton_supplements]
        result = discover_targets(paths)
        if not result: raise ValueError('No saved SpotOn ordering URLs; provider mentions alone are not runnable')
        return result
    def metrics(target):
        try: return harvest_metrics(batch_path(args.output_dir, target), target, max_age_hours=args.spoton_max_age_hours)
        except ValueError: return {'state': 'damaged', 'latest_attempt': None, 'failure_kind': 'output_lookup_ambiguous', 'failure_effect': 'target'}
    def recent(values, cooldown):
        clock = datetime.now(timezone.utc)
        return {t.key for t in values if (r := metrics(t)['latest_attempt']) and clock - cooldown <= instant(r['started_at']) <= clock}
    def blocked(values):
        return {(t.key, 'pickup'): {'reason': m['failure_kind']} for t in values if (m := metrics(t))['state'] == 'damaged'
            or not args.clear_blocked_work and m['failure_effect'] == 'target'}
    def completed(values):
        return {(t.key, 'pickup') for t in values if (m := metrics(t)).get('runtime_verified') and m.get('menu_complete')
                and matches_requested(m.get('context'), args.spoton_pickup_at)}
    return HarvestProvider('spoton', ('pickup',), targets, completed, recent,
        lambda target, mode: batch_path(args.output_dir, target, mode),
        lambda profile, target, mode, mean, state: launch_worker(profile_id=profile, target=target, mode=mode, mean_per_section=mean, args=args, state=state), blocked)


def parser():
    import orchestrate_doordash_harvests as dd
    p = dd.parser(); p.description = __doc__
    p.set_defaults(restaurants=DEFAULT_TARGETS, output_dir=DEFAULT_OUTPUT_DIR, state=DEFAULT_STATE, log_dir=DEFAULT_LOG_DIR, order_mode='pickup')
    add_options(p); p.add_argument('--target-json', help='internal target'); p.add_argument('--run-id')
    return p


def main():
    def interrupted(*_): raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted); args = parser().parse_args()
    if args._worker:
        if not all(getattr(args, k) for k in ('target_json', 'output', 'done_file', 'profile_id')): raise SystemExit('Internal SpotOn worker missing arguments')
        return worker(args)
    if args.order_mode != 'pickup': raise ValueError('SpotOn supports pickup only')
    return run_dispatch(args, [provider_adapter(args)])


if __name__ == '__main__': raise SystemExit(main())
