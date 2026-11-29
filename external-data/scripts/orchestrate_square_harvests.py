#!/usr/bin/env python3
"""Opt-in Square bulk-capture adapter for the shared harvest scheduler."""
from __future__ import annotations

import copy
from datetime import datetime,timezone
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
from menu_capture_storage import atomic_json,capture_lock,load_checkpoint,CaptureLockedError
from menu_harvest_orchestrator_core import HarvestProvider,iso,run_dispatch,worker_profile_id
from resolve_proxy_env import resolve_profile,load_export_file
from scrape_network_policy import require_resolved_route
from square_harvest_targets import SquareTarget,discover_targets,batch_path
from square_harvest_metrics import harvest_metrics,assess_attempt,failure_effect,instant
from square_lifecycle import DEFAULT_MAX_AGE_HOURS,validate_age

ROOT=Path(__file__).resolve().parents[2]
SCRAPER=Path(__file__).with_name('scrape_square_menu.py')
DEFAULT_TARGETS=ROOT/'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS=ROOT/'external-data/menu-scraping/square-target-supplements.json'
DEFAULT_OUTPUT_DIR=ROOT/'external-data/menu-scraping/square_spike'
DEFAULT_STATE=ROOT/'external-data/raw-untracked/square-orchestrator-state.local.json'
DEFAULT_LOG_DIR=ROOT/'external-data/raw-untracked/square-orchestrator-logs'
SCALAR_OPTIONS=('catalog-page','page-size','availability-batch-size','max-catalog-pages','max-availability-batches','max-age-hours','server','max-request-attempts','latitude','longitude','timezone')


def now():return datetime.now(timezone.utc).isoformat()


def add_options(p,*,mixed=False):
    p.add_argument('--square-discovery-state',type=Path,default=DEFAULT_TARGETS if mixed else None)
    p.add_argument('--square-supplements',type=Path,default=DEFAULT_SUPPLEMENTS)
    p.add_argument('--square-cohort-only',action='store_true')
    p.add_argument('--square-pickup-at')
    p.add_argument('--square-catalog-page',type=int,default=1)
    p.add_argument('--square-page-size',type=int,default=200)
    p.add_argument('--square-availability-batch-size',type=int,default=100)
    p.add_argument('--square-max-catalog-pages',type=int,default=0)
    p.add_argument('--square-max-availability-batches',type=int,default=0)
    p.add_argument('--square-max-age-hours',type=float,default=DEFAULT_MAX_AGE_HOURS)
    p.add_argument('--square-server',default='http://localhost:9377')
    p.add_argument('--square-request-delay',nargs=2,type=float,default=(1.,2.))
    p.add_argument('--square-retry-delay',nargs=2,type=float,default=(3.,6.))
    p.add_argument('--square-max-request-attempts',type=int,default=2)
    p.add_argument('--square-latitude',type=float,default=42.22);p.add_argument('--square-longitude',type=float,default=-83.27)
    p.add_argument('--square-timezone',default='America/Detroit')


def validate_settings(args):
    if args.run and not args.status and not args.once:raise ValueError('Square development dispatch requires --once')
    for key,low,high in (('catalog_page',1,None),('page_size',1,200),('availability_batch_size',1,100),('max_request_attempts',1,None)):
        value=getattr(args,'square_'+key)
        if type(value) is not int or value<low or high is not None and value>high:raise ValueError('Invalid Square '+key)
    validate_age(args.square_max_age_hours)
    for key in ('max_catalog_pages','max_availability_batches'):
        value=getattr(args,'square_'+key)
        if type(value) is not int or value<0:raise ValueError('Invalid Square '+key)
    Pacing({'request':args.square_request_delay,'retry':args.square_retry_delay}).draw('request')
    Pacing({'retry':args.square_retry_delay}).draw('retry')
    for value,limit in ((args.square_latitude,90),(args.square_longitude,180)):
        if not math.isfinite(value) or not -limit<=value<=limit:raise ValueError('Invalid Square geolocation')
    ZoneInfo(args.square_timezone)
    if args.square_pickup_at and args.square_pickup_at!='asap':instant(args.square_pickup_at)


def record_worker_failure(output,target,run_id,started,kind):
    try:
        with capture_lock(str(output)+'.lock'):
            work=load_checkpoint(str(output)+'.checkpoint.json')
            reports=[r for r in (load_checkpoint(str(output)+'.attempts.json'),(work or {}).get('last_attempt')) if r]
            if any(r.get('platform')!='square' or r.get('source_url')!=target.ordering_url for r in reports):raise ValueError('Foreign attempt')
            report=max(reports,key=lambda r:instant(r['started_at'])) if reports else None
            if report and report.get('run_id')!=run_id and instant(report['started_at'])>=instant(started):return 'newer_attempt_owns_output'
            if report and (report.get('platform')!='square' or report.get('source_url')!=target.ordering_url):raise ValueError('Foreign attempt')
            report=copy.deepcopy(report) if report and report.get('run_id')==run_id else {}
            report.update(schema_version=1,platform='square',source_url=target.ordering_url,order_mode='pickup',run_id=run_id,
                started_at=report.get('started_at',started),finished_at=now(),complete=False,status='interrupted' if kind=='interrupted' else 'failed',
                diagnostic={'kind':kind,'phase':'fleet_worker'})
            # A wrapper failure must invalidate the old publication in both readers.
            if work is not None:
                work.update(last_attempt=report,status=report['status']);atomic_json(str(output)+'.checkpoint.json',work)
            atomic_json(str(output)+'.attempts.json',report)
    except (OSError,ValueError,KeyError,TypeError,CaptureLockedError) as error:return type(error).__name__
    return None


def run_scraper(command,*,env):
    child=subprocess.Popen(command,env=env)
    try:return child.wait()
    except KeyboardInterrupt:
        child.terminate()
        try:child.wait(timeout=30)
        except subprocess.TimeoutExpired:child.kill();child.wait(timeout=5)
        raise


def forward_options(args,*,prefix=''):
    command=[]
    for option in SCALAR_OPTIONS:command+=['--'+prefix+option,str(getattr(args,'square_'+option.replace('-','_')))]
    if args.square_pickup_at:command+=['--'+prefix+'pickup-at',args.square_pickup_at]
    for option in ('request-delay','retry-delay'):command+=['--'+prefix+option,*map(str,getattr(args,'square_'+option.replace('-','_')))]
    return command


def worker(args):
    target=SquareTarget(**json.loads(args.target_json));profile=worker_profile_id(args.profile_id)
    output=Path(args.output);run_id=args.run_id or uuid.uuid4().hex;started=now()
    before=harvest_metrics(output,target,max_age_hours=args.square_max_age_hours);code=1;kind=write_error=None
    try:
        validate_settings(args)
        if args.mode!='pickup':code,kind=2,'unsupported_order_mode'
        elif before['state']=='damaged':code,kind=3,'evidence_invalid'
        else:
            try:
                values=resolve_profile(json.loads(Path(args.pool).read_text()),json.loads(Path(args.profile_map).read_text()),profile,load_export_file(Path(args.secrets)))
                require_resolved_route(values,'Square worker')
                if values.get('CAMOUFOX_PROXY_KIND',values.get('CAMOFOX_PROXY_KIND')) not in ('static','datacenter'):raise ValueError('Datacenter route required')
            except (OSError,ValueError,KeyError,TypeError,RuntimeError):code,kind=5,'route_configuration_error'
            else:
                env={k:v for k,v in os.environ.items() if not k.startswith(('CAMOUFOX_PROXY_','CAMOFOX_PROXY_')) and k not in ('CAMOUFOX_USER_ID','CAMOFOX_USER_ID')}
                env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in values.items()})
                command=[sys.executable,str(SCRAPER),target.request_url,str(output),'--user',profile,'--run-id',run_id,'--order-mode','pickup']+forward_options(args)
                if target.expected_location_id:command+=['--expected-location-id',target.expected_location_id]
                code=run_scraper(command,env=env)
                check=assess_attempt(output,target,run_id,code,max_age_hours=args.square_max_age_hours);report=check['latest_attempt'] or {}
                if code==0 and not check['accepted']:code,kind=2,'evidence_invalid' if check['state']=='damaged' else 'current_run_not_verified'
                elif code!=0 and (report.get('run_id')!=run_id or report.get('status')=='running'):
                    kind='interrupted' if code in (130,-2,-15) else 'worker_process_failed'
    except KeyboardInterrupt:code,kind=130,'interrupted'
    except OSError:code,kind=3,'worker_process_failed'
    except (ValueError,RuntimeError):code,kind=2,'worker_configuration_error'
    finally:
        if kind:write_error='evidence_invalid' if before['state']=='damaged' else record_worker_failure(output,target,run_id,started,kind)
        check=assess_attempt(output,target,run_id,code,max_age_hours=args.square_max_age_hours)
        if kind:
            effect=failure_effect(kind)
            check.update(accepted=False,failure_kind=kind,failure_effect=effect,unproductive=False,profile_health_effect='neutral',
                         target_failure={'reason':kind} if effect=='target' else None)
        check.update(successful_before=before['successful'],successful_after=check['successful'])
        atomic_json(args.done_file,{'finished_at':now(),'exit_code':code,'metrics':check,'unproductive':check['unproductive'],
            'target_failure':check['target_failure'],'attempt_report_write_error':write_error})
    return code


def launch_worker(*,profile_id,target,mode,mean_per_section,args,state):
    if mode!='pickup':raise ValueError('Square supports pickup only')
    output=batch_path(args.output_dir,target);run_id=uuid.uuid4().hex;job_id=run_id[:12]
    args.log_dir.mkdir(parents=True,exist_ok=True);log=args.log_dir/(job_id+'.log');done=args.log_dir/(job_id+'.done.json')
    command=[sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,'--target-json',json.dumps(target.__dict__),
        '--output',str(output),'--done-file',str(done),'--mode',mode,'--run-id',run_id,
        '--pool',str(args.pool),'--profile-map',str(args.profile_map),'--secrets',str(args.secrets)]+forward_options(args,prefix='square-')
    with log.open('w') as handle:process=subprocess.Popen(command,stdout=handle,stderr=subprocess.STDOUT,start_new_session=True)
    job={'job_id':job_id,'run_id':run_id,'pid':process.pid,'profile_id':profile_id,'target_key':target.key,'target_name':target.name,
         'city':target.city,'mode':mode,'worker_scope':'resumable_bulk_catalog','sampling_applied':False,'mean_per_section':mean_per_section,
         'started_at':iso(),'output':str(output),'log':str(log),'done_file':str(done),'status':'running'}
    state['jobs'][job_id]=job;return job


def provider_adapter(args):
    validate_settings(args)
    def targets():
        paths=[args.restaurants] if args.square_cohort_only else [args.restaurants,args.square_discovery_state,args.square_supplements]
        values=discover_targets(paths)
        if not values:raise ValueError('No saved Square storefront URLs; provider mentions alone are not runnable')
        return values
    def metrics(target):
        try:return harvest_metrics(batch_path(args.output_dir,target),target,max_age_hours=args.square_max_age_hours)
        except ValueError:return {'state':'damaged','latest_attempt':None,'failure_kind':'output_lookup_ambiguous','failure_effect':'target'}
    def recent(values,cooldown):
        clock=datetime.now(timezone.utc)
        return {t.key for t in values if (r:=metrics(t)['latest_attempt']) and clock-cooldown<=instant(r['started_at'])<=clock}
    def blocked(values):
        return {(t.key,'pickup'):{'reason':m['failure_kind']} for t in values if (m:=metrics(t))['state']=='damaged'
                or not args.clear_blocked_work and m['failure_effect']=='target'}
    def completed(values):
        result=set()
        for target in values:
            value=metrics(target)
            if not value['runtime_verified'] or not value['menu_complete']:continue
            requested=args.square_pickup_at
            schedule=(value.get('context') or {}).get('schedule') or {}
            if requested=='asap' and schedule.get('kind')!='asap':continue
            if requested not in (None,'asap'):
                if schedule.get('kind')!='scheduled' or instant(schedule['requested_for'])!=instant(requested):continue
            result.add((target.key,'pickup'))
        return result
    return HarvestProvider('square',('pickup',),targets,
        completed,recent,
        lambda target,mode:batch_path(args.output_dir,target,mode),
        lambda profile,target,mode,mean,state:launch_worker(profile_id=profile,target=target,mode=mode,mean_per_section=mean,args=args,state=state),blocked)


def parser():
    import orchestrate_doordash_harvests as dd
    p=dd.parser();p.description=__doc__
    p.set_defaults(restaurants=DEFAULT_TARGETS,output_dir=DEFAULT_OUTPUT_DIR,state=DEFAULT_STATE,log_dir=DEFAULT_LOG_DIR,order_mode='pickup')
    add_options(p);p.add_argument('--target-json',help='internal target',default=None);p.add_argument('--run-id')
    return p


def main():
    def interrupted(*_):raise KeyboardInterrupt
    signal.signal(signal.SIGTERM,interrupted);args=parser().parse_args()
    if args._worker:
        if not all(getattr(args,k) for k in ('target_json','output','done_file','profile_id')):raise SystemExit('Internal Square worker missing arguments')
        return worker(args)
    if args.order_mode!='pickup':raise ValueError('Square supports pickup only')
    return run_dispatch(args,[provider_adapter(args)])


if __name__=='__main__':raise SystemExit(main())
