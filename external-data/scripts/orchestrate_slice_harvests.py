#!/usr/bin/env python3
"""Opt-in Slice fleet adapter for persistent, verified pickup menu batches."""
from __future__ import annotations

import argparse
import copy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
import re
import subprocess
import signal
import sys
from urllib.parse import urlsplit
import uuid
from zoneinfo import ZoneInfo

from menu_capture_control import Pacing
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint, read_artifact, CaptureLockedError
from menu_harvest_orchestrator_core import HarvestProvider, iso, run_dispatch, sampling_cli_flags, worker_profile_id
from resolve_proxy_env import resolve_profile, load_export_file
from scrape_network_policy import require_resolved_route
from scrape_slice_menu import REQUEST_DELAY, RETRY_DELAY
from slice_capture_storage import DEFAULT_MAX_AGE_HOURS, validate_age
from slice_harvest_metrics import harvest_metrics, assess_attempt, failure_effect
from slice_contract import canonical_url, stable_id

ROOT = Path(__file__).resolve().parents[2]
SCRAPER = Path(__file__).with_name('scrape_slice_menu.py')
DEFAULT_TARGETS = ROOT/'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS = ROOT/'external-data/menu-scraping/slice-target-supplements.json'
DEFAULT_OUTPUT_DIR = ROOT/'external-data/menu-scraping/slice_spike'
DEFAULT_STATE = ROOT/'external-data/raw-untracked/slice-orchestrator-state.local.json'
DEFAULT_LOG_DIR = ROOT/'external-data/raw-untracked/slice-orchestrator-logs'
HOSTS = ('slicelife.com', 'www.slicelife.com')
CLOSED = ('permanently_closed', 'temporarily_closed', 'resolution_failed')
SUFFIXES = ('.checkpoint.json', '.attempts.json')


def normalized(value):
    return ' '.join(value.split()).casefold()


@dataclass(frozen=True)
class SliceTarget:
    name: str
    city: str
    ordering_url: str
    expected_shop_id: str | None = None
    aliases: tuple = ()
    provenance: tuple = ()

    def __post_init__(self):
        if any(not isinstance(v, str) or not v.strip() for v in (self.name, self.city)):
            raise ValueError('Slice target lacks name/city')
        object.__setattr__(self, 'ordering_url', canonical_url(self.ordering_url))
        if self.expected_shop_id is not None: stable_id(self.expected_shop_id)
        object.__setattr__(self, 'aliases', tuple(self.aliases))
        object.__setattr__(self, 'provenance', tuple(self.provenance))

    @property
    def key(self):
        # The saved URL identifies work before we know the numeric source ID.
        # The scraper validates both its web slug and captured numeric shop ID.
        return self.ordering_url.split('/restaurants/', 1)[1].removesuffix('/menu')


class Links(HTMLParser):
    def __init__(self):
        super().__init__(); self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a': self.urls.extend(v for k, v in attrs if k == 'href' and v)


def target_rows(path):
    path = Path(path); data = path.read_bytes()
    if path.suffix == '.jsonl':
        rows = [json.loads(line) for line in data.decode().splitlines() if line.strip()]
    elif path.suffix == '.json':
        value = json.loads(data)
        if not isinstance(value, dict) or value.get('schema_version') != 1 or not isinstance(value.get('targets'), list):
            raise ValueError('Expected schema1 Slice supplemental targets')
        rows = value['targets']
    else:
        rows = []
        for line in data.decode().splitlines():
            if not line.startswith('|'): continue
            cells = [c.strip() for c in line.strip().strip('|').split('|')]
            if cells and cells[0].isdigit(): cells = cells[1:]
            if len(cells) < 3: continue
            for url in re.findall(r'https://[^\s<>\[\]\(\)`]+', ' '.join(cells[2:])):
                if urlsplit(url).hostname in HOSTS:
                    rows.append({'name': cells[0], 'city': cells[1], 'ordering_url': url})
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise ValueError('Invalid Slice target record')
    return rows, hashlib.sha256(data).hexdigest()


def discover_targets(paths):
    """Saved direct links only. A provider mention is not a runnable target."""
    sources = [(Path(p), *target_rows(p)) for p in dict.fromkeys(paths) if p is not None]
    closed_names = {(normalized(r['name']), normalized(r['city'])) for _, rows, _ in sources for r in rows
        if r.get('result') in CLOSED and isinstance(r.get('name'), str) and isinstance(r.get('city'), str)}
    def urls(row):
        values = row.get('ordering_urls', [])
        if not isinstance(values, list): raise ValueError('Slice ordering_urls must be a list')
        return [row[k] for k in ('ordering_url', 'slice_url', 'pos_url') if row.get(k)] + values
    closed_urls = {canonical_url(u) for _, rows, _ in sources for r in rows if r.get('result') in CLOSED
        for u in urls(r) if urlsplit(u).hostname in HOSTS}
    targets, shop_urls = {}, {}
    for path, rows, sha in sources:
        for number, row in enumerate(rows, 1):
            for url in dict.fromkeys(urls(row)):
                if urlsplit(url).hostname not in HOSTS or row.get('result') in CLOSED: continue
                target = SliceTarget(row.get('name'), row.get('city'), url, row.get('expected_shop_id'))
                if target.ordering_url in closed_urls or (normalized(target.name), normalized(target.city)) in closed_names: continue
                evidence = row.get('link_evidence')
                if evidence is not None:
                    links = Links(); links.feed(read_artifact(evidence).decode())
                    found = []
                    for href in links.urls:
                        try: found.append(canonical_url(href))
                        except ValueError: pass
                    if target.ordering_url not in found:
                        raise ValueError('Recovered Slice URL missing from hashed link evidence')
                provenance = {'path': str(path), 'sha256': sha, 'record': number,
                    'record_id': row.get('osm_id') or row.get('external_source_id'), 'recorded_url': url}
                if evidence: provenance['link_evidence'] = evidence
                prior = targets.get(target.key)
                if prior:
                    if normalized(prior.city) != normalized(target.city) or (prior.expected_shop_id and
                            target.expected_shop_id and prior.expected_shop_id != target.expected_shop_id):
                        raise ValueError('Conflicting Slice store identity')
                    target = replace(prior, expected_shop_id=prior.expected_shop_id or target.expected_shop_id,
                        aliases=tuple(dict.fromkeys((*prior.aliases, target.name))) if target.name != prior.name else prior.aliases,
                        provenance=(*prior.provenance, provenance))
                else: target = replace(target, provenance=(provenance,))
                if target.expected_shop_id:
                    other = shop_urls.setdefault(target.expected_shop_id, target.ordering_url)
                    if other != target.ordering_url: raise ValueError('Multiple Slice URLs for one shop ID')
                targets[target.key] = target
    return list(targets.values())


def batch_path(root, target, mode='pickup'):
    if mode != 'pickup': raise ValueError('Slice supports verified pickup only')
    root = Path(root)/mode
    canonical = root/(hashlib.sha256(target.ordering_url.encode()).hexdigest()+'.json')
    candidates = {canonical} if any(Path(str(canonical)+s).exists() for s in ('', *SUFFIXES)) else set()
    for path in root.glob('*.json'):
        output = path
        for suffix in SUFFIXES:
            if str(path).endswith(suffix):
                output = Path(str(path).removesuffix(suffix)); break
        try:
            value = load_checkpoint(path)
            if (value.get('platform') == 'slice' and value.get('order_mode') == mode and
                    canonical_url(value.get('source_url')) == target.ordering_url):
                candidates.add(output)
        except (OSError, ValueError, TypeError):
            pass  # A valid sibling can identify a damaged alias; canonical is never skipped.
    if len(candidates) > 1: raise ValueError('Multiple Slice outputs for one restaurant; reconcile paths before dispatch')
    return next(iter(candidates), canonical)


def timestamp(value):
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None: raise ValueError('Slice attempt time must include timezone')
    return instant.timestamp()


def add_options(parser, *, mixed=False):
    parser.add_argument('--slice-discovery-state', type=Path, default=DEFAULT_TARGETS if mixed else None)
    parser.add_argument('--slice-supplements', type=Path, default=DEFAULT_SUPPLEMENTS)
    parser.add_argument('--slice-cohort-only', action='store_true', help='use only saved links in --restaurants')
    parser.add_argument('--slice-item-id', help='restrict new batches to one explicit product instead of category sampling')
    parser.add_argument('--slice-max-option-items', type=int, default=0, help='per-run detail cap; committed selection survives the cap')
    parser.add_argument('--slice-max-age-hours', type=float, default=DEFAULT_MAX_AGE_HOURS)
    parser.add_argument('--slice-sample-seed', type=int)
    parser.add_argument('--slice-request-delay', type=float, nargs=2, default=REQUEST_DELAY)
    parser.add_argument('--slice-retry-delay', type=float, nargs=2, default=RETRY_DELAY)
    parser.add_argument('--slice-max-request-attempts', type=int, default=2)
    parser.add_argument('--slice-latitude', type=float, default=42.2140517)
    parser.add_argument('--slice-longitude', type=float, default=-83.1869847)
    parser.add_argument('--slice-timezone', default='America/Detroit')


def validate_settings(args):
    validate_age(args.slice_max_age_hours)
    if type(args.slice_max_option_items) is not int or args.slice_max_option_items < 0: raise ValueError('Slice detail cap must be nonnegative')
    if args.slice_item_id is not None: stable_id(args.slice_item_id)
    target_fraction = getattr(args, 'target_fraction', None)
    max_per_section = getattr(args, 'max_per_section', None)
    raw_overlap = getattr(args, 'overlap_rate', 0.0)
    overlap_rate = 0.0 if raw_overlap is None else raw_overlap
    if target_fraction is not None and (isinstance(target_fraction, bool) or not math.isfinite(target_fraction) or not (0 < target_fraction <= 1.0)):
        raise ValueError('Slice target fraction must be in (0, 1]')
    if max_per_section is not None and (type(max_per_section) is not int or max_per_section < 1):
        raise ValueError('Slice max per section must be a positive integer')
    if isinstance(overlap_rate, bool) or not math.isfinite(overlap_rate) or not (0.0 <= overlap_rate <= 1.0):
        raise ValueError('Slice overlap rate must be in [0, 1]')
    if args._worker and not args.slice_item_id:
        if args.mean_per_section is not None and target_fraction is not None:
            raise ValueError('Choose either category mean or target fraction for Slice worker')
        if target_fraction is None and (args.mean_per_section is None or isinstance(args.mean_per_section, bool)
                                        or not math.isfinite(args.mean_per_section) or args.mean_per_section <= 0):
            raise ValueError('Slice sampled worker needs a positive category mean or target fraction')
    if type(args.slice_max_request_attempts) is not int or args.slice_max_request_attempts < 1:
        raise ValueError('Slice request attempts must be positive')
    pacing = Pacing({'request': args.slice_request_delay, 'retry': args.slice_retry_delay})
    pacing.draw('request'); pacing.draw('retry')
    for value, limit in ((args.slice_latitude, 90), (args.slice_longitude, 180)):
        if not math.isfinite(value) or not -limit <= value <= limit: raise ValueError('Invalid Slice geolocation')
    ZoneInfo(args.slice_timezone)


def record_worker_failure(output, target, run_id, started, kind):
    try:
        with capture_lock(str(output)+'.lock'):
            report = load_checkpoint(str(output)+'.attempts.json')
            if report is None:
                checkpoint = load_checkpoint(str(output)+'.checkpoint.json') or {}
                mirror = checkpoint.get('last_attempt')
                if isinstance(mirror, dict) and mirror.get('run_id') == run_id:
                    if mirror.get('platform') != 'slice' or mirror.get('source_url') != target.ordering_url:
                        raise ValueError('Foreign checkpoint attempt')
                    report = copy.deepcopy(mirror)
            if report and report.get('run_id') != run_id and timestamp(report['started_at']) >= timestamp(started):
                return 'newer_attempt_owns_output'
            report = report if report and report.get('run_id') == run_id else {}
            report.update(schema_version=1, platform='slice', source_url=target.ordering_url, order_mode='pickup',
                run_id=run_id, started_at=report.get('started_at', started), finished_at=iso(), complete=False,
                status='interrupted' if kind == 'interrupted' else 'failed', diagnostic={'kind': kind, 'phase': 'fleet_worker'})
            atomic_json(str(output)+'.attempts.json', report)
    except (OSError, ValueError, KeyError, TypeError, CaptureLockedError) as error:
        return type(error).__name__
    return None


def run_scraper(command, *, env):
    """Forward graceful interruption so the child can checkpoint and clean up."""
    process = subprocess.Popen(command, env=env)
    try:
        return process.wait()
    except KeyboardInterrupt:
        process.terminate()
        try: process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill(); process.wait(timeout=5)
        raise


def worker(args):
    target = SliceTarget(**json.loads(args.target_json))
    profile = worker_profile_id(args.profile_id)
    output, run_id, started = Path(args.output), args.run_id or uuid.uuid4().hex, iso()
    code, kind, write_error = 1, None, None
    age = args.slice_max_age_hours
    reader_age = age if not isinstance(age, bool) and math.isfinite(age) and age > 0 else DEFAULT_MAX_AGE_HOURS
    before = harvest_metrics(output, target, max_age_hours=reader_age)
    try:
        validate_settings(args)
        if args.mode != 'pickup': code, kind = 2, 'unsupported_order_mode'
        elif before['state'] == 'damaged': code, kind = 3, 'evidence_invalid'
        else:
            try:
                resolved = resolve_profile(json.loads(Path(args.pool).read_text()), json.loads(Path(args.profile_map).read_text()),
                    profile, load_export_file(Path(args.secrets)))
                require_resolved_route(resolved, 'Slice worker')
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                code, kind = 5, 'route_configuration_error'
            else:
                env = {k:v for k,v in os.environ.items() if not k.startswith(('CAMOUFOX_PROXY_', 'CAMOFOX_PROXY_'))
                    and k not in ('CAMOUFOX_USER_ID', 'CAMOFOX_USER_ID')}
                env.update({k.replace('CAMOFOX_', 'CAMOUFOX_', 1):v for k,v in resolved.items()})
                command = [sys.executable, str(SCRAPER), target.ordering_url, str(output), '--user', profile,
                    '--run-id', run_id, '--order-mode', 'pickup']
                if target.expected_shop_id: command += ['--expected-shop-id', target.expected_shop_id]
                if args.slice_item_id: command += ['--item-id', args.slice_item_id]
                else:
                    if getattr(args, 'target_fraction', None) is not None:
                        command += ['--target-fraction', str(args.target_fraction)]
                    else:
                        command += ['--mean-per-category', str(args.mean_per_section)]
                    if getattr(args, 'max_per_section', None) is not None:
                        command += ['--max-per-section', str(args.max_per_section)]
                    if (getattr(args, 'overlap_rate', 0.0) or 0.0) > 0:
                        command += ['--overlap-rate', str(args.overlap_rate)]
                    if args.slice_sample_seed is not None: command += ['--sample-seed', str(args.slice_sample_seed)]
                command += ['--max-age-hours', str(args.slice_max_age_hours), '--detail-limit', str(args.slice_max_option_items)]
                for option in ('max-request-attempts', 'latitude', 'longitude', 'timezone'):
                    command += ['--'+option, str(getattr(args, 'slice_'+option.replace('-', '_')))]
                for option in ('request-delay', 'retry-delay'):
                    command += ['--'+option, *map(str, getattr(args, 'slice_'+option.replace('-', '_')))]
                code = run_scraper(command, env=env)
                assessment = assess_attempt(output, target, run_id, code, max_age_hours=reader_age)
                report = assessment['latest_attempt'] or {}
                if code == 0 and not assessment['accepted']:
                    code, kind = 2, 'evidence_invalid' if assessment['state'] == 'damaged' else 'current_run_not_verified'
                elif code != 0 and (report.get('run_id') != run_id or report.get('status') == 'running'):
                    kind = 'interrupted' if code in (130, -2, -15) else 'worker_process_failed'
    except KeyboardInterrupt: code, kind = 130, 'interrupted'
    except OSError: code, kind = 3, 'worker_process_failed'
    except (ValueError, RuntimeError): code, kind = 2, 'worker_configuration_error'
    finally:
        if kind:
            write_error = ('evidence_invalid' if before['state'] == 'damaged' else
                record_worker_failure(output, target, run_id, started, kind))
        assessment = assess_attempt(output, target, run_id, code, max_age_hours=reader_age)
        if kind:
            effect = failure_effect(kind)
            assessment.update(accepted=False, failure_kind=kind, failure_effect=effect,
                unproductive=False, profile_health_effect='neutral', target_failure={'reason': kind} if effect == 'target' else None)
        assessment.update(successful_before=before['successful'], successful_after=assessment['successful'])
        atomic_json(args.done_file, {'finished_at': iso(), 'exit_code': code, 'metrics': assessment,
            'unproductive': assessment['unproductive'], 'target_failure': assessment['target_failure'],
            'attempt_report_write_error': write_error})
    return code


def launch_worker(*, profile_id, target, mode, mean_per_section, args, state):
    if mode != 'pickup': raise ValueError('Slice supports verified pickup only')
    output, run_id = batch_path(args.output_dir, target), uuid.uuid4().hex
    job_id = run_id[:12]
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log, done = args.log_dir/(job_id+'.log'), args.log_dir/(job_id+'.done.json')
    sampling_flags = sampling_cli_flags(state, args, mean_per_section)
    command = [sys.executable, str(Path(__file__).resolve()), '--_worker', '--profile-id', profile_id,
        '--target-json', json.dumps(target.__dict__), '--output', str(output), '--done-file', str(done),
        '--mode', mode, '--run-id', run_id, *sampling_flags,
        '--pool', str(args.pool), '--profile-map', str(args.profile_map), '--secrets', str(args.secrets)]
    seed = args.slice_sample_seed if args.slice_sample_seed is not None else int(run_id[:16], 16)
    command += ['--slice-sample-seed', str(seed)]
    if args.slice_item_id: command += ['--slice-item-id', args.slice_item_id]
    for option in ('max-request-attempts', 'latitude', 'longitude', 'timezone', 'max-age-hours', 'max-option-items'):
        command += ['--slice-'+option, str(getattr(args, 'slice_'+option.replace('-', '_')))]
    for option in ('request-delay', 'retry-delay'):
        command += ['--slice-'+option, *map(str, getattr(args, 'slice_'+option.replace('-', '_')))]
    with log.open('w') as handle:
        process = subprocess.Popen(command, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
    ctx = (state or {}).get('_launch_sampling') if isinstance(state, dict) else None
    eff_fraction = (ctx or {}).get('target_fraction', getattr(args, 'target_fraction', None))
    eff_max_per_section = (ctx or {}).get('max_per_section', getattr(args, 'max_per_section', None))
    eff_overlap_rate = (ctx or {}).get('overlap_rate', getattr(args, 'overlap_rate', 0.0) or 0.0)
    job = {'job_id': job_id, 'run_id': run_id, 'pid': process.pid, 'profile_id': profile_id,
        'target_key': target.key, 'target_name': target.name, 'city': target.city, 'mode': mode,
        'worker_scope': 'persistent_batch', 'mean_per_section': mean_per_section, 'sampling_applied': not bool(args.slice_item_id), 'sample_seed': seed,
        'started_at': iso(), 'output': str(output), 'log': str(log), 'done_file': str(done), 'status': 'running'}
    if eff_fraction is not None:
        job['target_fraction'] = eff_fraction
    if eff_max_per_section is not None:
        job['max_per_section'] = eff_max_per_section
    if eff_overlap_rate and eff_overlap_rate > 0:
        job['overlap_rate'] = eff_overlap_rate
    state['jobs'][job_id] = job
    return job


def provider_adapter(args):
    validate_settings(args)
    def targets():
        paths = [args.restaurants] if args.slice_cohort_only else [args.restaurants, args.slice_discovery_state, args.slice_supplements]
        result = discover_targets(paths)
        if not result: raise ValueError('No saved Slice restaurant URLs found; provider mentions alone are not launchable')
        return result
    def metrics(target):
        try: return harvest_metrics(batch_path(args.output_dir, target), target, max_age_hours=args.slice_max_age_hours)
        except ValueError: return {'state': 'damaged', 'latest_attempt': None, 'failure_kind': 'output_lookup_ambiguous', 'failure_effect': 'target'}
    def recent(values, cooldown):
        now = datetime.now(timezone.utc).timestamp()
        return {t.key for t in values if (r := metrics(t)['latest_attempt']) and
            now-cooldown.total_seconds() <= timestamp(r['started_at']) <= now}
    def blocked(values):
        return {(t.key, 'pickup'): {'reason': m['failure_kind']} for t in values if
            (m := metrics(t))['state'] == 'damaged' or (not args.clear_blocked_work and m['failure_effect'] == 'target')}
    return HarvestProvider('slice', ('pickup',), targets,
        lambda values: {(t.key, 'pickup') for t in values if metrics(t).get('artifact_complete')}, recent,
        lambda target, mode: batch_path(args.output_dir, target, mode),
        lambda profile, target, mode, mean, state: launch_worker(profile_id=profile, target=target, mode=mode,
            mean_per_section=mean, args=args, state=state), blocked)


def parser():
    import orchestrate_doordash_harvests as dd
    p = dd.parser(); p.description = __doc__
    p.set_defaults(restaurants=DEFAULT_TARGETS, output_dir=DEFAULT_OUTPUT_DIR, state=DEFAULT_STATE,
        log_dir=DEFAULT_LOG_DIR, order_mode='pickup')
    add_options(p)
    p.add_argument('--target-json', help=argparse.SUPPRESS)
    p.add_argument('--run-id', help=argparse.SUPPRESS)
    return p


def main():
    def interrupted(*_): raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    args = parser().parse_args()
    if args._worker:
        if not all(getattr(args, k) for k in ('target_json', 'output', 'done_file', 'profile_id')):
            raise SystemExit('Internal Slice worker missing target/output/profile')
        return worker(args)
    if args.order_mode != 'pickup': raise ValueError('Slice supports verified pickup only')
    return run_dispatch(args, [provider_adapter(args)])


if __name__ == '__main__':
    raise SystemExit(main())
