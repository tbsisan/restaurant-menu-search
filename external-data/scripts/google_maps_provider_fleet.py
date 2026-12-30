#!/usr/bin/env python3
"""Discover ordering providers for a frozen catalog of Google Maps food businesses."""
import argparse
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
import random
import re
import signal
import subprocess
import sys
import traceback
from urllib.error import HTTPError
from uuid import uuid4

import requests

from google_maps_provider_session import DiscoverySession, StaticClient, d
from google_maps_ordering_review import ordering_review
from compare_discovery_providers import (EXCLUDED, HISTORICAL, catalog_websites, historical_counts,
                                         location_evidence, merchant_ordering, provider_names)
from menu_capture_storage import atomic_json, capture_lock
from menu_harvest_orchestrator_core import (HarvestProvider, active_profile_cooldowns, iso,
                                            read_state, reap_jobs, run_dispatch, scheduler_lock, utcnow,
                                            work_key, write_state)
from resolve_proxy_env import DEFAULT_POOL, DEFAULT_PROFILE_MAP, DEFAULT_SECRETS, load_export_file, resolve_profile
from scrape_network_policy import require_resolved_route

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT/'external-data/derived-untracked/downriver-google-maps-food-businesses.jsonl'
WORKSPACE = ROOT/'external-data/raw-untracked/google-maps-provider-discovery'
SERVER = 'http://127.0.0.1:9377'
MODE = 'discovery'
DISCOVERY_RETRY_COOLDOWN = timedelta(minutes=15)
TRANSIENT_REST_STATUS = {408, 429, 500, 502, 503, 504}


def read(path):
    return json.loads(path.read_text())


def datacenter_profiles(pool, mapping):
    endpoints = [ep['id'] for ep in pool['providers']['webshare-static']['endpoints']]
    pairs = {route: [p['profile_id'] for p in mapping['profiles'] if p['route_id'] == route]
             for route in endpoints}
    if not endpoints or len(pairs) != len(endpoints) or any(len(p) != 1 for p in pairs.values()):
        matched = sum(len(profiles) == 1 for profiles in pairs.values())
        raise ValueError(f'Only {matched} of {len(endpoints)} static endpoints have exactly one browser profile')
    profiles = [p[0] for p in pairs.values()]
    if len(set(profiles)) != len(profiles):
        raise ValueError('Browser profile assigned to multiple static endpoints')
    return profiles


def listing(row):
    name, identity = row['name'].strip(), row['listing_id'].strip()
    if not name or not identity:
        raise ValueError('Maps listing lacks a name or stable ID')
    address = row.get('address') or ''
    city_match = re.search(r'(?:^|,\s*)([^,]+),\s*(?:MI|Michigan)\b', address, re.I)
    street = address.split(',')[0].strip()
    if not re.match(r'^\d+\b', street):
        street = row.get('sidebar_address') or ''
    if not re.match(r'^\d+\b', street):
        street = ''
    return {'name': name, 'id': identity, 'file_key': sha256(identity.encode()).hexdigest(),
            'source': 'google_maps', 'source_id': identity, 'address': address, 'street': street,
            'city': city_match[1].strip() if city_match else '', 'phone': row.get('phone') or '',
            'point': row.get('point'), 'maps_url': row.get('url'), 'website': row.get('website') or ''}


def make_plan(catalog, rng):
    source = catalog.read_bytes()
    entries = [listing(json.loads(line)) for line in source.splitlines() if line.strip()]
    if not entries or len({e['id'] for e in entries}) != len(entries):
        raise ValueError('Catalog is empty or repeats a listing ID')
    d.mark_chains(entries)
    rng.shuffle(entries)
    batches = []
    while entries:
        size = rng.randint(5, 15)
        if 0 < len(entries) - size < 5:
            size = len(entries) if len(entries) <= 15 else len(entries) - 5
        batches.append(entries[:size])
        del entries[:size]
    return {'schema_version': 1, 'created_at': iso(), 'catalog': str(catalog),
            'sha256': sha256(source).hexdigest(), 'batches': batches}


@dataclass
class Batch:
    key: str
    entries: list

    @property
    def name(self):
        return self.key

    city = 'Downriver'


def statuses(workspace, batch):
    for entry in batch.entries:
        name = entry['file_key'] + '.json'
        if (workspace/'results'/name).is_file():
            yield 'checked'
        elif (workspace/'holds'/name).is_file():
            yield 'hold'
        else:
            yield 'pending'


def launch(workspace, profile, batch, state):
    job_id = uuid4().hex
    job = workspace/'jobs'/job_id
    job.mkdir(parents=True)
    done = job/'done.json'
    with (job/'worker.log').open('w') as log:
        proc = subprocess.Popen([sys.executable, '-u', str(Path(__file__).resolve()), '--workspace', str(workspace),
                                 '--worker', batch.key, '--profile', profile, '--job', job_id],
                                stdout=log, stderr=subprocess.STDOUT)
    record = {'job_id': job_id, 'pid': proc.pid, 'profile_id': profile, 'mode': MODE,
              'headful': False, 'started_at': iso(), 'log': str(job/'worker.log'),
              'done_file': str(done), 'status': 'running'}
    state['jobs'][job_id] = record
    return record


class WorkerStopped(Exception):
    pass


def transient_rest_error(error, server):
    """Only the browser service can put a profile on a transport cooldown."""
    if isinstance(error, d.CamofoxDown):
        return True  # Raised exclusively by the parser's local REST transport.
    if isinstance(error.__cause__, HTTPError):
        # The urllib parser preserves its original HTTP error as the cause.
        return (error.__cause__.url.startswith(server.rstrip('/') + '/') and
                error.__cause__.code in TRANSIENT_REST_STATUS)
    if isinstance(error, requests.RequestException) and error.request is not None:
        if not error.request.url.startswith(server.rstrip('/') + '/'):
            return False
        if isinstance(error, requests.HTTPError):
            return error.response is not None and error.response.status_code in TRANSIENT_REST_STATUS
        return isinstance(error, (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError))
    return False


def discovery_profile_busy(profile, server):
    client = StaticClient(server, profile)
    try:
        client.health()
        return bool(client.current_tab())
    except requests.RequestException as exc:
        if not transient_rest_error(exc, server):
            raise
        print(f'Cannot inspect {profile} on Camoufox REST; deferring dispatch until the service responds', flush=True)
        return True


def retry_details(reason, entry=None):
    details = {'retry_at': iso(utcnow() + DISCOVERY_RETRY_COOLDOWN), 'reason': reason}
    if entry is not None:
        details['listing_id'] = entry['id']
    return details


def stop_worker(_signal, _frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise WorkerStopped('Service stopped')


def work(args, batch, pool, mapping, server):
    job = args.workspace/'jobs'/args.job
    settings = resolve_profile(pool, mapping, args.profile, load_export_file(DEFAULT_SECRETS))
    require_resolved_route(settings, 'Maps catalog provider discovery')
    if settings['CAMOFOX_PROXY_KIND'] not in {'static', 'datacenter'}:
        raise ValueError('Expected datacenter proxy')
    proxy = {k: settings['CAMOFOX_PROXY_' + k.upper()] for k in ('host','port','username','password')}
    counts = Counter()
    code = 1
    pause_profile = True
    retry = {}
    session = None
    entry = None
    signal.signal(signal.SIGTERM, stop_worker)
    try:
        with capture_lock(args.workspace/'locks'/batch.key):
            session = DiscoverySession(server, args.profile, proxy, job)
            websites = catalog_websites(args.workspace, batch.entries)
            for entry, status in zip(batch.entries, statuses(args.workspace, batch)):
                if status != 'pending':
                    continue
                if entry['id'] in websites:
                    entry = {**entry, 'website': websites[entry['id']]}
                if counts['checked']:
                    d.pause(d.SEARCH_PAUSE_RANGE, 'between restaurants')
                atomic_json(job/'current.json', {'at': iso(), 'name': entry['name'], 'listing_id': entry['id']})
                result, surfaces = session.investigate(entry)
                if not session.client.route_verified:
                    raise RuntimeError('Provider investigation lacks verified egress')
                result.source, result.source_id, result.osm_id = 'google_maps', entry['id'], ''
                receipt = {'schema_version': 1, 'listing': entry, 'record': asdict(result),
                           'surfaces': surfaces, 'evidence': [str(Path('jobs')/args.job/p) for p in session.evidence_paths],
                           'egress': session.client.egress_evidence, 'profile': args.profile,
                           'route_id': settings['CAMOFOX_PROXY_ROUTE_ID'], 'job': args.job}
                receipt['merchant_ordering'] = merchant_ordering(args.workspace, receipt)
                atomic_json(args.workspace/'results'/(entry['file_key']+'.json'), receipt)
                counts['checked'] += 1
                print(f"saved {entry['name']}: {result.result} {result.platforms}", flush=True)
            code, pause_profile = 0, False
    except d.BotCheckError:
        hold = {'at': iso(), 'reason': 'Google requested manual verification', 'profile': args.profile,
                'job': args.job, 'listing_id': entry['id'], 'name': entry['name'],
                'route_id': settings['CAMOFOX_PROXY_ROUTE_ID']}
        atomic_json(args.workspace/'holds'/(entry['file_key']+'.json'), hold)
        print(hold['reason'], flush=True)
    except WorkerStopped:
        code, pause_profile = 143, False
    except Exception as exc:
        if isinstance(exc, d.SearchSubmissionError) or transient_rest_error(exc, server):
            code, pause_profile = 75, False
            reason = 'search_submission_failed' if isinstance(exc, d.SearchSubmissionError) else 'camoufox_rest_transient'
            retry = retry_details(reason, entry)
            print(f"{exc}; {batch.key} and {args.profile} eligible again at {retry['retry_at']}", flush=True)
        else:
            traceback.print_exc()
    finally:
        try:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            if session and session.tab.tab_id:
                # This batch acquired an empty, exclusive profile. Release any
                # additional tabs the ordering or restaurant website opened.
                session.client.close_session(strict=True)
        except requests.RequestException as exc:
            traceback.print_exc()
            if code == 0:
                if transient_rest_error(exc, server):
                    code, pause_profile = 75, False
                    retry = retry_details('camoufox_rest_cleanup')
                else:
                    code, pause_profile = 1, True
        finally:
            atomic_json(job/'done.json', {'finished_at': iso(), 'exit_code': code, 'metrics': counts,
                                         'unproductive': pause_profile, **retry})
    return code


def resume_profile(args, batches, route):
    """After operator clearance, requeue the held listings while the fleet is stopped."""
    with scheduler_lock(args.state, True):
        state = read_state(args.state)
        reap_jobs(state, ema_alpha=args.duration_ema_alpha,
                  max_unproductive_attempts=args.max_unproductive_attempts)
        if state['jobs']:
            raise RuntimeError('Wait for running workers to stop before resuming a profile')
        archived = args.workspace/'reviewed-holds'
        archived.mkdir(exist_ok=True)
        for path in (args.workspace/'holds').glob('*.json'):
            hold = read(path)
            if hold.get('route_id') == route:
                path.rename(archived/(hold['job']+'-'+path.name))
        state['paused_profiles'].pop(args.resume_profile, None)
        for batch in batches:
            key = work_key('google-ordering:'+batch.key, MODE)
            blocked = state['blocked_work'].get(key, {})
            if blocked.get('reason') == 'Remaining listings require manual review' and 'pending' in statuses(args.workspace,batch):
                del state['blocked_work'][key]
        write_state(args.state, state)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--workspace', type=Path, default=WORKSPACE)
    p.add_argument('--catalog', type=Path)
    p.add_argument('--min-concurrency', type=int, default=2)
    p.add_argument('--average-concurrency', type=float, default=3)
    p.add_argument('--max-concurrency', type=int, default=4)
    p.add_argument('--run', action='store_true')
    p.add_argument('--status', action='store_true')
    p.add_argument('--ordering-review', action='store_true', help='list ordering flags from saved evidence')
    p.add_argument('--resume-profile', help='release a reviewed profile and its held listings with the fleet stopped')
    p.add_argument('--worker', help=argparse.SUPPRESS)
    p.add_argument('--job', help=argparse.SUPPRESS)
    p.add_argument('--profile', help=argparse.SUPPRESS)
    p.set_defaults(pool=DEFAULT_POOL, profile_map=DEFAULT_PROFILE_MAP, secrets=DEFAULT_SECRETS,
                   mean_per_section=1,
                   mean_per_section_jitter=0, duration_ema_alpha=.25, max_unproductive_attempts=3,
                   same_restaurant_cooldown_hours=0, random_seed=None, poll_seconds=5, once=False,
                   unpause_profile=[], clear_blocked_work=False)
    args = p.parse_args()
    if sum([args.run, args.status, args.ordering_review, bool(args.worker), bool(args.resume_profile)]) != 1:
        p.error('Choose --run, --status, --ordering-review or --resume-profile')
    args.workspace = args.workspace.resolve()
    args.state = args.workspace/'scheduler.json'
    saved_bindings = args.workspace/'profile-map.json'
    if saved_bindings.exists():
        args.profile_map = saved_bindings
    manifest = args.workspace/'plan.json'
    if not manifest.exists() and args.run:
        with capture_lock(args.workspace/'plan.lock'):
            if not manifest.exists():
                atomic_json(manifest, make_plan(args.catalog or CATALOG, random.SystemRandom()))
    plan = read(manifest)
    batches = [Batch(f'batch-{index:04}', entries) for index, entries in enumerate(plan['batches'], 1)]
    if args.status or args.ordering_review:
        receipts = [read(f) for f in (args.workspace/'results').glob('*.json')]
        flags = ordering_review(args.workspace, args.catalog or Path(plan.get('catalog', CATALOG)),
                                receipts, read(ROOT/'menu-quality/issues.json')['issues'])
        if args.ordering_review:
            print(json.dumps(flags, ensure_ascii=False, indent=2))
            return 0
        results = [receipt['record'] for receipt in receipts]
        names = provider_names(historical_counts(HISTORICAL)[0])
        websites = catalog_websites(args.workspace, (receipt['listing'] for receipt in receipts))
        coverage = Counter()
        for receipt in receipts:
            if receipt['record']['result'] in EXCLUDED:
                continue
            evidence, _, _ = location_evidence(receipt, args.workspace, names, websites.get(receipt['listing']['id'], ''))
            if evidence['provider']:
                coverage['confirmed'] += 1
            elif evidence['probable']:
                coverage['probable_only'] += 1
            else:
                coverage['no_provider_evidence'] += 1
        counts = Counter(s for b in batches for s in statuses(args.workspace, b))
        state = read_state(args.state)
        print(json.dumps({'total': sum(len(b.entries) for b in batches), 'checked': counts['checked'],
                          'pending': counts['pending'], 'held': counts['hold'], 'with_providers': coverage['confirmed'],
                          'with_probable_providers_only': coverage['probable_only'],
                          'without_provider_evidence': coverage['no_provider_evidence'],
                          'flagged_for_ordering_review': len(flags),
                          'results': Counter(r['result'] for r in results), 'active_jobs': len(state['jobs']),
                          'profiles': [j['profile_id'] for j in state['jobs'].values()],
                          'paused_profiles': list(state['paused_profiles']), 'profile_cooldowns': active_profile_cooldowns(state),
                          'blocked_batches': list(state['blocked_work'])}, indent=2))
        return 0
    try:
        pool, mapping = read(args.pool), read(args.profile_map)
        args.profile_id = datacenter_profiles(pool, mapping)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # The user service excludes exit 2 from Restart=on-failure. Restarting
        # cannot repair a saved profile map after the pool changes.
        source = 'saved profile-map.json' if args.profile_map == saved_bindings else 'default profile map'
        message = f'Check the discovery pool and {source} before resuming.'
        if type(exc) is ValueError:
            message = f'{exc}. {message}'
        if args.run:
            try:
                subprocess.run(['notify-send', '--urgency=critical', '--app-name=Menu discovery',
                                '--', 'Google Maps discovery could not start', message],
                               timeout=4, check=True, capture_output=True)
            except (OSError, subprocess.SubprocessError):
                print('Desktop notification failed.', file=sys.stderr)
        p.error(message)
    if args.resume_profile:
        if args.resume_profile not in args.profile_id:
            p.error('Profile has no assigned datacenter route')
        route = next(r['route_id'] for r in mapping['profiles'] if r['profile_id'] == args.resume_profile)
        resume_profile(args, batches, route)
        return 0
    servers = {row['profile_id']: row.get('server', SERVER) for row in mapping['profiles']}
    if args.worker:
        if args.profile not in args.profile_id:
            raise ValueError('Worker profile has no eligible datacenter route')
        d.KNOWN_CITIES.update(e['city'].lower() for b in batches for e in b.entries if e['city'])
        return work(args, next(b for b in batches if b.key == args.worker), pool, mapping, servers[args.profile])
    def blocked(targets):
        result = {}
        for batch in targets:
            remaining = set(statuses(args.workspace, batch))
            if 'hold' in remaining and 'pending' not in remaining:
                result[(batch.key,MODE)] = {'reason': 'Remaining listings require manual review'}
        return result

    adapter = HarvestProvider(name='google-ordering', modes=(MODE,), load_targets=lambda:batches,
        completed=lambda targets: [(b.key, MODE) for b in targets if set(statuses(args.workspace,b)) == {'checked'}],
        recent=lambda _targets,_cooldown: [], output_path=lambda _b,_m: args.workspace/'results',
        launch=lambda profile,batch,_m,_mean,state: launch(args.workspace,profile,batch,state), blocked=blocked)
    code = run_dispatch(args, [adapter], namespaced=True,
                        profile_busy=lambda profile: discovery_profile_busy(profile, servers[profile]))
    if code == 0:
        atomic_json(args.workspace/'complete.json', {'completed_at': iso(), 'catalog_sha256': read(manifest)['sha256'],
                    'checked': sum(len(b.entries) for b in batches)})
    return code


if __name__ == '__main__':
    sys.exit(main())
