#!/usr/bin/env python3
"""Mode-specific Clover adapter for the shared profile/proxy/concurrency fleet.

Each worker verifies pickup or delivery before publishing the static catalog.
Pickup is the default. Dry-run is the default.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass

from clover_catalog import METHOD
from clover_capture_storage import capture_time, read_clover_capture, capture_complete
from clover_fulfillment import ALL_MODES, CATALOG_ONLY_MODE, MODES
from clover_observation_history import source_identity,current_observation
from menu_capture_storage import CheckpointError, atomic_json, load_checkpoint
from menu_harvest_orchestrator_core import HarvestProvider, iso, run_dispatch, worker_profile_id
from harvest_location import location_flags
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_network_policy import require_resolved_route

ROOT = Path(__file__).resolve().parents[2]
SCRAPER = ROOT/'external-data/scripts/scrape_clover_menu.py'
DEFAULT_OUTPUT_DIR = ROOT/'external-data/menu-scraping/clover_spike'
DEFAULT_STATE = ROOT/'external-data/raw-untracked/clover-orchestrator-state.local.json'
DEFAULT_LOG_DIR = ROOT/'external-data/raw-untracked/clover-orchestrator-logs'
DEFAULT_MAX_AGE_HOURS = 24.0
TARGET_FAILURES = {'unsupported_catalog', 'catalog_invalid', 'inventory_incomplete',
                   'local_storage_error', 'checkpoint_invalid','fulfillment_unverified'}


def slugify(value):
    return re.sub(r'[^a-z0-9]+','-',value.casefold()).strip('-') or 'restaurant'


@dataclass(frozen=True)
class CloverTarget:
    name: str
    city: str
    ordering_url: str

    @property
    def key(self):return '-'.join(source_identity(self.ordering_url))


def parse_cohort(path):
    """Read numbered or unnumbered comparison rows, without online discovery."""
    targets, seen = [], {}
    for row in Path(path).read_text().splitlines():
        if not row.startswith('|'):continue
        cells = [cell.strip() for cell in row.strip().strip('|').split('|')]
        if cells and cells[0].isdigit():cells = cells[1:]
        if len(cells) < 5 or cells[3].casefold() != 'clover':continue
        if not cells[0] or not cells[1]:raise ValueError('Missing Clover restaurant name/city')
        target = CloverTarget(cells[0], cells[1], cells[4])
        if target.key in seen:
            if target != seen[target.key]:raise ValueError('Conflicting duplicate Clover target: '+target.key)
            continue
        seen[target.key] = target
        targets.append(target)
    if not targets:raise ValueError('No Clover targets in '+str(path))
    return targets


def matches_target(document, target):
    try:
        kind, value = source_identity(target.ordering_url)
        merchant = document.get('merchant') or {}
        return (source_identity(document['source_url']) == (kind,value) or
                merchant.get('id' if kind == 'id' else 'slug') == value)
    except (ValueError,KeyError,TypeError,AttributeError):return False


def batch_path(output_dir, target, mode='pickup'):
    if mode not in ALL_MODES:raise ValueError('Clover requires pickup, delivery, or catalog_only')
    root = Path(output_dir)/mode
    canonical = root/f'{slugify(target.name)}-{slugify(target.city)}-{target.key}-clover-{mode}.json'
    if canonical.exists():return canonical  # Surface damage; do not silently bypass it.
    compatible = []
    for path in root.glob('*.json'):
        try:document = load_checkpoint(path)
        except CheckpointError:continue
        doc_mode = (document.get('capture_run') or {}).get('order_mode') if mode == CATALOG_ONLY_MODE else (document.get('fulfillment',{}).get('mode') if document else None)
        if (document and isinstance(document.get('items'),list) and
                (document.get('capture_method') == METHOD or 'schema_version' not in document) and
                matches_target(document,target) and doc_mode==mode):
            compatible.append(path)
    return max(compatible,key=lambda p:p.stat().st_mtime) if compatible else canonical


def harvest_metrics(path, target, *, mode='pickup',max_age_hours=DEFAULT_MAX_AGE_HOURS, now=None):
    """Validate proof and its bound capture time; file mtime cannot renew data."""
    result = {'successful':0, 'artifact_complete':False, 'catalog_complete':False,
              'fresh':False, 'checkpoint_error':None, 'run_id':None, 'captured_at':None,
              'source_url':None, 'capture_sha256':None}
    try:
        document = read_clover_capture(path)
        if document is None:return result
        if not matches_target(document,target):raise ValueError('Clover capture belongs to another merchant')
        result['source_url'] = document['source_url']
        # read_clover_capture has rebuilt any new completion proof. Old DOM or
        # single-observation captures stay readable but cannot complete fleet work.
        complete = (document.get('capture_method') == METHOD and bool(document.get('completion')) and
                    document.get('complete') is True and document.get('options_captured') is True)
        context = document.get('capture_run') or {}
        result.update(catalog_complete=complete, run_id=context.get('run_id'),
                      captured_at=context.get('captured_at'), capture_sha256=document.get('catalog_sha256'))
        if complete:result['successful'] = document['coverage']['unique_items']
        if complete and context:
            age = ((now or dt.datetime.now(dt.timezone.utc))-capture_time(context['captured_at'])).total_seconds()
            result['fresh'] = 0 <= age <= max_age_hours*3600
            current=current_observation(document,output=path,mode=mode)
            result['catalog_complete']=current
            result['artifact_complete'] = result['fresh'] and current and capture_complete(document,mode=mode)
    except (OSError,ValueError,KeyError,TypeError,AttributeError,RecursionError) as error:
        result.update(artifact_complete=False, checkpoint_error=getattr(error,'reason','clover_capture_invalid'))
    return result


def attempt_report(path, source_url, run_id=None, mode=None):
    """Never let a previous run's success/failure impersonate this worker."""
    try:
        report = load_checkpoint(str(path)+'.attempts.json', schema_version=1,
                                 fields={'run_id':str, 'source_url':str, 'attempts':list})
        if report is None or report['source_url'] != source_url or (run_id is not None and report['run_id'] != run_id):return {}
        if mode is not None and report.get('order_mode')!=mode:return {}
        return report
    except (CheckpointError,ValueError,TypeError):return {}


def failure_kind(report, exit_code):
    attempts = report.get('attempts') or []
    if exit_code == 3:return 'local_storage_error'
    if report.get('status') in ('aborted','interrupted'):return report['status']
    if attempts and isinstance(attempts[-1],dict):
        kind = attempts[-1].get('kind')
        if isinstance(kind,str) and kind != 'validated_catalog':return kind
    return {4:'unsupported_catalog',5:'proxy_verification_error'}.get(exit_code,'worker_failed')


def worker(args):
    target = CloverTarget(**json.loads(args.target_json))
    profile = worker_profile_id(args.profile_id)
    output, run_id, exit_code = Path(args.output), uuid.uuid4().hex, 1
    mode=args.mode or (args.order_mode if args.order_mode in ALL_MODES else 'pickup')
    before = harvest_metrics(output,target,mode=mode,max_age_hours=args.clover_max_age_hours)
    source_url = before['source_url'] or target.ordering_url
    kind = None
    try:
        if before['checkpoint_error']:
            exit_code, kind = 3, 'checkpoint_invalid'
            return exit_code
        try:
            resolved = resolve_profile(json.loads(Path(args.pool).read_text()),
                json.loads(Path(args.profile_map).read_text()),profile,load_export_file(Path(args.secrets)))
            require_resolved_route(resolved,'Clover worker')
        except (OSError,ValueError,KeyError,RuntimeError):
            exit_code, kind = 5, 'route_configuration_error'
            return exit_code
        # Drop inherited route settings. Only the scheduler-selected resolution
        # may supply proxy settings to this child (including legacy aliases).
        env = {k:v for k,v in os.environ.items() if not k.startswith(('CAMOUFOX_PROXY_','CAMOFOX_PROXY_'))}
        env.update(resolved)
        env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in resolved.items() if k.startswith('CAMOFOX_')})
        command = [sys.executable,str(SCRAPER),source_url,str(output),'--user',profile,'--run-id',run_id,'--order-mode',mode]
        command += location_flags(env, 'clover', target)
        if args.clover_delivery_address:command+=['--delivery-address',args.clover_delivery_address]
        exit_code = subprocess.run(command,env=env,check=False).returncode
        after = harvest_metrics(output,target,mode=mode,max_age_hours=args.clover_max_age_hours)
        report = attempt_report(output,source_url,run_id,mode)
        if after['checkpoint_error']:
            exit_code, kind = 3, 'checkpoint_invalid'
        elif exit_code == 0 and not (after['artifact_complete'] and after['run_id'] == run_id and report.get('status') == 'success'):
            exit_code, kind = 2, 'completion_not_verified'
        return exit_code
    except OSError:
        # Do not persist raw resolver/browser exception messages or credentials.
        exit_code, kind = 3, 'local_storage_error'
        return exit_code
    finally:
        after = harvest_metrics(output,target,mode=mode,max_age_hours=args.clover_max_age_hours)
        report = attempt_report(output,source_url,run_id,mode)
        current = after['run_id'] == run_id and report.get('status') == 'success'
        complete = exit_code == 0 and current and after['artifact_complete']
        kind = 'validated_catalog' if complete else kind or failure_kind(report,exit_code)
        unavailable = (exit_code == 2 and kind == 'ordering_unavailable'
                       and report.get('status') == 'ordering_unavailable')
        metrics = {'successful_before':before['successful'], 'successful_after':after['successful'],
            'new_successful':after['successful'] if complete else 0,
            'active_batch_items':after['successful'], 'active_batch_pending':0,
            'artifact_complete':complete, 'catalog_complete':complete, 'completion_scope':'catalog','order_mode':mode,
            'current_run_reported':current or unavailable, 'run_id':run_id, 'failure_kind':None if complete or unavailable else kind,
            'checkpoint_error':after['checkpoint_error'], 'attempts_report':str(output)+'.attempts.json'}
        if unavailable:
            attempt = report['attempts'][-1]
            metrics['ordering_availability'] = {'status':'ordering_unavailable',
                'banner':attempt.get('reason'), 'observed_at':attempt.get('observed_at'),
                **{k:attempt[k] for k in ('availability','hours_observation','operating_status') if k in attempt}}
        atomic_json(args.done_file,{'finished_at':iso(),'exit_code':exit_code,'metrics':metrics,
            'unproductive':not complete and not unavailable and kind not in TARGET_FAILURES,
            'target_failure':{'reason':kind} if not complete and kind in TARGET_FAILURES else None})
        # The scraper closes only its owned tab in finally. Never close every
        # tab in a shared profile here; another user tab could have appeared.


def launch_worker(*, profile_id, target, mean_per_section, args, state, mode='pickup'):
    output = batch_path(args.output_dir,target,mode)
    job_id = uuid.uuid4().hex[:12]
    args.log_dir.mkdir(parents=True,exist_ok=True)
    log = args.log_dir/f"{iso().replace(':','')}-{job_id}.log"
    done = args.log_dir/(job_id+'.done.json')
    command = [sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,
        '--target-json',json.dumps(target.__dict__),'--output',str(output),'--done-file',str(done),
        '--pool',str(args.pool),'--profile-map',str(args.profile_map),'--secrets',str(args.secrets),
        '--clover-max-age-hours',str(args.clover_max_age_hours),'--mode',mode]
    if args.clover_delivery_address:command+=['--clover-delivery-address',args.clover_delivery_address]
    with log.open('w') as handle:
        process = subprocess.Popen(command,stdout=handle,stderr=subprocess.STDOUT,start_new_session=True)
    job = {'job_id':job_id,'pid':process.pid,'profile_id':profile_id,'target_key':target.key,
        'target_name':target.name,'city':target.city,'mode':mode,'started_at':iso(),
        'output':str(output),'log':str(log),'done_file':str(done),'status':'running'}
    state['jobs'][job_id] = job
    return job


def provider_adapter(args):
    if not math.isfinite(args.clover_max_age_hours) or args.clover_max_age_hours <= 0:
        raise ValueError('--clover-max-age-hours must be finite and positive')

    requested=getattr(args,'clover_order_mode',None) or args.order_mode
    modes=MODES if requested=='both' else (requested,)
    if any(m not in ALL_MODES for m in modes):raise ValueError('Clover requires pickup, delivery, or catalog_only')

    def recent(targets,cooldown):
        cutoff = time.time()-cooldown.total_seconds()
        return {t.key for t in targets if any(p.exists() and p.stat().st_mtime >= cutoff
            for mode in MODES for path in [batch_path(args.output_dir,t,mode)] for p in (path,Path(str(path)+'.attempts.json')))}

    def blocked(targets):
        result = {}
        for target,mode in ((t,m) for t in targets for m in modes):
            path = batch_path(args.output_dir,target,mode)
            metrics = harvest_metrics(path,target,mode=mode,max_age_hours=args.clover_max_age_hours)
            if metrics['artifact_complete']:continue
            if metrics['checkpoint_error']:
                result[(target.key,mode)] = {'reason':metrics['checkpoint_error'],'artifact':str(path)}
                continue
            report = attempt_report(path,metrics['source_url'] or target.ordering_url,mode=mode)
            kind = failure_kind(report,3 if report.get('error_type') in ('OSError','CheckpointError') else None)
            if kind in TARGET_FAILURES:
                result[(target.key,mode)] = {'reason':kind,'attempts_report':str(path)+'.attempts.json'}
        return result

    return HarvestProvider(name='clover',modes=modes,
        load_targets=lambda:parse_cohort(args.restaurants),
        completed=lambda targets:{(t.key,m) for t in targets for m in modes
            if harvest_metrics(batch_path(args.output_dir,t,m),t,mode=m,max_age_hours=args.clover_max_age_hours)['artifact_complete']},
        recent=recent, output_path=lambda t,m:batch_path(args.output_dir,t,m),
        launch=lambda profile,t,mode,mean,state:launch_worker(profile_id=profile,target=t,
            mean_per_section=mean,args=args,state=state,mode=mode), blocked=blocked)


def parser():
    import orchestrate_doordash_harvests as dd
    p = dd.parser();p.description = __doc__
    p.set_defaults(output_dir=DEFAULT_OUTPUT_DIR,state=DEFAULT_STATE,log_dir=DEFAULT_LOG_DIR,mean_per_section=1.0,order_mode='pickup')
    p.add_argument('--clover-delivery-address',help='optional delivery address override; otherwise use a nearby public address')
    p.add_argument('--clover-max-age-hours',type=float,default=DEFAULT_MAX_AGE_HOURS,
                   help='maximum age of a validated catalog capture (default: 24 hours)')
    p.add_argument('--target-json',help=argparse.SUPPRESS)
    for action in p._actions:
        if action.dest in ('pacing','mean_per_section','mean_per_section_jitter'):action.help=argparse.SUPPRESS
        if action.dest=='order_mode':action.help='Clover fulfillment mode (default: pickup)'
        if action.dest == 'profile_id':action.help='profile from the shared warmed pool; repeat to restrict the pool'
    return p


def scheduler(args):return run_dispatch(args,[provider_adapter(args)])


def main():
    args = parser().parse_args()
    if args._worker:
        if not all(getattr(args,k) for k in ('profile_id','target_json','output','done_file','mode')):
            raise SystemExit('Internal Clover worker arguments missing')
        return worker(args)
    return scheduler(args)


if __name__ == '__main__':raise SystemExit(main())
