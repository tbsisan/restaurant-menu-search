#!/usr/bin/env python3
"""Grubhub delivery/pickup adapter for shared, resumable menu-harvest dispatch."""
from __future__ import annotations

from scrape_network_policy import require_resolved_route

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import requests

from grubhub_harvest_batch import canonical_items
from grubhub_observation_history import read_discovery
from grubhub_options import complete_capture, read_checkpoint
from menu_capture_storage import atomic_json, load_checkpoint, validate_object
from grubhub_order_mode import output_directory
from menu_harvest_orchestrator_core import (
    browser_worker_receipt,
    HarvestProvider,close_current_tab_only,default_state,iso,run_dispatch,
    sampling_cli_flags,validate_dispatch_args,worker_is_unproductive,worker_profile_id,
)
from harvest_location import location_flags
from resolve_proxy_env import load_export_file,resolve_profile

ROOT=Path(__file__).resolve().parents[2]
SCRAPER=ROOT/'.agents/skills/grubhub-menu-scraper-v2/scripts/scrape_grubhub_menu.py'
DEFAULT_SOURCES_ROOT=ROOT/'external-data/menu-scraping'
DEFAULT_OUTPUT_DIR=DEFAULT_SOURCES_ROOT
DEFAULT_STATE=ROOT/'external-data/raw-untracked/grubhub-orchestrator-state.local.json'
DEFAULT_LOG_DIR=ROOT/'external-data/raw-untracked/grubhub-orchestrator-logs'
DEFAULT_MODE='delivery'


def available_modes(mode):
    return ('delivery','pickup') if mode=='both' else (mode,)


@dataclass(frozen=True)
class GrubhubTarget:
    name: str
    city: str
    slug: str
    ordering_url: str
    latitude: float
    longitude: float
    address: str=''
    timezone: str='America/Detroit'

    @property
    def key(self):
        return urlsplit(self.ordering_url).path.rstrip('/').split('/')[-1]


def load_targets(root):
    targets=[];seen=set();slugs=set()
    for path in sorted(Path(root).glob('*/sources.json')):
        data=json.loads(path.read_text())
        if not isinstance(data,dict) or not isinstance(data.get('platforms'),dict):continue
        platform=data['platforms'].get('grubhub') or {}
        if not isinstance(platform,dict):raise ValueError(f'Invalid Grubhub source record in {path}')
        if not platform.get('url'):continue
        restaurant=data.get('restaurant') or {};url=platform['url'].strip();parts=urlsplit(url)
        if parts.hostname not in ('www.grubhub.com','grubhub.com') or parts.scheme!='https' or not re.fullmatch(r'/restaurant/[^/]+/\d+/?',parts.path):
            raise ValueError(f'Invalid Grubhub restaurant URL in {path}')
        slug=restaurant.get('slug') or path.parent.name
        if not re.fullmatch(r'[A-Za-z0-9_-]+',slug):raise ValueError(f'Invalid restaurant slug in {path}')
        lat,lon=restaurant.get('latitude'),restaurant.get('longitude')
        if any(type(x) not in (float,int) or not math.isfinite(x) for x in (lat,lon)) or not -90<=lat<=90 or not -180<=lon<=180:
            raise ValueError(f'Missing/invalid restaurant coordinates in {path}')
        if not restaurant.get('name'):raise ValueError(f'Missing restaurant name in {path}')
        target=GrubhubTarget(restaurant['name'],restaurant.get('city',''),slug,url,lat,lon,restaurant.get('address',''),restaurant.get('timezone','America/Detroit'))
        if target.key in seen or slug in slugs:raise ValueError(f'Duplicate Grubhub listing/output slug in {path}')
        seen.add(target.key);slugs.add(slug);targets.append(target)
    if not targets:raise ValueError(f'No Grubhub targets in {root}/*/sources.json')
    return targets


def batch_path(output_dir,target,mode='delivery'):
    return output_directory(Path(output_dir)/target.slug,mode)/'menus/raw/grubhub-harvest-state.json'


def harvest_metrics(path,target=None,mode='delivery'):
    result={'successful':0,'active_batch_items':0,'active_batch_pending':0,'artifact_complete':False,
            'last_run':{},'source_valid':False}
    path=Path(path)
    if not path.exists():return result
    try:
        data=load_checkpoint(path,schema_version=1,fields={'source_url':str,'order_mode':str})
        if data is None or data['order_mode']!=mode:return result
        if target and data.get('source_url')!=target.ordering_url:return result
        harvest=validate_object(data.get('harvest') or {})
        selection=validate_object(harvest.get('selection') or {})
        if 'last_run' in data:validate_object(data,fields={'last_run':dict})
        if 'complete' in data:validate_object(data,fields={'complete':bool})
        for key in ('successful','active_batch_items','active_batch_pending'):
            count=selection.get(key,0)
            if type(count) is not int or count<0:raise ValueError('Invalid progress count')
        result.update({k:selection.get(k,0) for k in ('successful','active_batch_items','active_batch_pending')})
        result.update(last_run=data.get('last_run') or {},source_valid=True)
        if data.get('complete'):
            discovery=read_discovery(data.get('accepted_discovery'),require_latest=True)
            validate_object(discovery,fields={'source_url':str,'order_mode':str,'complete':bool,'items':list})
            for item in discovery['items']:validate_object(item)
            if not discovery.get('complete') or discovery.get('source_url')!=data['source_url'] or discovery.get('order_mode')!=mode:return result
            entries=read_checkpoint(path.parent/'grubhub-options-checkpoint.json',data['source_url'])
            visible=canonical_items(data['source_url'],discovery['items'])
            result['artifact_complete']=bool(visible) and all(complete_capture(entries.get(k,{})) and entries[k].get('raw_artifact') and entries[k].get('method')=='menu_item_api' and (entries[k].get('request_context') or {}).get('locationMode','').casefold()==mode for k in visible)
    except (OSError,ValueError,KeyError,TypeError):
        result['artifact_complete']=False
    return result


def worker(args):
    target=GrubhubTarget(**json.loads(args.target_json))
    profile=worker_profile_id(args.profile_id);run_id=uuid.uuid4().hex
    output=Path(args.output);done=Path(args.done_file)
    mode=getattr(args,'mode',None) or (args.order_mode if args.order_mode in ('delivery','pickup') else DEFAULT_MODE)
    before=harvest_metrics(batch_path(output,target,mode),target,mode);exit_code=1
    route_validated = False
    try:
        resolved=resolve_profile(json.loads(Path(args.pool).read_text()),json.loads(Path(args.profile_map).read_text()),profile,load_export_file(Path(args.secrets)))
        require_resolved_route(resolved, 'Grubhub worker')
        route_validated = True
        env=os.environ.copy();env.update(resolved)
        env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in resolved.items() if k.startswith('CAMOFOX_')})
        command=[sys.executable,str(SCRAPER),'--url',target.ordering_url,
            '--restaurant-slug',target.slug,'--restaurant-name',target.name,
            '--address',target.address,*location_flags(env, 'grubhub', target),'--user',profile,'--order-mode',mode,
            '--output-dir',str(output/target.slug),
            '--pacing',args.pacing,'--run-id',run_id,'--max-option-items',str(args.grubhub_max_option_items)]
        if getattr(args,'target_fraction',None) is not None:
            command+=['--incremental-target-fraction',str(args.target_fraction)]
        else:
            command+=['--incremental-mean-per-section',str(args.mean_per_section)]
        if getattr(args,'max_per_section',None) is not None:
            command+=['--incremental-max-per-section',str(args.max_per_section)]
        if (getattr(args,'overlap_rate',0.0) or 0.0)>0:
            command+=['--incremental-overlap-rate',str(args.overlap_rate)]
        exit_code=subprocess.run(command,env=env,check=False).returncode
        return exit_code
    finally:
        after=harvest_metrics(batch_path(output,target,mode),target,mode);run=after['last_run']
        current=run.get('run_id')==run_id
        metrics={'successful_before':before['successful'],'successful_after':after['successful'],
            'new_successful':run.get('new_successful',0) if current else 0,
            'active_batch_items':after['active_batch_items'],'active_batch_pending':after['active_batch_pending'],
            'artifact_complete':after['artifact_complete'] if current else False,
            'menu_complete':bool(run.get('menu_complete')) if current else False,'current_run_reported':current}
        # An explicit delivery-only listing blocks this pickup job, without
        # pausing a healthy browser profile or blocking delivery at the store.
        delivery_only=(current and mode=='pickup' and exit_code==2 and run.get('status')=='delivery_only')
        unproductive=not delivery_only and (
            not current or not metrics['menu_complete'] or worker_is_unproductive(exit_code,metrics))
        try:
            if route_validated:close_current_tab_only(profile)
        except (requests.RequestException,RuntimeError):pass
        done.parent.mkdir(parents=True,exist_ok=True)
        receipt=browser_worker_receipt(exit_code,metrics,unproductive)
        if delivery_only:
            receipt['target_failure']={'reason':'delivery_only'}
        atomic_json(done,receipt)


def launch_worker(*,profile_id,target,mean_per_section,args,state,mode='delivery'):
    job_id=uuid.uuid4().hex[:12];args.log_dir.mkdir(parents=True,exist_ok=True)
    log=args.log_dir/f"{iso().replace(':','')}-{job_id}.log";done=args.log_dir/(job_id+'.done.json')
    command=[sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,
        '--target-json',json.dumps(target.__dict__),'--mode',mode,*sampling_cli_flags(state,args,mean_per_section),
        '--output',str(args.output_dir),'--done-file',str(done),'--pool',str(args.pool),
        '--profile-map',str(args.profile_map),'--secrets',str(args.secrets),'--pacing',args.pacing,
        '--grubhub-max-option-items',str(args.grubhub_max_option_items)]
    with log.open('w') as handle:process=subprocess.Popen(command,stdout=handle,stderr=subprocess.STDOUT,start_new_session=True)
    job={'job_id':job_id,'pid':process.pid,'profile_id':profile_id,'target_key':target.key,'target_name':target.name,
        'city':target.city,'mode':mode,'mean_per_section':mean_per_section,
        'configured_mean_per_section':args.mean_per_section,'mean_per_section_jitter':args.mean_per_section_jitter,
        'started_at':iso(),'output':str(batch_path(args.output_dir,target,mode)),'log':str(log),'done_file':str(done),'status':'running'}
    state['jobs'][job_id]=job;return job


def provider_adapter(args):
    modes=available_modes(args.order_mode)
    def recent(targets,cooldown):
        result=set()
        for t in targets:
            for mode in ('delivery','pickup'):
                state=batch_path(args.output_dir,t,mode)
                for p in (state,state.parent/'grubhub-options-checkpoint.json'):
                    if p.exists() and p.stat().st_mtime>=time.time()-cooldown.total_seconds():result.add(t.key)
        return result
    return HarvestProvider(name='grubhub',modes=modes,
        load_targets=lambda:load_targets(args.grubhub_sources_root),
        completed=lambda targets:{(t.key,mode) for t in targets for mode in modes if harvest_metrics(batch_path(args.output_dir,t,mode),t,mode)['artifact_complete']},
        recent=recent,
        output_path=lambda t,mode:batch_path(args.output_dir,t,mode),
        launch=lambda profile,t,mode,mean,state:launch_worker(profile_id=profile,target=t,mean_per_section=mean,args=args,state=state,mode=mode))


def parser():
    import orchestrate_doordash_harvests as dd
    p=dd.parser();p.description=__doc__
    p.set_defaults(output_dir=DEFAULT_OUTPUT_DIR,state=DEFAULT_STATE,log_dir=DEFAULT_LOG_DIR)
    p.add_argument('--grubhub-sources-root',type=Path,default=DEFAULT_SOURCES_ROOT)
    p.add_argument('--grubhub-max-option-items',type=int,default=0)
    p.add_argument('--target-json',help=argparse.SUPPRESS)
    for action in p._actions:
        if action.dest=='order_mode':
            action.choices=('delivery','pickup','both');action.default='delivery';action.help='Grubhub fulfillment mode (default: delivery)'
    return p


def scheduler(args):return run_dispatch(args,[provider_adapter(args)])


def main():
    args=parser().parse_args()
    if args.grubhub_max_option_items<0:raise SystemExit('--grubhub-max-option-items cannot be negative')
    if args.pacing=='human-breaks':raise SystemExit('Grubhub supports --pacing human or fast')
    if args._worker:
        for key in ('profile_id','target_json','output','done_file','mode'):
            if not getattr(args,key):raise SystemExit('internal worker missing '+key)
        if getattr(args,'mean_per_section',None) is None and getattr(args,'target_fraction',None) is None:
            raise SystemExit('internal worker missing mean_per_section|target_fraction')
        return worker(args)
    return scheduler(args)


if __name__=='__main__':raise SystemExit(main())
