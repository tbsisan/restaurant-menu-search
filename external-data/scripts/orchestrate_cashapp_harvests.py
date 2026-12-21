#!/usr/bin/env python3
"""Opt-in Cash App bulk adapter for the actual shared menu scheduler."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import uuid
import math
from zoneinfo import ZoneInfo
from cashapp_contract import instant
from cashapp_runtime import metrics, now, DEFAULT_MAX_AGE_HOURS
from cashapp_harvest_targets import CashAppTarget, discover_targets, batch_path
from menu_capture_storage import atomic_json,load_checkpoint,capture_lock,CaptureLockedError
from menu_capture_control import Pacing
from menu_harvest_orchestrator_core import HarvestProvider,run_dispatch,worker_profile_id,iso
from resolve_proxy_env import resolve_profile,load_export_file
from scrape_network_policy import require_resolved_route

ROOT=Path(__file__).resolve().parents[2]
DEFAULT_TARGETS=ROOT/'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS=ROOT/'external-data/menu-scraping/cashapp-target-supplements.json'
DEFAULT_OUTPUT_DIR=ROOT/'external-data/menu-scraping/cashapp_spike'
DEFAULT_STATE=ROOT/'external-data/raw-untracked/cashapp-orchestrator-state.local.json'
DEFAULT_LOG_DIR=ROOT/'external-data/raw-untracked/cashapp-orchestrator-logs'
SCALARS=('server','page-size','location-page-size','max-age-hours','max-request-attempts','latitude','longitude','timezone')


def add_options(p,*,mixed=False):
    p.add_argument('--cashapp-discovery-state',type=Path,default=DEFAULT_TARGETS if mixed else None)
    p.add_argument('--cashapp-cohort-only',action='store_true')
    p.add_argument('--cashapp-supplements',type=Path,default=DEFAULT_SUPPLEMENTS)
    p.add_argument('--cashapp-server',default='http://localhost:9377')
    p.add_argument('--cashapp-page-size',type=int,default=100);p.add_argument('--cashapp-location-page-size',type=int,default=10)
    p.add_argument('--cashapp-max-age-hours',type=float,default=DEFAULT_MAX_AGE_HOURS)
    p.add_argument('--cashapp-max-request-attempts',type=int,default=2)
    p.add_argument('--cashapp-request-delay',type=float,nargs=2,default=(1.,2.))
    p.add_argument('--cashapp-retry-delay',type=float,nargs=2,default=(3.,6.))
    p.add_argument('--cashapp-latitude',type=float,default=42.20);p.add_argument('--cashapp-longitude',type=float,default=-83.20)
    p.add_argument('--cashapp-timezone',default='America/Detroit')
    p.add_argument('--cashapp-require-headed',action='store_true')


def validate_settings(args):
    for key in ('page_size','location_page_size','max_request_attempts'):
        value=getattr(args,'cashapp_'+key)
        if type(value) is not int or value<1:raise ValueError('Invalid Cash App '+key)
    if not 0<args.cashapp_max_age_hours<float('inf'):raise ValueError('Invalid Cash App freshness')
    pacing=Pacing({'request':args.cashapp_request_delay,'retry':args.cashapp_retry_delay});pacing.draw('request');pacing.draw('retry')
    for value,limit in ((args.cashapp_latitude,90),(args.cashapp_longitude,180)):
        if not math.isfinite(value) or not -limit<=value<=limit:raise ValueError('Invalid Cash App geolocation')
    ZoneInfo(args.cashapp_timezone)


def forward(args,prefix=''):
    command=[]
    for key in SCALARS:command+=['--'+prefix+key,str(getattr(args,'cashapp_'+key.replace('-','_')))]
    for key in ('request-delay','retry-delay'):command+=['--'+prefix+key,*map(str,getattr(args,'cashapp_'+key.replace('-','_')))]
    if getattr(args,'cashapp_require_headed',False):command+=['--'+prefix+'require-headed']
    return command


def failure_effect(kind):
    if kind=='interrupted':return None
    if kind in ('browser_transport','browser_egress_unverified','route_configuration_error','official_backend_required','official_headed_backend_required'):return 'profile'
    return 'target' if kind else None


def assess_attempt(output,target,run_id,exit_code,*,max_age_hours=DEFAULT_MAX_AGE_HOURS,require_headed=False):
    result=metrics(output,target.ordering_url,max_age_hours=max_age_hours,expected_location_id=target.expected_location_id,require_headed=require_headed);report=result['latest_attempt'] or {}
    accepted=bool(exit_code==0 and report.get('run_id')==run_id and result.get('capture_run_id')==run_id
        and result.get('latest_attempt_valid') and report.get('status') in ('complete','partial') and result['runtime_verified'])
    kind=None if accepted else (report.get('worker_diagnostic') or report.get('diagnostic') or {}).get('kind') or result['failure_kind'] or 'current_run_not_verified'
    result.update(accepted=accepted,current_run_id=run_id,failure_kind=kind,failure_effect=failure_effect(kind),
        unproductive=not accepted and result['successful']==0 and failure_effect(kind)=='profile',profile_health_effect='negative' if failure_effect(kind)=='profile' else 'neutral',
        target_failure={'reason':kind} if failure_effect(kind)=='target' else None)
    return result


def record_failure(output,target,run_id,started,kind):
    try:
        with capture_lock(str(output)+'.lock'):
            old=load_checkpoint(str(output)+'.attempts.json')
            if old and old.get('run_id')!=run_id and instant(old['started_at'])>=instant(started):return
            report=deepcopy(old) if old and old.get('run_id')==run_id else {}
            report.update(schema_version=1,platform='cashapp',source_url=target.ordering_url,order_mode='pickup',
                run_id=run_id,started_at=report.get('started_at',started),finished_at=now(),
                status='interrupted' if kind=='interrupted' else 'failed',complete=False)
            # Preserve the child's source/cleanup/diagnostic evidence while the
            # wrapper still records why this invocation cannot count as success.
            report['worker_diagnostic']={'kind':kind,'phase':'fleet_worker'}
            report.setdefault('diagnostic',deepcopy(report['worker_diagnostic']))
            work=load_checkpoint(str(output)+'.checkpoint.json')
            if work:work.update(last_attempt=report,status=report['status']);atomic_json(str(output)+'.checkpoint.json',work)
            atomic_json(str(output)+'.attempts.json',report)
    except CaptureLockedError:return 'capture_locked'


def worker(args):
    target=CashAppTarget(**json.loads(args.target_json));profile=worker_profile_id(args.profile_id)
    output=Path(args.output);run_id=args.run_id or uuid.uuid4().hex;started=now();code=1;kind=None
    require_headed=getattr(args,'cashapp_require_headed',False)
    before=metrics(output,target.ordering_url,max_age_hours=args.cashapp_max_age_hours,expected_location_id=target.expected_location_id,require_headed=require_headed)
    try:
        values=resolve_profile(json.loads(Path(args.pool).read_text()),json.loads(Path(args.profile_map).read_text()),profile,load_export_file(Path(args.secrets)))
        require_resolved_route(values,'Cash App worker')
        if values.get('CAMOUFOX_PROXY_KIND',values.get('CAMOFOX_PROXY_KIND')) not in ('static','datacenter'):raise ValueError('Datacenter proxy required')
        env={k:v for k,v in os.environ.items() if not k.startswith(('CAMOUFOX_PROXY_','CAMOFOX_PROXY_')) and k not in ('CAMOUFOX_USER_ID','CAMOFOX_USER_ID')}
        env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in values.items()})
        command=[sys.executable,str(Path(__file__).with_name('cashapp_worker.py')),target.request_url,str(output),'--user',profile,'--run-id',run_id]+forward(args)
        if target.expected_location_id:command+=['--expected-location-id',target.expected_location_id]
        child=subprocess.Popen(command,env=env)
        try:code=child.wait()
        except KeyboardInterrupt:
            child.terminate()
            try:child.wait(timeout=30)
            except subprocess.TimeoutExpired:child.kill();child.wait(timeout=5)
            raise
        report=metrics(output,target.ordering_url,max_age_hours=args.cashapp_max_age_hours,expected_location_id=target.expected_location_id,require_headed=require_headed)['latest_attempt'] or {}
        if code and (report.get('run_id')!=run_id or report.get('status')=='running'):kind='interrupted' if code in (130,-2,-15) else 'worker_process_failed'
    except KeyboardInterrupt:code=130;kind='interrupted'
    except (OSError,ValueError,RuntimeError):code=2;kind='route_configuration_error'
    finally:
        write_error=record_failure(output,target,run_id,started,kind) if kind else None
        check=assess_attempt(output,target,run_id,code,max_age_hours=args.cashapp_max_age_hours,require_headed=require_headed)
        check.update(successful_before=before['successful'],successful_after=check['successful'])
        atomic_json(args.done_file,{'finished_at':now(),'exit_code':code,'metrics':check,'unproductive':check['unproductive'],
            'target_failure':check['target_failure'],'attempt_report_write_error':write_error})
    return code


def launch_worker(*,profile_id,target,mode,mean_per_section,args,state):
    if mode!='pickup':raise ValueError('Cash App pickup only')
    output=batch_path(args.output_dir,target,mode);run_id=uuid.uuid4().hex;job_id=run_id[:12]
    args.log_dir.mkdir(parents=True,exist_ok=True);log=args.log_dir/(job_id+'.log');done=args.log_dir/(job_id+'.done.json')
    command=[sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,'--target-json',json.dumps(target.__dict__),
        '--output',str(output),'--done-file',str(done),'--mode',mode,'--run-id',run_id,
        '--pool',str(args.pool),'--profile-map',str(args.profile_map),'--secrets',str(args.secrets)]+forward(args,'cashapp-')
    with log.open('w') as handle:process=subprocess.Popen(command,stdout=handle,stderr=subprocess.STDOUT,start_new_session=True)
    job={'job_id':job_id,'run_id':run_id,'pid':process.pid,'profile_id':profile_id,'target_key':target.key,'target_name':target.name,
        'city':target.city,'mode':mode,'worker_scope':'bulk_catalog_page','sampling_applied':False,'mean_per_section':mean_per_section,
        'started_at':iso(),'output':str(output),'log':str(log),'done_file':str(done),'status':'running'}
    state['jobs'][job_id]=job;return job


def provider_adapter(args):
    validate_settings(args)
    def targets():
        values=discover_targets([args.restaurants] if args.cashapp_cohort_only else [args.restaurants,args.cashapp_discovery_state,args.cashapp_supplements])
        if not values:raise ValueError('No saved Cash App storefront URLs')
        return values
    def m(t):return metrics(batch_path(args.output_dir,t),t.ordering_url,max_age_hours=args.cashapp_max_age_hours,expected_location_id=t.expected_location_id,require_headed=getattr(args,'cashapp_require_headed',False))
    def completed(values):return {(t.key,'pickup') for t in values if m(t)['menu_complete']}
    def recent(values,cooldown):
        clock=datetime.now(timezone.utc)
        return {t.key for t in values if (r:=m(t)['latest_attempt']) and clock-cooldown<=instant(r['started_at'])<=clock}
    def blocked(values):return {(t.key,'pickup'):{'reason':v['failure_kind']} for t in values if (v:=m(t))['state']=='damaged'}
    return HarvestProvider('cashapp',('pickup',),targets,completed,recent,
        lambda t,mode:batch_path(args.output_dir,t,mode),
        lambda profile,t,mode,mean,state:launch_worker(profile_id=profile,target=t,mode=mode,mean_per_section=mean,args=args,state=state),blocked)


def parser():
    import orchestrate_doordash_harvests as dd
    p=dd.parser();p.description=__doc__;p.set_defaults(restaurants=DEFAULT_TARGETS,output_dir=DEFAULT_OUTPUT_DIR,
        state=DEFAULT_STATE,log_dir=DEFAULT_LOG_DIR,order_mode='pickup')
    add_options(p);p.add_argument('--target-json');p.add_argument('--run-id');return p


def main():
    def interrupted(*_):raise KeyboardInterrupt
    signal.signal(signal.SIGTERM,interrupted);args=parser().parse_args()
    if args._worker:return worker(args)
    return run_dispatch(args,[provider_adapter(args)])


if __name__=='__main__':raise SystemExit(main())
