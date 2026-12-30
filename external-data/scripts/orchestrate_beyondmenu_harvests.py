#!/usr/bin/env python3
"""BeyondMenu adapter for the shared fleet. Pickup and dry-run are defaults."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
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
from urllib.parse import urlsplit,urlunsplit

from beyondmenu_catalog import restaurant_id
from beyondmenu_capture_storage import (checkpoint_path,read_main,
    read_work,reusable,task_key,validate_capture,validate_inventory,capture_time,detail_time)
from beyondmenu_fulfillment import MODES
from beyondmenu_observation_history import history_path,read_capture,current_observation
from beyondmenu_capture_control import OPTIONS_REQUEST_DELAY
from menu_capture_storage import CheckpointError,atomic_json,load_checkpoint
from menu_harvest_orchestrator_core import HarvestProvider,iso,run_dispatch,sampling_cli_flags,worker_profile_id,worker_is_unproductive
from harvest_location import location_flags
from resolve_proxy_env import load_export_file,resolve_profile
from scrape_network_policy import require_resolved_route

ROOT=Path(__file__).resolve().parents[2]
SCRAPER=ROOT/'external-data/scripts/scrape_beyondmenu_menu.py'
DEFAULT_TARGETS=ROOT/'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_OUTPUT_DIR=ROOT/'external-data/menu-scraping/beyondmenu_spike'
DEFAULT_STATE=ROOT/'external-data/raw-untracked/beyondmenu-orchestrator-state.local.json'
DEFAULT_LOG_DIR=ROOT/'external-data/raw-untracked/beyondmenu-orchestrator-logs'
DEFAULT_MAX_AGE_HOURS=24.
TARGET_FAILURES={'unsupported_menu_structure','options_rejected','catalog_rejected','inventory_incomplete',
    'fulfillment_unverified','local_storage_error','checkpoint_invalid'}


def source_url(value):
    parts=urlsplit(value)
    if parts.scheme!='https' or parts.username or parts.password or parts.port or parts.fragment:
        raise ValueError('Expected an HTTPS BeyondMenu restaurant URL')
    restaurant_id(value)
    return urlunsplit(('https','www.beyondmenu.com',parts.path,'',''))


@dataclass(frozen=True)
class BeyondMenuTarget:
    name:str
    city:str
    ordering_url:str

    @property
    def key(self):return restaurant_id(self.ordering_url)


def parse_targets(path):
    """Discover saved URLs only; a provider label without a URL is not a target."""
    path=Path(path);rows=[]
    if path.suffix=='.jsonl':
        for line in path.read_text().splitlines():
            if not line.strip():continue
            row=json.loads(line)
            if row.get('result') in ('permanently_closed','temporarily_closed','resolution_failed'):continue
            url=row.get('pos_url') or ''
            if urlsplit(url).hostname in ('www.beyondmenu.com','beyondmenu.com'):
                rows.append((row.get('name'),row.get('city'),url))
    else:
        for line in path.read_text().splitlines():
            if not line.startswith('|'):continue
            cells=[v.strip() for v in line.strip().strip('|').split('|')]
            if cells and cells[0].isdigit():cells=cells[1:]
            if len(cells)>=5 and cells[3].casefold().replace(' ','')=='beyondmenu':rows.append((cells[0],cells[1],cells[4]))
    targets=[];seen={}
    for name,city,url in rows:
        if not isinstance(name,str) or not name.strip() or not isinstance(city,str) or not city.strip():
            raise ValueError('BeyondMenu target lacks name/city')
        target=BeyondMenuTarget(name,city,source_url(url))
        if target.key in seen:
            if seen[target.key].city.casefold()!=target.city.casefold():raise ValueError('Conflicting BeyondMenu target city')
            continue  # One stable restaurant ID, including observed name/URL aliases.
        targets.append(target);seen[target.key]=target
    return targets


def slug(value):return re.sub('[^a-z0-9]+','-',value.casefold()).strip('-') or 'restaurant'


def batch_path(root,target,mode='pickup'):
    if mode not in MODES:raise ValueError('BeyondMenu requires pickup or delivery')
    root=Path(root)/mode
    canonical=root/f'{slug(target.name)}-{slug(target.city)}-{target.key}-beyondmenu-{mode}.json'
    if canonical.exists() or checkpoint_path(canonical).exists():return canonical
    candidates=[]
    for path in root.glob('*.json'):
        try:
            value=load_checkpoint(path)
            if path.name.endswith('.checkpoint.json'):
                if value.get('platform')!='beyondmenu':continue
                output=Path(str(path).removesuffix('.checkpoint.json'))
                match=value.get('restaurant_id')==target.key
            else:
                if value.get('schema_version') not in (4,5) or not isinstance(value.get('result'),list):continue
                output=path;match=restaurant_id(value['source_url'])==target.key
            if match and value.get('order_mode')==mode:candidates.append((path.stat().st_mtime,output))
        except (OSError,ValueError,KeyError,TypeError,AttributeError):continue
    return max(candidates,key=lambda pair:pair[0])[1] if candidates else canonical


def harvest_metrics(path,target,*,mode='pickup',max_age_hours=DEFAULT_MAX_AGE_HOURS,now=None):
    result={'successful':0,'successful_receipts':{},'artifact_complete':False,'catalog_complete':False,
        'fresh':False,'checkpoint_error':None,'run_id':None,'source_url':target.ordering_url,
        'active_batch_items':0,'active_batch_pending':0,'deferred_items':0,'runtime_verified':False}
    now=now or dt.datetime.now(dt.timezone.utc)
    def fresh(timestamp):return 0<=(now.timestamp()-timestamp)<=max_age_hours*3600
    try:
        work=read_work(path,target.ordering_url,mode)
        main=read_main(path,target.ordering_url,mode)
        validated=validate_capture(main,target.ordering_url,mode,allow_invalid_options=True) if main else None
        if validated:
            result['catalog_complete']=True
            result['runtime_verified']=validated['runtime_verified']
            run=main.get('capture_run') or {}
            result.update(run_id=run.get('run_id'),source_url=main['source_url'])
            result['fresh']=bool(validated['runtime_verified'] and fresh(capture_time(run['captured_at']).timestamp()) and
                fresh(capture_time(run.get('started_at',run['captured_at'])).timestamp()) and
                all(fresh(detail_time(item)) and fresh(item['captured_at']) for item in validated['items'].values()))
            result['artifact_complete']=result['fresh'] and validated['all_done'] and current_observation(main,output=path,mode=mode)
        current=None
        if work.get('current_inventory'):
            current=read_capture(work['current_inventory']);_,context=validate_inventory(current,target.ordering_url,mode)
            result['catalog_complete']=(current_observation(current,mode=mode) and
                (not work.get('run_id') or work.get('inventory_run_id')==work['run_id']))
            if main and main.get('capture_run',{}).get('run_id')!=work['inventory_run_id']:result['artifact_complete']=False
        elif main:
            current=main;context=validated['fulfillment']
            result['catalog_complete']=current_observation(main,mode=mode)
        if current:
            tasks={task_key(item,context):item for item in current['result']};successful={}
            for key,item in tasks.items():
                entry=work['entries'].get(key)
                value=reusable(entry,item,context) if entry else None
                if value and fresh(detail_time(value)) and fresh(value['captured_at']):successful[key]=value
            result['successful_receipts']={tasks[k]['item_id']:v['option_receipt']['sha256'] for k,v in successful.items()}
            result['successful']=len(result['successful_receipts'])
            selection=work['selection'];active=(set(selection.get('selected_keys',()))-set(selection.get('deferred_keys',())))&set(tasks)
            result.update(active_batch_items=len(active),active_batch_pending=len(active-set(successful)),
                          deferred_items=len(selection.get('deferred_keys',())))
    except (OSError,ValueError,KeyError,TypeError,AttributeError,RuntimeError) as error:
        result.update(artifact_complete=False,checkpoint_error=getattr(error,'reason','beyondmenu_capture_invalid'))
    return result


def attempt_report(path,target,run_id=None,mode='pickup'):
    try:
        report=load_checkpoint(str(path)+'.attempts.json',schema_version=1,fields={'run_id':str,'source_url':str,'status':str})
        if (report is None or restaurant_id(report['source_url'])!=target.key or report.get('order_mode')!=mode or
            run_id is not None and report['run_id']!=run_id):return {}
        return report
    except (ValueError,TypeError,KeyError):return {}


def worker(args):
    target=BeyondMenuTarget(**json.loads(args.target_json));source_url(target.ordering_url)
    profile=worker_profile_id(args.profile_id);mode=args.mode or 'pickup'
    output=Path(args.output);run_id=uuid.uuid4().hex;exit_code=1;kind=None
    before=harvest_metrics(output,target,mode=mode,max_age_hours=args.beyondmenu_max_age_hours)
    try:
        if before['checkpoint_error']:exit_code,kind=3,'checkpoint_invalid';return exit_code
        try:
            resolved=resolve_profile(json.loads(Path(args.pool).read_text()),json.loads(Path(args.profile_map).read_text()),
                profile,load_export_file(Path(args.secrets)))
            require_resolved_route(resolved,'BeyondMenu worker')
        except (OSError,ValueError,KeyError,RuntimeError):exit_code,kind=5,'route_configuration_error';return exit_code
        env={k:v for k,v in os.environ.items() if not k.startswith(('CAMOUFOX_PROXY_','CAMOFOX_PROXY_'))}
        env.update(resolved);env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in resolved.items() if k.startswith('CAMOFOX_')})
        command=[sys.executable,str(SCRAPER),before['source_url'],str(output),'--user',profile,'--run-id',run_id,
            '--order-mode',mode,'--sample-seed',str(args.random_seed if args.random_seed is not None else int(run_id[:12],16)),
            '--detail-limit',str(args.beyondmenu_max_option_items),'--detail-max-age-hours',str(args.beyondmenu_max_age_hours)]
        if getattr(args,'target_fraction',None) is not None:
            command+=['--target-fraction',str(args.target_fraction)]
        else:
            command+=['--mean-per-category',str(args.mean_per_section)]
        if getattr(args,'max_per_section',None) is not None:
            command+=['--max-per-category',str(args.max_per_section)]
        if (getattr(args,'overlap_rate',0.0) or 0.0)>0:
            command+=['--overlap-rate',str(args.overlap_rate)]
        command+=['--options-delay',*map(str,args.beyondmenu_options_delay)]
        command += location_flags(env, 'beyondmenu', target)
        if args.beyondmenu_delivery_address:command+=['--delivery-address',args.beyondmenu_delivery_address]
        exit_code=subprocess.run(command,env=env,check=False).returncode
        if exit_code==3:kind='local_storage_error'
        report=attempt_report(output,target,run_id,mode)
        after=harvest_metrics(output,target,mode=mode,max_age_hours=args.beyondmenu_max_age_hours)
        if after['checkpoint_error']:exit_code,kind=3,'checkpoint_invalid'
        elif exit_code==0 and not (report.get('status')=='success' and after['run_id']==run_id and after['runtime_verified']):
            exit_code,kind=2,'current_run_not_verified'
        return exit_code
    except OSError:exit_code,kind=3,'local_storage_error';return exit_code
    finally:
        after=harvest_metrics(output,target,mode=mode,max_age_hours=args.beyondmenu_max_age_hours)
        report=attempt_report(output,target,run_id,mode)
        current=report.get('status')=='success' and after['run_id']==run_id and after['runtime_verified']
        kind=kind or report.get('diagnostic',{}).get('kind') or ('worker_failed' if exit_code else None)
        if exit_code in (130,-2) and not report:kind='interrupted'
        metrics={**after,'successful_before':before['successful'],'successful_after':after['successful'],
            'new_successful':sum(before['successful_receipts'].get(key)!=value for key,value in after['successful_receipts'].items()),
            'artifact_complete':bool(exit_code==0 and current and after['artifact_complete']),
            'current_run_reported':current,'run_id':run_id,'order_mode':mode,'failure_kind':kind if exit_code else None,
            'completion_scope':'served_document','options_scope':'returned_groups_for_all_listed_sizes'}
        unavailable=kind=='ordering_unavailable' and report.get('status')=='failed'
        if unavailable:
            metrics['ordering_availability']={'status':kind,'banner':report['diagnostic']['reason'],
                'observed_at':report['finished_at']}
        atomic_json(args.done_file,{'finished_at':iso(),'exit_code':exit_code,'metrics':metrics,
            'unproductive':not unavailable and worker_is_unproductive(exit_code,metrics) and kind not in TARGET_FAILURES and kind!='interrupted',
            'target_failure':{'reason':kind} if kind in TARGET_FAILURES else None})


def launch_worker(*,profile_id,target,mean_per_section,args,state,mode='pickup'):
    output=batch_path(args.output_dir,target,mode);job_id=uuid.uuid4().hex[:12]
    # A new batch needs a fresh Poisson draw, including after a zero draw.
    # The committed queue still resumes without redrawing after interruption.
    sample_seed=int(job_id,16)
    args.log_dir.mkdir(parents=True,exist_ok=True);log=args.log_dir/(job_id+'.log');done=args.log_dir/(job_id+'.done.json')
    command=[sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,
        '--target-json',json.dumps(target.__dict__),'--output',str(output),'--done-file',str(done),'--mode',mode,
        '--pool',str(args.pool),'--profile-map',str(args.profile_map),'--secrets',str(args.secrets),
        *sampling_cli_flags(state,args,mean_per_section),'--beyondmenu-max-age-hours',str(args.beyondmenu_max_age_hours),
        '--beyondmenu-max-option-items',str(args.beyondmenu_max_option_items)]
    command+=['--beyondmenu-options-delay',*map(str,args.beyondmenu_options_delay)]
    command+=['--random-seed',str(sample_seed)]
    if args.beyondmenu_delivery_address:command+=['--beyondmenu-delivery-address',args.beyondmenu_delivery_address]
    with log.open('w') as handle:process=subprocess.Popen(command,stdout=handle,stderr=subprocess.STDOUT,start_new_session=True)
    job={'job_id':job_id,'pid':process.pid,'profile_id':profile_id,'target_key':target.key,'target_name':target.name,
        'city':target.city,'mode':mode,'sample_seed':sample_seed,'started_at':iso(),'output':str(output),'log':str(log),'done_file':str(done),'status':'running'}
    state['jobs'][job_id]=job;return job


def provider_adapter(args):
    if not math.isfinite(args.beyondmenu_max_age_hours) or args.beyondmenu_max_age_hours<=0:raise ValueError('BeyondMenu max age must be finite and positive')
    if args.beyondmenu_max_option_items<0:raise ValueError('BeyondMenu detail limit cannot be negative')
    from menu_capture_control import Pacing
    Pacing({'options':args.beyondmenu_options_delay}).draw('options')
    requested=getattr(args,'beyondmenu_order_mode',None) or args.order_mode
    modes=MODES if requested=='both' else (requested,)
    if any(mode not in MODES for mode in modes):raise ValueError('BeyondMenu requires pickup or delivery')
    def targets():
        result=parse_targets(args.restaurants)
        extra=getattr(args,'beyondmenu_discovery_state',None)
        if extra:
            known={t.key:t for t in result}
            for target in parse_targets(extra):
                if target.key in known:
                    if known[target.key].city.casefold()!=target.city.casefold():raise ValueError('Conflicting BeyondMenu target city')
                else:result.append(target);known[target.key]=target
        if not result:raise ValueError('No saved BeyondMenu restaurant URLs found')
        return result
    metrics_cache={}
    def _stat_sig(p):
        try:
            s=p.stat()
            return (s.st_ino,s.st_mtime_ns,s.st_size)
        except OSError:
            return None
    def _cached_metrics(target,mode):
        path=batch_path(args.output_dir,target,mode)
        raw_dir=path.with_name(path.stem+'-raw')
        sig=(_stat_sig(path),_stat_sig(checkpoint_path(path)),_stat_sig(history_path(path)),
             _stat_sig(Path(str(path)+'.attempts.json')),_stat_sig(raw_dir))
        key=(target.key,mode,str(path))
        now_m=time.monotonic()
        entry=metrics_cache.get(key)
        if entry is not None and entry[0]==sig and (now_m-entry[1])<60.0:
            return path,entry[2]
        metrics=harvest_metrics(path,target,mode=mode,max_age_hours=args.beyondmenu_max_age_hours)
        metrics_cache[key]=(sig,now_m,metrics)
        return path,metrics
    def complete(targets):
        return {(t.key,m) for t in targets for m in modes if _cached_metrics(t,m)[1]['artifact_complete']}
    def recent(targets,cooldown):
        cutoff=time.time()-cooldown.total_seconds()
        return {t.key for t in targets if any(p.exists() and p.stat().st_mtime>=cutoff for m in MODES
            for output in [batch_path(args.output_dir,t,m)] for p in [output,checkpoint_path(output),Path(str(output)+'.attempts.json')])}
    def blocked(targets):
        result={}
        for target in targets:
            for mode in modes:
                path,metrics=_cached_metrics(target,mode)
                if metrics['artifact_complete']:continue
                if metrics['checkpoint_error']:result[(target.key,mode)]={'reason':metrics['checkpoint_error'],'artifact':str(path)}
                elif not args.clear_blocked_work:
                    report=attempt_report(path,target,mode=mode);kind=report.get('diagnostic',{}).get('kind')
                    if report.get('status')=='failed' and kind in TARGET_FAILURES:result[(target.key,mode)]={'reason':kind,'attempts_report':str(path)+'.attempts.json'}
        return result
    return HarvestProvider('beyondmenu',modes,targets,complete,recent,lambda t,m:batch_path(args.output_dir,t,m),
        lambda profile,t,mode,mean,state:launch_worker(profile_id=profile,target=t,mode=mode,mean_per_section=mean,args=args,state=state),blocked)


def parser():
    import orchestrate_doordash_harvests as dd
    p=dd.parser();p.description=__doc__
    p.set_defaults(restaurants=DEFAULT_TARGETS,output_dir=DEFAULT_OUTPUT_DIR,state=DEFAULT_STATE,log_dir=DEFAULT_LOG_DIR,order_mode='pickup')
    p.add_argument('--beyondmenu-discovery-state',type=Path,help='additional saved discovery JSONL to merge with the target cohort')
    p.add_argument('--beyondmenu-max-age-hours',type=float,default=DEFAULT_MAX_AGE_HOURS)
    p.add_argument('--beyondmenu-max-option-items',type=int,default=0)
    p.add_argument('--beyondmenu-options-delay',nargs=2,type=float,default=OPTIONS_REQUEST_DELAY,metavar=('MIN','MAX'),help='seconds between option requests')
    p.add_argument('--beyondmenu-delivery-address')
    p.add_argument('--target-json',help=argparse.SUPPRESS)
    for action in p._actions:
        if action.dest=='pacing':action.help=argparse.SUPPRESS
        if action.dest=='order_mode':action.help='BeyondMenu fulfillment mode (default: pickup)'
        if action.dest=='profile_id':action.help='profile from the shared pool; repeat to restrict scheduler choices'
    return p


def scheduler(args):return run_dispatch(args,[provider_adapter(args)])


def main():
    args=parser().parse_args()
    if args._worker:return worker(args)
    return scheduler(args)


if __name__=='__main__':raise SystemExit(main())
