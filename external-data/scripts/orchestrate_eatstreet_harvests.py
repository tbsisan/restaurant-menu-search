#!/usr/bin/env python3
"""Explicit development EatStreet provider for the real shared scheduler."""
from __future__ import annotations
import argparse
import copy
from dataclasses import dataclass,replace
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import uuid
from menu_capture_storage import atomic_json,load_checkpoint
from menu_capture_control import Pacing
from menu_harvest_orchestrator_core import HarvestProvider,run_dispatch,worker_profile_id,iso
from resolve_proxy_env import resolve_profile,load_export_file
from scrape_network_policy import require_resolved_route
from eatstreet_contract import *
from eatstreet_data import parse_restaurant,parse_catalog
import eatstreet_lifecycle as lifecycle
from eatstreet_run_budget import EatStreetRunBudget

ROOT=Path(__file__).resolve().parents[2]
DEFAULT_TARGETS=ROOT/'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS=ROOT/'external-data/menu-scraping/eatstreet-target-supplements.json'
DEFAULT_OUTPUT_DIR=ROOT/'external-data/menu-scraping/eatstreet_spike'
DEFAULT_STATE=ROOT/'external-data/raw-untracked/eatstreet-orchestrator-state.local.json'
DEFAULT_LOG_DIR=ROOT/'external-data/raw-untracked/eatstreet-orchestrator-logs'

@dataclass(frozen=True)
class EatStreetTarget:
    name:str
    city:str
    ordering_url:str
    expected_restaurant_id:str|None=None
    provenance:tuple=()
    def __post_init__(self):
        if any(not isinstance(v,str) or not v.strip() for v in (self.name,self.city)):raise ValueError('Target name/city required')
        object.__setattr__(self,'ordering_url',canonical_url(self.ordering_url))
        object.__setattr__(self,'provenance',tuple(self.provenance))
        if self.expected_restaurant_id:native_id(self.expected_restaurant_id)
    @property
    def key(self):return self.ordering_url

def discover_targets(paths):
    targets={};sources=[];closed_names=set()
    for path in dict.fromkeys(p for p in paths if p):
        path=Path(path);raw=path.read_bytes();value=json.loads(raw) if path.suffix=='.json' else None
        if path.suffix=='.json':
            if not isinstance(value,dict) or value.get('schema_version')!=1 or not isinstance(value.get('targets'),list):raise ValueError('Invalid EatStreet target schema')
            rows=value['targets']
        elif path.suffix=='.jsonl':rows=[json.loads(x) for x in raw.decode().splitlines() if x.strip()]
        else:
            rows=[]
            for line in raw.decode().splitlines():
                if not line.startswith('|'):continue
                cells=[c.strip() for c in line.strip().strip('|').split('|')]
                if cells and cells[0].isdigit():cells=cells[1:]
                if len(cells)<3:continue
                for url in re.findall(r'https://eatstreet\.com/[^\s<>\[\]\(\)`|]+',' '.join(cells[2:])):
                    rows.append({'name':cells[0],'city':cells[1],'ordering_url':url})
        if any(not isinstance(row,dict) for row in rows):raise ValueError('Invalid EatStreet target row')
        sources.append((path,raw,rows))
        for row in rows:
            if row.get('result') in ('permanently_closed','temporarily_closed','resolution_failed') and isinstance(row.get('name'),str) and isinstance(row.get('city'),str):
                closed_names.add((row['name'].strip().casefold(),row['city'].strip().casefold()))
    for path,raw,rows in sources:
        for n,row in enumerate(rows,1):
            if row.get('result') in ('permanently_closed','temporarily_closed','resolution_failed'):continue
            if (str(row.get('name','')).strip().casefold(),str(row.get('city','')).strip().casefold()) in closed_names:continue
            links=row.get('ordering_urls',[])
            if not isinstance(links,list):raise ValueError('Invalid ordering_urls')
            direct=[row[k] for k in ('eatstreet_url','ordering_url','pos_url') if row.get(k)] + [x.get('url') if isinstance(x,dict) else x for x in links]
            for recorded_url in direct:
                try:url=canonical_url(recorded_url)
                except EatStreetError:continue
                t=EatStreetTarget(row['name'],row['city'],url,row.get('expected_restaurant_id'),
                    ({'path':str(path),'sha256':hashlib.sha256(raw).hexdigest(),'record':n,'recorded_url':recorded_url,'discovery':row.get('provenance')},))
                if t.key in targets:
                    old=targets[t.key]
                    if old.city.casefold()!=t.city.casefold() or old.expected_restaurant_id and t.expected_restaurant_id and old.expected_restaurant_id!=t.expected_restaurant_id:
                        raise ValueError('Conflicting EatStreet target identity')
                    t=replace(old,expected_restaurant_id=old.expected_restaurant_id or t.expected_restaurant_id,provenance=old.provenance+t.provenance)
                targets[t.key]=t
    return list(targets.values())

def batch_path(root,target,mode='pickup'):
    require_supported(mode);root=Path(root)/mode
    expected=root/(hashlib.sha256(target.key.encode()).hexdigest()+'.json');found=set()
    for p in root.glob('*.json'):
        base=p
        for suffix in ('.attempts.json','.checkpoint.json','.discovery-history.json'):
            if str(p).endswith(suffix):base=Path(str(p).removesuffix(suffix))
        try:
            row=load_checkpoint(p);scope=row.get('scope',row)
            if scope.get('provider',scope.get('platform'))=='eatstreet' and scope.get('source_url')==target.key and scope.get('order_mode')==mode:found.add(base)
        except (ValueError,OSError,AttributeError):continue
    if len(found)>1:raise ValueError('Ambiguous EatStreet output streams')
    return next(iter(found),expected)

def failure_effect(kind):
    if kind in ('browser_transport_error','proxy_verification_error','route_configuration_error'):return 'profile'
    if kind in ('source_auth_error','unsupported_source','source_data_rejected','evidence_invalid','output_lookup_ambiguous'):return 'target'
    return 'neutral'

def harvest_metrics(output,target,*,max_age_hours=24,run_id=None,pickup_at=None):
    expected_schedule=requested_schedule(pickup_at)
    result={'state':'missing','successful':0,'new_successful':0,'menu_complete':False,'batch_complete':False,'runtime_verified':False,
            'latest_attempt':None,'failure_kind':None,'failure_effect':'neutral','unproductive':False,'profile_health_effect':'neutral','target_failure':None,
            'requested_schedule':expected_schedule,'context_matches_request':False,'attempt_matches_request':False}
    try:
        attempt=load_checkpoint(str(output)+'.attempts.json');work=load_checkpoint(str(output)+'.checkpoint.json');capture=load_checkpoint(output)
        if attempt:
            if (attempt.get('schema_version')!=1 or attempt.get('platform')!='eatstreet' or attempt.get('source_url')!=target.key
                    or attempt.get('order_mode')!='pickup' or not isinstance(attempt.get('run_id'),str) or not attempt['run_id']
                    or attempt.get('status') not in ('running','preview','partial','complete','failed','interrupted')):raise ValueError('Wrong attempt identity')
            start=instant(attempt['started_at']);finish=instant(attempt['finished_at']) if 'finished_at' in attempt else datetime.now(timezone.utc)
            if not start<=finish<=datetime.now(timezone.utc) or attempt['status']!='running' and 'finished_at' not in attempt:raise ValueError('Invalid attempt chronology')
            result.update(state=attempt['status'],latest_attempt=attempt)
            attempt_schedule=attempt.get('requested_schedule')
            if attempt_schedule is None and capture and attempt['run_id']==capture.get('run',{}).get('run_id'):
                attempt_schedule=capture.get('context',{}).get('schedule') # Legacy published attempts.
            result['attempt_matches_request']=attempt_schedule==expected_schedule
            if not result['attempt_matches_request'] and attempt['status'] in ('preview','partial','complete'):
                result['state']='incompatible_context'
        if work and work.get('context'):
            # Historical evidence remains reusable, but is always reparsed/rehash-checked.
            if work.get('inventory_reference') and work['context'].get('schedule')==expected_schedule:
                context=work['context'];r=lifecycle.read(work['restaurant_reference']);m=lifecycle.read(work['inventory_reference'])
                ident=parse_restaurant(response_body(r,endpoint(context,'restaurant'),'restaurant'),target.key,target.expected_restaurant_id)
                if ident['raw']['city'].casefold()!=target.city.casefold():raise ValueError('Wrong target city')
                cat=parse_catalog(response_body(m,endpoint(context,'menu'),'menu'),ident)
                details,rejected=lifecycle.scan(work,cat,context,max_age_hours=max_age_hours)
                result.update(successful=len(details),reuse_rejections=rejected,context=context,context_matches_request=True)
        if capture:
            if capture['source_url']!=target.key or target.expected_restaurant_id and capture['context']['restaurant_id']!=target.expected_restaurant_id:raise ValueError('Wrong restaurant')
            if capture['context'].get('schedule')==expected_schedule:
                try:
                    details=lifecycle.validate_publication(capture,max_age_hours=max_age_hours)
                    result['successful']=max(result['successful'],len(details))
                    result.update(context_matches_request=True,context=capture['context'])
                    current=attempt and result['attempt_matches_request'] and attempt['run_id']==capture['run']['run_id'] and attempt['status'] in ('preview','partial','complete')
                    if current:
                        if lifecycle.read(attempt['capture'])!=capture:raise ValueError('Changed publication')
                        result.update(runtime_verified=True,menu_complete=capture['complete'],batch_complete=capture['completion']['batch_complete'],new_successful=capture['new_successful'])
                        previews=capture.get('preview_details',{})
                        result.update(fulfillment_verified=capture.get('fulfillment_verified',False),preview_captured_details=len(previews),
                                      preview_supported_details=sum(lifecycle.read(ref)['normalized']['supported'] for ref in previews.values()))
                except EatStreetError as e:
                    if e.code.startswith('expired'):result.update(state='stale',successful=0)
                    else:raise
        if attempt and result['attempt_matches_request'] and attempt['status'] in ('failed','interrupted'):
            kind=attempt.get('diagnostic',{}).get('kind');result.update(failure_kind=kind,failure_effect=failure_effect(kind))
        if run_id and (not attempt or attempt['run_id']!=run_id):result.update(runtime_verified=False,failure_kind='missing_current_attempt')
    except (ValueError,OSError,KeyError,TypeError):result.update(state='damaged',failure_kind='evidence_invalid',failure_effect='target',runtime_verified=False)
    result['accepted']=bool(result['runtime_verified'] and (not run_id or result['latest_attempt']['run_id']==run_id))
    result['unproductive']=result['failure_effect']=='profile'
    result['profile_health_effect']='negative' if result['unproductive'] else 'neutral'
    if result['failure_effect']=='target':result['target_failure']={'reason':result['failure_kind']}
    return result

def add_options(p,*,mixed=False):
    p.add_argument('--eatstreet-discovery-state',type=Path,default=DEFAULT_TARGETS if mixed else None)
    p.add_argument('--eatstreet-supplements',type=Path,default=DEFAULT_SUPPLEMENTS)
    p.add_argument('--eatstreet-cohort-only',action='store_true');p.add_argument('--eatstreet-item-ids',nargs='+')
    p.add_argument('--eatstreet-max-option-items',type=int,default=1);p.add_argument('--eatstreet-max-age-hours',type=float,default=24)
    p.add_argument('--eatstreet-per-category',type=int);p.add_argument('--eatstreet-mean-per-category',type=float);p.add_argument('--eatstreet-sample-seed',type=int)
    p.add_argument('--eatstreet-pickup-at');p.add_argument('--eatstreet-server',default='http://localhost:9377')
    p.add_argument('--eatstreet-max-request-attempts',type=int,default=2);p.add_argument('--eatstreet-retry-delay',type=float,nargs=2,default=(3,6))
    p.add_argument('--eatstreet-request-delay',type=float,nargs=2,default=(1,2))
    p.add_argument('--eatstreet-budget-file',type=Path);p.add_argument('--eatstreet-context-probe-coleslaw',action='store_true')

def validate_settings(args):
    lifecycle.validate_age(args.eatstreet_max_age_hours)
    requested_schedule(args.eatstreet_pickup_at)
    if args.run and not args.status and not args.once:raise ValueError('EatStreet development requires --once')
    if args.eatstreet_max_option_items<1:raise ValueError('Bounded positive EatStreet detail limit required')
    if args.eatstreet_max_request_attempts<1:raise ValueError('Positive request attempt limit required')
    pacing=Pacing({'request':args.eatstreet_request_delay,'retry':args.eatstreet_retry_delay})
    pacing.draw('request');pacing.draw('retry')
    for pid in args.eatstreet_item_ids or []:native_id(pid)
    if args.eatstreet_context_probe_coleslaw and args.eatstreet_budget_file is None:raise ValueError('Context probe requires explicit bounded-run ledger')
    if args.eatstreet_budget_file and (not args.eatstreet_item_ids or len(set(args.eatstreet_item_ids))>2 or args.eatstreet_max_option_items>2):raise ValueError('Bounded run requires1–2 explicit product IDs and detail cap<=2')

def record_failure(output,target,run_id,started,kind,pickup_at=None,**diagnostics):
    previous=load_checkpoint(str(output)+'.attempts.json')
    if previous and previous.get('run_id')!=run_id and instant(previous['started_at'])>=instant(started):return
    same_run=previous is not None and previous.get('run_id')==run_id
    report=copy.deepcopy(previous) if same_run else {}
    child_diagnostic=previous.get('diagnostic') if same_run else None
    if child_diagnostic and (not isinstance(child_diagnostic,dict) or child_diagnostic.get('phase')!='fleet_worker'):
        report['child_diagnostic']=copy.deepcopy(child_diagnostic)
    report.update(schema_version=1,platform='eatstreet',source_url=target.key,order_mode='pickup',run_id=run_id,
        requested_schedule=requested_schedule(pickup_at),status='interrupted' if kind=='interrupted' else 'failed',
        started_at=previous.get('started_at',started) if same_run else started,finished_at=lifecycle.now(),
        diagnostic={**diagnostics,'kind':kind,'phase':'fleet_worker'},complete=False,accepted=False)
    atomic_json(output.parent/(output.stem+'-raw')/run_id/'attempt-report.json',report)
    atomic_json(str(output)+'.attempts.json',report)


def stop_scraper(process):
    """Only interruption cleanup is time-bounded; source jobs keep their limits."""
    process.terminate()
    try:process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill();process.wait(timeout=5)


def worker(args):
    target=EatStreetTarget(**json.loads(args.target_json));profile=worker_profile_id(args.profile_id);run_id=args.run_id or uuid.uuid4().hex
    output=Path(args.output);started=lifecycle.now();code=2;kind=None;cleanup_error=None
    before=harvest_metrics(output,target,max_age_hours=args.eatstreet_max_age_hours,pickup_at=args.eatstreet_pickup_at)
    try:
        values=resolve_profile(json.loads(Path(args.pool).read_text()),json.loads(Path(args.profile_map).read_text()),profile,load_export_file(Path(args.secrets)))
        require_resolved_route(values,'EatStreet worker')
        if values.get('CAMOFOX_PROXY_KIND',values.get('CAMOUFOX_PROXY_KIND')) not in ('static','datacenter'):raise ValueError('Datacenter required')
        env={k:v for k,v in os.environ.items() if not k.startswith(('CAMOFOX_PROXY_','CAMOUFOX_PROXY_'))}
        env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in values.items()})
        command=[sys.executable,str(Path(__file__).with_name('scrape_eatstreet_menu.py')),target.key,str(output),'--user',profile,'--run-id',run_id,
            '--detail-limit',str(args.eatstreet_max_option_items),'--max-age-hours',str(args.eatstreet_max_age_hours),'--server',args.eatstreet_server,
            '--max-request-attempts',str(args.eatstreet_max_request_attempts),'--retry-delay',*map(str,args.eatstreet_retry_delay)]
        command+=['--request-delay',*map(str,args.eatstreet_request_delay)]
        if args.eatstreet_budget_file:command+=['--budget-file',str(args.eatstreet_budget_file)]
        if args.eatstreet_context_probe_coleslaw:command+=['--context-probe-coleslaw']
        if target.expected_restaurant_id:command+=['--expected-restaurant-id',target.expected_restaurant_id]
        if args.eatstreet_item_ids:command+=['--item-ids',*args.eatstreet_item_ids]
        for option in ('per-category','mean-per-category','sample-seed','pickup-at'):
            value=getattr(args,'eatstreet_'+option.replace('-','_'))
            if value is not None:command+=['--'+option,str(value)]
        process=subprocess.Popen(command,env=env)
        try:code=process.wait()
        except KeyboardInterrupt:
            try:stop_scraper(process)
            except (OSError,subprocess.SubprocessError) as error:cleanup_error=type(error).__name__
            raise
        current=harvest_metrics(output,target,max_age_hours=args.eatstreet_max_age_hours,run_id=run_id,pickup_at=args.eatstreet_pickup_at)
        report=current['latest_attempt'] or {}
        if report.get('run_id')!=run_id or report.get('status')=='running' or code!=0 and report.get('status') in ('preview','partial','complete'):
            kind='interrupted' if code in (130,-2,-15) else 'worker_process_failed'
    except KeyboardInterrupt:code=130;kind='interrupted'
    except (OSError,ValueError,RuntimeError,KeyError):code=2;kind='route_configuration_error'
    except Exception:code=2;kind='worker_process_failed'
    finally:
        write_error=None
        if kind:
            try:record_failure(output,target,run_id,started,kind,args.eatstreet_pickup_at,cleanup_error_type=cleanup_error)
            except (OSError,ValueError,RuntimeError) as error:write_error=type(error).__name__
        metrics=harvest_metrics(output,target,max_age_hours=args.eatstreet_max_age_hours,run_id=run_id,pickup_at=args.eatstreet_pickup_at)
        if code!=0:metrics.update(accepted=False,runtime_verified=False,menu_complete=False,batch_complete=False)
        if kind and metrics['state']!='damaged':
            effect=failure_effect(kind)
            metrics.update(failure_kind=kind,failure_effect=effect,unproductive=effect=='profile',
                profile_health_effect='negative' if effect=='profile' else 'neutral',target_failure={'reason':kind} if effect=='target' else None)
        if code==0 and not metrics['accepted']:code=2
        metrics.update(successful_before=before['successful'],successful_after=metrics['successful'])
        atomic_json(args.done_file,{'finished_at':lifecycle.now(),'exit_code':code,'metrics':metrics,
                                  'unproductive':metrics['unproductive'],'target_failure':metrics['target_failure'],
                                  'attempt_report_write_error':write_error,'child_cleanup_error_type':cleanup_error})
    return code

def launch_worker(*,profile_id,target,mode,mean_per_section,args,state):
    require_supported(mode);output=batch_path(args.output_dir,target);run_id=uuid.uuid4().hex;job_id=run_id[:12]
    args.log_dir.mkdir(parents=True,exist_ok=True);log=args.log_dir/(job_id+'.log');done=args.log_dir/(job_id+'.done.json')
    cmd=[sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,'--target-json',json.dumps(target.__dict__),
         '--output',str(output),'--done-file',str(done),'--mode','pickup','--run-id',run_id,'--pool',str(args.pool),'--profile-map',str(args.profile_map),'--secrets',str(args.secrets)]
    for option in ('max-option-items','max-age-hours','server','max-request-attempts','per-category','mean-per-category','sample-seed','pickup-at'):
        value=getattr(args,'eatstreet_'+option.replace('-','_'))
        if value is not None:cmd+=['--eatstreet-'+option,str(value)]
    cmd+=['--eatstreet-retry-delay',*map(str,args.eatstreet_retry_delay)]
    cmd+=['--eatstreet-request-delay',*map(str,args.eatstreet_request_delay)]
    if args.eatstreet_budget_file:cmd+=['--eatstreet-budget-file',str(args.eatstreet_budget_file)]
    if args.eatstreet_context_probe_coleslaw:cmd+=['--eatstreet-context-probe-coleslaw']
    if args.eatstreet_item_ids:cmd+=['--eatstreet-item-ids',*args.eatstreet_item_ids]
    elif args.eatstreet_mean_per_category is None and args.eatstreet_per_category is None:cmd+=['--eatstreet-mean-per-category',str(mean_per_section)]
    if args.eatstreet_budget_file:
        mapping=json.loads(args.profile_map.read_text());route=next(p['route_id'] for p in mapping['profiles'] if p['profile_id']==profile_id)
        EatStreetRunBudget(args.eatstreet_budget_file).job(run_id,target.key,args.eatstreet_item_ids,profile_id,route)
    with log.open('w') as h:process=subprocess.Popen(cmd,stdout=h,stderr=subprocess.STDOUT,start_new_session=True)
    job={'job_id':job_id,'run_id':run_id,'pid':process.pid,'profile_id':profile_id,'target_key':target.key,'target_name':target.name,'city':target.city,
         'mode':mode,'worker_scope':'persistent_product_batch','started_at':iso(),'output':str(output),'log':str(log),'done_file':str(done),'status':'running'}
    state['jobs'][job_id]=job;return job

def provider_adapter(args):
    validate_settings(args)
    def targets():
        paths=[args.restaurants] if args.eatstreet_cohort_only else [args.restaurants,args.eatstreet_discovery_state,args.eatstreet_supplements]
        out=discover_targets(paths)
        if not out:raise ValueError('No retained direct EatStreet targets; historical mentions are not runnable')
        return out
    def metrics(t):
        try:return harvest_metrics(batch_path(args.output_dir,t),t,max_age_hours=args.eatstreet_max_age_hours,pickup_at=args.eatstreet_pickup_at)
        except ValueError:return {'state':'damaged','failure_kind':'output_lookup_ambiguous','failure_effect':'target','latest_attempt':None,'runtime_verified':False,'menu_complete':False}
    def recent(values,cooldown):
        clock=datetime.now(timezone.utc)
        return {t.key for t in values if (a:=metrics(t)['latest_attempt']) and clock-cooldown<=instant(a['started_at'])<=clock}
    def blocked(values):return {(t.key,'pickup'):{'reason':m['failure_kind']} for t in values if (m:=metrics(t))['state']=='damaged' or not args.clear_blocked_work and m['failure_effect']=='target'}
    return HarvestProvider('eatstreet',('pickup',),targets,lambda ts:{(t.key,'pickup') for t in ts if (m:=metrics(t))['runtime_verified'] and m['menu_complete']},recent,
        lambda t,m:batch_path(args.output_dir,t,m),lambda p,t,m,mean,s:launch_worker(profile_id=p,target=t,mode=m,mean_per_section=mean,args=args,state=s),blocked)

def parser():
    import orchestrate_doordash_harvests as dd
    p=dd.parser();p.description=__doc__;p.set_defaults(restaurants=DEFAULT_TARGETS,output_dir=DEFAULT_OUTPUT_DIR,state=DEFAULT_STATE,log_dir=DEFAULT_LOG_DIR,order_mode='pickup')
    add_options(p);p.add_argument('--target-json',help=argparse.SUPPRESS);p.add_argument('--run-id',help=argparse.SUPPRESS);return p

def main():
    signal.signal(signal.SIGTERM,lambda *_:(_ for _ in ()).throw(KeyboardInterrupt()))
    args=parser().parse_args()
    return worker(args) if args._worker else run_dispatch(args,[provider_adapter(args)])

if __name__=='__main__':raise SystemExit(main())
