#!/usr/bin/env python3
"""SkyTab/Shift4 pickup adapter for the shared menu fleet; dry-run by default."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import uuid
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from menu_capture_control import Pacing
from menu_capture_storage import (atomic_json, capture_lock, load_checkpoint,
    read_artifact, CheckpointError, CaptureLockedError)
from menu_harvest_orchestrator_core import HarvestProvider, iso, run_dispatch, worker_profile_id
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_network_policy import require_resolved_route
from scrape_skytab_menu import REQUEST_DELAY, RETRY_DELAY, MAX_ATTEMPTS
from skytab_coverage import read_coverage, record_failure
from skytab_data import SkyTabError, store_id
from skytab_harvest_metrics import harvest_metrics, assess_attempt, failure_effect, timestamp

ROOT = Path(__file__).resolve().parents[2]
SCRAPER = ROOT/'external-data/scripts/scrape_skytab_menu.py'
DEFAULT_TARGETS = ROOT/'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS = ROOT/'external-data/menu-scraping/skytab-target-supplements.json'
DEFAULT_OUTPUT_DIR = ROOT/'external-data/menu-scraping/skytab_spike'
DEFAULT_STATE = ROOT/'external-data/raw-untracked/skytab-orchestrator-state.local.json'
DEFAULT_LOG_DIR = ROOT/'external-data/raw-untracked/skytab-orchestrator-logs'
DEFAULT_MAX_AGE_HOURS = 24.
HOSTS = ('online.skytab.com', 'olo.shift4.com')
CLOSED = ('permanently_closed', 'temporarily_closed', 'resolution_failed')
SUFFIXES = ('.checkpoint.json', '.coverage.json', '.attempts.json')


def source_url(value):
    parts = urlsplit(value)
    try:
        ident = store_id(value)
    except SkyTabError as error:
        raise ValueError('Expected an HTTPS SkyTab/Shift4 restaurant URL') from error
    # Links to items/settings and referral flags are provenance, not a verified
    # ordering context. Start on the landing page and verify pickup natively.
    return urlunsplit(('https', parts.hostname, '/'+ident, '', ''))


def normalized(value):
    return ' '.join(value.split()).casefold()


@dataclass(frozen=True)
class SkyTabTarget:
    name: str
    city: str
    ordering_url: str
    aliases: tuple = ()
    provenance: tuple = ()

    def __post_init__(self):
        if any(not isinstance(v, str) or not v.strip() for v in (self.name, self.city)):
            raise ValueError('SkyTab target lacks name/city')
        object.__setattr__(self, 'ordering_url', source_url(self.ordering_url))
        object.__setattr__(self, 'aliases', tuple(self.aliases))
        object.__setattr__(self, 'provenance', tuple(self.provenance))

    @property
    def key(self):
        return store_id(self.ordering_url)


class Links(HTMLParser):
    def __init__(self):
        super().__init__(); self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.urls.extend(value for key, value in attrs if key == 'href' and value)


def target_rows(path):
    path = Path(path)
    data = path.read_bytes()
    if path.suffix == '.jsonl':
        rows = [json.loads(line) for line in data.decode().splitlines() if line.strip()]
    elif path.suffix == '.json':
        value = json.loads(data)
        if not isinstance(value, dict) or value.get('schema_version') != 1 or not isinstance(value.get('targets'), list):
            raise ValueError('Expected schema1 SkyTab supplemental targets')
        rows = value['targets']
    else:
        rows = []
        for line in data.decode().splitlines():
            if not line.startswith('|'):
                continue
            cells = [c.strip() for c in line.strip().strip('|').split('|')]
            if cells and cells[0].isdigit():
                cells = cells[1:]
            if len(cells) >= 3:
                for url in dict.fromkeys(re.findall(r'https://[^\s<>\[\]\(\)`]+', ' '.join(cells[2:]))):
                    if urlsplit(url).hostname in HOSTS:
                        rows.append({'name': cells[0], 'city': cells[1], 'ordering_url': url})
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError('Invalid SkyTab target record')
    return rows, hashlib.sha256(data).hexdigest()


def discover_targets(paths):
    """Merge saved direct URLs, never provider-presence labels or Olo links."""
    sources = [(Path(p), *target_rows(p)) for p in dict.fromkeys(paths) if p is not None]
    closed_names = {(normalized(r['name']), normalized(r['city'])) for _, rows, _ in sources for r in rows
        if r.get('result') in CLOSED and isinstance(r.get('name'), str) and isinstance(r.get('city'), str)}
    closed_ids = set()
    for _, rows, _ in sources:
        for row in rows:
            value = row.get('ordering_url') or row.get('skytab_url') or row.get('pos_url') or ''
            if row.get('result') in CLOSED and urlsplit(value).hostname in HOSTS:
                closed_ids.add(store_id(value))
    targets = {}
    for path, rows, sha in sources:
        for number, row in enumerate(rows, 1):
            values = row.get('ordering_urls', [])
            if not isinstance(values, list):
                raise ValueError('SkyTab ordering_urls must be a list')
            values = [row.get(k) for k in ('ordering_url', 'skytab_url', 'pos_url') if row.get(k)] + values
            for value in dict.fromkeys(values):
                if urlsplit(value).hostname not in HOSTS or row.get('result') in CLOSED:
                    continue
                target = SkyTabTarget(row.get('name'), row.get('city'), value)
                if target.key in closed_ids or (normalized(target.name), normalized(target.city)) in closed_names:
                    continue
                evidence = row.get('link_evidence')
                if evidence is not None:
                    parser = Links(); parser.feed(read_artifact(evidence).decode())
                    if not any(urlsplit(u).hostname in HOSTS and source_url(u) == target.ordering_url for u in parser.urls):
                        raise ValueError('Recovered SkyTab URL missing from hashed first-party evidence')
                provenance = {'path': str(path), 'sha256': sha, 'record': number,
                    'record_id': row.get('osm_id') or row.get('external_source_id'), 'recorded_url': value}
                if evidence:
                    provenance['link_evidence'] = evidence
                target = replace(target, provenance=(provenance,))
                prior = targets.get(target.key)
                if prior:
                    if normalized(prior.city) != normalized(target.city):
                        raise ValueError('Conflicting cities for one SkyTab store ID')
                    target = replace(prior, aliases=tuple(dict.fromkeys((*prior.aliases, target.name))) if target.name != prior.name else prior.aliases,
                        provenance=(*prior.provenance, *target.provenance))
                targets[target.key] = target
    return list(targets.values())


def parse_targets(path):
    return discover_targets([path])


def slug(value):
    return re.sub('[^a-z0-9]+', '-', value.casefold()).strip('-') or 'restaurant'


def batch_path(root, target, mode='pickup'):
    if mode != 'pickup':
        raise ValueError('SkyTab supports verified pickup only')
    root = Path(root)/mode
    canonical = root/f'{slug(target.name)}-{slug(target.city)}-{target.key}-skytab-pickup.json'
    # A damaged canonical file is evidence, not permission to start another
    # output. Multiple streams can conceal a newer failure; never pick by mtime.
    candidates = {canonical} if any(Path(str(canonical)+suffix).exists() for suffix in ('', *SUFFIXES)) else set()
    for path in root.glob('*.json'):
        output = path
        for suffix in SUFFIXES:
            if str(path).endswith(suffix):
                output = Path(str(path).removesuffix(suffix)); break
        try:
            value = load_checkpoint(path)
            if value.get('platform') != 'skytab' or value.get('order_mode', 'pickup') != mode:
                continue
            ident = value.get('store_id') or store_id(value['source_url'])
            if ident == target.key:
                candidates.add(output)
        except (OSError, ValueError, KeyError, TypeError, SkyTabError):
            if target.key in path.name:
                candidates.add(output)
    if len(candidates) > 1:
        raise ValueError('Multiple SkyTab outputs for one store; reconcile paths before dispatch')
    return next(iter(candidates), canonical)


def add_options(parser, *, mixed=False):
    parser.add_argument('--skytab-discovery-state', type=Path, default=DEFAULT_TARGETS if mixed else None,
        help='additional saved discovery JSONL to merge with --restaurants')
    parser.add_argument('--skytab-cohort-only', action='store_true',
        help='use only --restaurants; omit additional discovery and recovered targets')
    parser.add_argument('--skytab-supplements', type=Path, default=DEFAULT_SUPPLEMENTS,
        help='saved recovered URLs with hashed first-party link evidence')
    parser.add_argument('--skytab-no-supplements', action='store_const', const=None, dest='skytab_supplements')
    parser.add_argument('--skytab-order-mode', choices=('pickup',), default='pickup' if mixed else None)
    parser.add_argument('--skytab-max-age-hours', type=float, default=DEFAULT_MAX_AGE_HOURS)
    parser.add_argument('--skytab-max-option-items', type=int, default=0)
    parser.add_argument('--skytab-request-delay', nargs=2, type=float, default=REQUEST_DELAY, metavar=('MIN','MAX'))
    parser.add_argument('--skytab-retry-delay', nargs=2, type=float, default=RETRY_DELAY, metavar=('MIN','MAX'))
    parser.add_argument('--skytab-max-request-attempts', type=int, default=MAX_ATTEMPTS)
    parser.add_argument('--skytab-latitude', type=float, default=42.214)
    parser.add_argument('--skytab-longitude', type=float, default=-83.1494)
    parser.add_argument('--skytab-timezone', default='America/Detroit')


def validate_settings(args):
    if isinstance(args.skytab_max_age_hours,bool) or not math.isfinite(args.skytab_max_age_hours) or args.skytab_max_age_hours <= 0:
        raise ValueError('SkyTab max age must be positive and finite')
    if type(args.skytab_max_option_items) is not int or args.skytab_max_option_items < 0 or type(args.skytab_max_request_attempts) is not int or args.skytab_max_request_attempts < 1:
        raise ValueError('SkyTab detail cap must be nonnegative and request attempts positive')
    if not math.isfinite(args.skytab_latitude) or not -90 <= args.skytab_latitude <= 90 or not math.isfinite(args.skytab_longitude) or not -180 <= args.skytab_longitude <= 180:
        raise ValueError('Invalid SkyTab geolocation')
    ZoneInfo(args.skytab_timezone)
    pacing = Pacing({'request': args.skytab_request_delay, 'retry': args.skytab_retry_delay})
    pacing.draw('request'); pacing.draw('retry')
    if (args.skytab_order_mode or args.order_mode) != 'pickup':
        raise ValueError('SkyTab fleet supports verified pickup only')


def record_worker_failure(output, target, run_id, started, kind, *, interrupted=False):
    """Publish pre-scraper/process failures without replacing another worker."""
    try:
        with capture_lock(str(output)+'.lock'):
            prior = load_checkpoint(str(output)+'.attempts.json')
            if prior and prior.get('run_id') != run_id and timestamp(prior['started_at']) >= timestamp(started):
                return 'newer_attempt_owns_output'
            report = prior if prior and prior.get('run_id') == run_id else {}
            report.update(schema_version=1, platform='skytab', source_url=target.ordering_url,
                order_mode='pickup', run_id=run_id, started_at=report.get('started_at', started),
                finished_at=datetime.now(timezone.utc).isoformat(), status='interrupted' if interrupted else 'failed',
                diagnostic={'kind': kind, 'phase': 'fleet_worker', 'retryable': False})
            atomic_json(str(output)+'.attempts.json', report)
            index = read_coverage(output, target.key)
            record_failure(index, output, report)
        return None
    except (CheckpointError, CaptureLockedError, OSError, ValueError, KeyError, TypeError) as error:
        return type(error).__name__  # Preserve damaged/locked evidence, never overwrite it.


def worker(args):
    target = SkyTabTarget(**json.loads(args.target_json))
    profile = worker_profile_id(args.profile_id)
    output = Path(args.output)
    run_id = args.run_id or uuid.uuid4().hex
    started = datetime.now(timezone.utc).isoformat()
    # Invalid capture settings still need a safe historical diagnostic view;
    # validation below refuses the child, so this never authorizes a capture.
    age = args.skytab_max_age_hours
    reader_age = age if not isinstance(age,bool) and math.isfinite(age) and age>0 else DEFAULT_MAX_AGE_HOURS
    before = harvest_metrics(output, target.ordering_url, max_age_hours=reader_age)
    code, kind, write_error = 1, None, None
    try:
        validate_settings(args)
        if args.mode not in (None, 'pickup'):
            code, kind = 2, 'unsupported_order_mode'
        elif before['state'] == 'damaged':
            code, kind = 3, 'evidence_invalid'
        else:
            try:
                resolved = resolve_profile(json.loads(Path(args.pool).read_text()), json.loads(Path(args.profile_map).read_text()),
                    profile, load_export_file(Path(args.secrets)))
                require_resolved_route(resolved, 'SkyTab worker')
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                code, kind = 5, 'route_configuration_error'
            else:
                env = {k:v for k,v in os.environ.items() if not k.startswith(('CAMOUFOX_PROXY_', 'CAMOFOX_PROXY_'))
                    and k not in ('CAMOUFOX_USER_ID','CAMOFOX_USER_ID')}
                env.update({k.replace('CAMOFOX_', 'CAMOUFOX_', 1):v for k,v in resolved.items()})
                seed = args.skytab_sample_seed if args.skytab_sample_seed is not None else secrets.randbits(64)
                command = [sys.executable, str(SCRAPER), target.ordering_url, str(output), '--user', profile,
                    '--run-id', run_id, '--order-mode', 'pickup', '--mean-per-category', str(args.mean_per_section),
                    '--sample-seed', str(seed), '--detail-limit', str(args.skytab_max_option_items),
                    '--max-age-hours', str(args.skytab_max_age_hours), '--max-request-attempts', str(args.skytab_max_request_attempts),
                    '--request-delay', *map(str,args.skytab_request_delay), '--retry-delay', *map(str,args.skytab_retry_delay),
                    '--latitude', str(args.skytab_latitude), '--longitude', str(args.skytab_longitude), '--timezone', args.skytab_timezone]
                code = subprocess.run(command, env=env, check=False).returncode
                assessment = assess_attempt(output, target.ordering_url, run_id=run_id, exit_code=code,
                    before=before, max_age_hours=reader_age)
                if code == 0 and not assessment['accepted']:
                    code, kind = 2, 'current_run_not_verified'
                elif code != 0 and ((assessment['latest_attempt'] or {}).get('run_id') != run_id or
                        (assessment['latest_attempt'] or {}).get('status') == 'running'):
                    kind = 'interrupted' if code in (130,-2) else 'worker_process_failed'
    except KeyboardInterrupt:
        code, kind = 130, 'interrupted'
    except OSError:
        code, kind = 3, 'worker_process_failed'
    except (ValueError, RuntimeError):
        code, kind = 2, 'worker_configuration_error'
    finally:
        if kind:
            write_error = record_worker_failure(output, target, run_id, started, kind, interrupted=kind=='interrupted')
        assessment = assess_attempt(output, target.ordering_url, run_id=run_id, exit_code=code,
            before=before, max_age_hours=reader_age)
        if kind:  # Also truthful when a damaged/owned file prevented report publication.
            effect = failure_effect(kind)
            assessment.update(failure_kind=kind, failure_effect=effect, accepted=False,
                artifact_complete=False, restaurant_complete=False, unproductive=False, profile_health_effect='neutral',
                target_failure={'reason':kind} if effect=='target' else None)
        assessment.update(run_id=run_id, successful_before=before['successful'], successful_after=assessment['successful'])
        atomic_json(args.done_file, {'finished_at':iso(), 'exit_code':code, 'metrics':assessment,
            'unproductive':assessment['unproductive'], 'target_failure':assessment['target_failure'],
            'attempt_report_write_error':write_error})
    return code


def launch_worker(*, profile_id, target, mean_per_section, args, state, mode='pickup'):
    if mode != 'pickup':
        raise ValueError('SkyTab fleet supports verified pickup only')
    output = batch_path(args.output_dir, target)
    run_id = uuid.uuid4().hex
    job_id = run_id[:12]
    seed = int(run_id[:16],16)
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log, done = args.log_dir/(job_id+'.log'), args.log_dir/(job_id+'.done.json')
    command = [sys.executable, str(Path(__file__).resolve()), '--_worker', '--profile-id', profile_id,
        '--target-json', json.dumps(target.__dict__), '--output', str(output), '--done-file', str(done),
        '--mode', 'pickup', '--run-id', run_id, '--skytab-sample-seed', str(seed),
        '--mean-per-section', str(mean_per_section), '--pool', str(args.pool),
        '--profile-map', str(args.profile_map), '--secrets', str(args.secrets)]
    for option in ('max-age-hours','max-option-items','max-request-attempts','latitude','longitude','timezone'):
        command += ['--skytab-'+option,str(getattr(args,'skytab_'+option.replace('-','_')))]
    for option in ('request-delay','retry-delay'):
        command += ['--skytab-'+option,*map(str,getattr(args,'skytab_'+option.replace('-','_')))]
    with log.open('w') as handle:
        process = subprocess.Popen(command, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
    job = {'job_id':job_id, 'run_id':run_id, 'pid':process.pid, 'profile_id':profile_id,
        'target_key':target.key, 'target_name':target.name, 'city':target.city, 'mode':mode,
        'sample_seed':seed, 'mean_per_section':mean_per_section, 'started_at':iso(),
        'output':str(output), 'log':str(log), 'done_file':str(done), 'status':'running'}
    state['jobs'][job_id] = job
    return job


def provider_adapter(args):
    validate_settings(args)
    def targets():
        paths = [args.restaurants] if args.skytab_cohort_only else [args.restaurants,args.skytab_discovery_state,args.skytab_supplements]
        result = discover_targets([p for p in paths if p is not None])
        if not result:
            raise ValueError('No saved SkyTab/Shift4 restaurant URLs found')
        return result
    def metrics(target):
        try:
            output = batch_path(args.output_dir,target)
        except ValueError:
            return {'artifact_complete':False, 'state':'damaged', 'failure_kind':'output_lookup_ambiguous',
                'failure_effect':'target', 'latest_attempt':None}
        return harvest_metrics(output,target.ordering_url,max_age_hours=args.skytab_max_age_hours)
    def recent(targets,cooldown):
        now = datetime.now(timezone.utc).timestamp()
        return {t.key for t in targets if (attempt:=metrics(t)['latest_attempt']) and
            now-cooldown.total_seconds() <= timestamp(attempt['started_at']) <= now}
    def blocked(targets):
        result = {}
        for target in targets:
            value = metrics(target)
            if value['artifact_complete']:
                continue
            if value['state']=='damaged' or (not args.clear_blocked_work and value['failure_effect']=='target'):
                result[(target.key,'pickup')] = {'reason':value['failure_kind'] or 'evidence_invalid',
                    'artifact':str(args.output_dir/'pickup')}
            elif not args.clear_blocked_work and value['failure_effect']=='unknown' and (value['latest_attempt'] or {}).get('status')=='failed':
                result[(target.key,'pickup')] = {'reason':'worker_failure_needs_review','failure_kind':value['failure_kind']}
        return result
    return HarvestProvider('skytab',('pickup',),targets,
        lambda values:{(t.key,'pickup') for t in values if metrics(t)['artifact_complete']}, recent,
        lambda target,mode:batch_path(args.output_dir,target,mode),
        lambda profile,target,mode,mean,state:launch_worker(profile_id=profile,target=target,mode=mode,mean_per_section=mean,args=args,state=state),blocked)


def parser():
    import orchestrate_doordash_harvests as dd
    p = dd.parser(); p.description = __doc__
    p.set_defaults(restaurants=DEFAULT_TARGETS, output_dir=DEFAULT_OUTPUT_DIR, state=DEFAULT_STATE,
        log_dir=DEFAULT_LOG_DIR, order_mode='pickup')
    add_options(p)
    p.add_argument('--target-json',help=argparse.SUPPRESS)
    p.add_argument('--run-id',help=argparse.SUPPRESS)
    p.add_argument('--skytab-sample-seed',type=int,help=argparse.SUPPRESS)
    for action in p._actions:
        if action.dest=='pacing': action.help=argparse.SUPPRESS
        if action.dest=='order_mode': action.help='SkyTab supports verified pickup only'
        if action.dest=='profile_id': action.help='shared profile pool; repeat to restrict scheduler choices'
    return p


def scheduler(args):
    return run_dispatch(args,[provider_adapter(args)])


def main():
    args = parser().parse_args()
    if args._worker:
        if not all(getattr(args,k) for k in ('target_json','output','done_file','profile_id','mean_per_section')):
            raise SystemExit('Internal SkyTab worker missing target/output/profile/mean')
        return worker(args)
    return scheduler(args)


if __name__=='__main__':
    raise SystemExit(main())
