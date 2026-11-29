#!/usr/bin/env python3
"""Opt-in AppFront HarvestProvider adapter to the actual shared scheduler."""
import argparse
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import uuid

from appfront_capture_storage import now
from appfront_contract import AppFrontError, instant
from appfront_harvest_targets import AppFrontTarget,discover_targets,batch_path
from appfront_harvest_metrics import harvest_metrics
from menu_capture_storage import atomic_json,capture_lock,load_checkpoint
from menu_harvest_orchestrator_core import HarvestProvider,run_dispatch,worker_profile_id
from resolve_proxy_env import resolve_profile,load_export_file
from scrape_network_policy import require_resolved_route

ROOT=Path(__file__).resolve().parents[2]
DEFAULT_TARGETS=ROOT/'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS=ROOT/'external-data/menu-scraping/appfront-target-supplements.json'
DEFAULT_OUTPUT_DIR=ROOT/'external-data/menu-scraping/appfront_spike'


def add_options(p,*,mixed=False):
    p.add_argument('--appfront-discovery-state',type=Path,default=DEFAULT_TARGETS if mixed else None)
    p.add_argument('--appfront-supplements',type=Path,default=DEFAULT_SUPPLEMENTS)
    p.add_argument('--appfront-cohort-only',action='store_true',help='use only explicit --restaurants targets')
    p.add_argument('--appfront-item-id',help='explicit item; required until inventory is validated')
    p.add_argument('--appfront-item-ids',nargs='+');p.add_argument('--appfront-batch',action='store_true')
    p.add_argument('--appfront-scope',default='ordinary_menu',choices=('explicit_items','ordinary_menu','ordinary_and_promotional'))
    p.add_argument('--appfront-per-category',type=int);p.add_argument('--appfront-sample-seed',type=int)
    p.add_argument('--appfront-detail-limit',type=int,default=0)
    p.add_argument('--appfront-pickup-at',default='asap');p.add_argument('--appfront-server',default='http://localhost:9377')
    p.add_argument('--appfront-max-age-hours',type=float,default=24)
    p.add_argument('--appfront-max-request-attempts',type=int,default=2)
    p.add_argument('--appfront-request-delay',nargs=2,type=float,default=(1,2));p.add_argument('--appfront-retry-delay',nargs=2,type=float,default=(3,6))


def forward(args,prefix=''):
    result=[]
    for key in ('item-id','pickup-at','server','max-request-attempts'):
        value=getattr(args,'appfront_'+key.replace('-','_'))
        if value is not None:result+=['--'+prefix+key,str(value)]
    for key in ('request-delay','retry-delay'):result+=['--'+prefix+key,*map(str,getattr(args,'appfront_'+key.replace('-','_')))]
    result+=['--'+prefix+'max-age-hours',str(args.appfront_max_age_hours)]
    if args.appfront_batch:
        result+=['--'+prefix+'batch','--'+prefix+'scope',args.appfront_scope,'--'+prefix+'detail-limit',str(args.appfront_detail_limit)]
        if args.appfront_item_ids:result+=['--'+prefix+'item-ids',*args.appfront_item_ids]
        if args.appfront_per_category is not None:result+=['--'+prefix+'per-category',str(args.appfront_per_category)]
        if args.appfront_sample_seed is not None:result+=['--'+prefix+'sample-seed',str(args.appfront_sample_seed)]
    return result


def record_failure(output,target,run_id,started,kind):
    with capture_lock(str(output)+'.lock'):
        previous=load_checkpoint(str(output)+'.attempts.json')
        work=load_checkpoint(str(output)+'.checkpoint.json')
        reports=[r for r in (previous,(work or{}).get('last_attempt'))if isinstance(r,dict)]
        # A stale wrapper must not replace a newer attempt, including the checkpoint mirror.
        for prior in reports:
            if prior.get('run_id')!=run_id and instant(prior['started_at'])>=instant(started):return
        same_run=[]
        for prior in reports:
            if (prior.get('run_id')==run_id and prior.get('schema_version')==1 and prior.get('platform')=='appfront'
                and prior.get('source_url')in target.entry_urls and prior.get('branch_id')==target.branch_id
                and prior.get('order_mode')=='pickup' and prior.get('status')in ('running','partial','preview','complete','failed','interrupted')):
                began=instant(prior['started_at']);ended=instant(prior.get('finished_at',prior['started_at']))
                if ended>=began:same_run.append(prior)
        report=deepcopy(max(same_run,key=lambda r:instant(r.get('finished_at',r['started_at']))))if same_run else{}
        # Keep the child's original observation/cleanup facts; the wrapper records its own failure.
        if report.get('diagnostic',{}).get('phase')!='fleet_worker':
            if 'diagnostic'in report:report['child_diagnostic']=deepcopy(report['diagnostic'])
            if 'finished_at'in report:report['child_finished_at']=report['finished_at']
        report.update(schema_version=1,platform='appfront',source_url=target.ordering_url,branch_id=target.branch_id,
            order_mode='pickup',run_id=run_id,started_at=report.get('started_at',started),wrapper_started_at=started,
            finished_at=now(),status='interrupted'if kind=='interrupted'else'failed',complete=False,
            diagnostic={'kind':kind,'phase':'fleet_worker'})
        def invalidate_completion(progress):
            if not isinstance(progress,dict):return
            for key,value in progress.items():
                if key=='complete'or key.endswith('_complete')or key=='latest_attempt_valid':progress[key]=False
                elif isinstance(value,dict):invalidate_completion(value)
        invalidate_completion(report.get('progress'))
        atomic_json(str(output)+'.attempts.json',report)
        if work:work['last_attempt']=report;atomic_json(str(output)+'.checkpoint.json',work)


def worker(args):
    try:target=AppFrontTarget(**json.loads(args.target_json))
    except (ValueError,TypeError,KeyError):
        atomic_json(args.done_file,{'finished_at':now(),'exit_code':2,'unproductive':False,'target_failure':{'reason':'invalid_saved_target'},
            'metrics':{'state':'damaged','accepted':False,'runtime_verified':False,'successful':0,'failure_kind':'invalid_saved_target',
                       'failure_effect':'target','profile_health_effect':'neutral'}})
        return 2
    profile=worker_profile_id(args.profile_id)
    output=Path(args.output);run_id=args.run_id or uuid.uuid4().hex;started=now();code=2;kind=None
    before=harvest_metrics(output,target,max_age_hours=args.appfront_max_age_hours)
    try:
        if args.mode!='pickup':raise AppFrontError('unsupported_order_mode')
        values=resolve_profile(json.loads(Path(args.pool).read_text()),json.loads(Path(args.profile_map).read_text()),profile,load_export_file(Path(args.secrets)))
        require_resolved_route(values,'AppFront worker')
        if values.get('CAMOFOX_PROXY_KIND')not in ('static','datacenter'):raise AppFrontError('datacenter_route_required')
        env={k:v for k,v in os.environ.items()if not k.startswith(('CAMOFOX_PROXY_','CAMOUFOX_PROXY_'))}
        env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in values.items()})
        command=[sys.executable,str(Path(__file__).with_name('scrape_appfront_menu.py')),target.ordering_url,str(output),
            '--branch-id',target.branch_id,'--user',profile,'--run-id',run_id]+forward(args)
        if args.appfront_batch and not args.appfront_item_id and not args.appfront_item_ids and args.appfront_per_category is None:
            command+=['--mean-per-category',str(args.mean_per_section)]
        for key in ('branch_name','branch_address'):
            if value:=getattr(target,key):command+=['--'+key.replace('_','-'),value]
        child=subprocess.Popen(command,env=env)
        try:code=child.wait()
        except KeyboardInterrupt:
            child.terminate()
            try:child.wait(timeout=30)
            except subprocess.TimeoutExpired:child.kill();child.wait(timeout=5)
            raise
        check=harvest_metrics(output,target,run_id=run_id,max_age_hours=args.appfront_max_age_hours)
        latest=check.get('latest_attempt')or{}
        if latest.get('run_id')!=run_id or latest.get('status')=='running':kind='worker_process_failed'
        elif code==0 and not check.get('runtime_verified'):kind='current_run_evidence_invalid';code=2
    except KeyboardInterrupt:code=130;kind='interrupted'
    except (OSError,ValueError,RuntimeError):code=2;kind='worker_configuration_error'
    finally:
        if kind:record_failure(output,target,run_id,started,kind)
        check=harvest_metrics(output,target,run_id=run_id,max_age_hours=args.appfront_max_age_hours)
        check.update(successful_before=before['successful'],successful_after=check['successful'])
        atomic_json(args.done_file,{'finished_at':now(),'exit_code':code,'metrics':check,'unproductive':check['unproductive'],'target_failure':check['target_failure']})
    return code


def launch_worker(*,profile_id,target,mode,mean_per_section,args,state):
    output=batch_path(args.output_dir,target,mode);run_id=uuid.uuid4().hex;job_id=run_id[:12]
    args.log_dir.mkdir(parents=True,exist_ok=True);log=args.log_dir/(job_id+'.log');done=args.log_dir/(job_id+'.done.json')
    command=[sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,'--target-json',json.dumps(asdict(target)),
        '--output',str(output),'--done-file',str(done),'--mode',mode,'--run-id',run_id,'--mean-per-section',str(mean_per_section),
        '--pool',str(args.pool),'--profile-map',str(args.profile_map),'--secrets',str(args.secrets)]+forward(args,'appfront-')
    if args.appfront_batch and args.appfront_sample_seed is None:command+=['--appfront-sample-seed',str(int(run_id[:16],16))]
    with log.open('w')as handle:child=subprocess.Popen(command,stdout=handle,stderr=subprocess.STDOUT,start_new_session=True)
    job={'job_id':job_id,'run_id':run_id,'pid':child.pid,'profile_id':profile_id,'target_key':target.key,'target_name':target.name,
         'city':target.city,'mode':mode,'started_at':now(),'output':str(output),'log':str(log),'done_file':str(done),'status':'running',
         'worker_scope':'persistent_batch'if args.appfront_batch else'explicit_item',
         'sampling_applied':bool(args.appfront_batch and not(args.appfront_item_id or args.appfront_item_ids)),
         'capture_scope':args.appfront_scope if args.appfront_batch else'explicit_items','mean_per_section':mean_per_section}
    state['jobs'][job_id]=job;return job


def provider_adapter(args):
    if args.run and not args.status and not args.once:raise ValueError('AppFront development dispatch requires --once')
    if args.run and not args.appfront_batch and not args.appfront_item_id:raise ValueError('AppFront requires an explicit item or validated-inventory batch')
    def targets():return discover_targets([args.restaurants]if args.appfront_cohort_only else[args.restaurants,args.appfront_discovery_state,args.appfront_supplements])
    def metric(t):return harvest_metrics(batch_path(args.output_dir,t),t,max_age_hours=args.appfront_max_age_hours)
    def recent(values,cooldown):
        clock=datetime.now(timezone.utc)
        return {t.key for t in values if (r:=metric(t)['latest_attempt'])and clock-cooldown<=instant(r['started_at'])<=clock}
    def completed(values):
        return {(t.key,'pickup')for t in values if (m:=metric(t))['runtime_verified']and m['menu_complete']
                and (args.appfront_pickup_at=='asap'and m['context']['schedule']['kind']=='asap'or m['context']['schedule'].get('requested_for')==args.appfront_pickup_at)}
    return HarvestProvider('appfront',('pickup',),targets,completed,recent,
        lambda t,m:batch_path(args.output_dir,t,m),lambda profile,target,mode,mean,state:launch_worker(profile_id=profile,target=target,mode=mode,
            mean_per_section=mean,args=args,state=state),lambda values:{(t.key,'pickup'):{'reason':'evidence_invalid'}for t in values if metric(t)['state']=='damaged'})


def parser():
    import orchestrate_doordash_harvests as dd
    p=dd.parser();p.description=__doc__;p.set_defaults(restaurants=DEFAULT_TARGETS,output_dir=DEFAULT_OUTPUT_DIR,
        state=ROOT/'external-data/raw-untracked/appfront-orchestrator-state.local.json',log_dir=ROOT/'external-data/raw-untracked/appfront-orchestrator-logs',order_mode='pickup')
    add_options(p);p.add_argument('--target-json');p.add_argument('--run-id');return p


def main():
    signal.signal(signal.SIGTERM,lambda *_:(_ for _ in ()).throw(KeyboardInterrupt()))
    args=parser().parse_args()
    return worker(args)if args._worker else run_dispatch(args,[provider_adapter(args)])


if __name__=='__main__':raise SystemExit(main())
