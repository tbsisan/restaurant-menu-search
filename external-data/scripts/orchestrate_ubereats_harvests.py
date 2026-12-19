#!/usr/bin/env python3
"""Uber Eats adapter for the shared proxy/profile/concurrency harvest fleet."""
from __future__ import annotations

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

from menu_harvest_orchestrator_core import HarvestProvider,browser_worker_receipt,close_current_tab_only,iso,run_dispatch,sampling_cli_flags,worker_is_unproductive,worker_profile_id
from harvest_location import location_flags
from resolve_proxy_env import load_export_file,resolve_profile
from scrape_network_policy import require_resolved_route
from ubereats_capture import store_id_from_url
from ubereats_harvest_state import harvest_metrics,install_interrupt_handler
from menu_capture_storage import atomic_json

ROOT=Path(__file__).resolve().parents[2]
SCRAPER=ROOT/'external-data/scripts/scrape_ubereats_menu.py'
DEFAULT_SOURCES_ROOT=ROOT/'external-data/menu-scraping'
DEFAULT_OUTPUT_DIR=DEFAULT_SOURCES_ROOT
DEFAULT_STATE=ROOT/'external-data/raw-untracked/ubereats-orchestrator-state.local.json'
DEFAULT_LOG_DIR=ROOT/'external-data/raw-untracked/ubereats-orchestrator-logs'


@dataclass(frozen=True)
class UberEatsTarget:
    name:str
    city:str
    slug:str
    ordering_url:str
    latitude:float
    longitude:float
    timezone:str='America/Detroit'

    @property
    def key(self):return store_id_from_url(self.ordering_url)


def load_targets(root):
    result=[];ids=set();slugs=set()
    for path in sorted(Path(root).glob('*/sources.json')):
        data=json.loads(path.read_text())
        if not isinstance(data,dict) or not isinstance(data.get('platforms'),dict):continue
        platforms=data['platforms'];platform=platforms.get('ubereats') or {}
        if not isinstance(platform,dict):raise ValueError('Invalid Uber Eats source record: '+str(path))
        url=platform.get('url')
        if not url:continue
        if not isinstance(url,str) or urlsplit(url).scheme!='https':raise ValueError('Invalid Uber Eats URL: '+str(path))
        store_id=store_id_from_url(url)
        r=data.get('restaurant') or {};slug=r.get('slug') or path.parent.name
        if not isinstance(slug,str) or not re.fullmatch(r'[A-Za-z0-9_-]+',slug):raise ValueError('Invalid restaurant slug')
        lat,lon=r.get('latitude'),r.get('longitude')
        if any(type(x) not in (float,int) or not math.isfinite(x) for x in (lat,lon)) or not -90<=lat<=90 or not -180<=lon<=180:
            raise ValueError('Missing/invalid restaurant coordinates: '+str(path))
        if not r.get('name'):raise ValueError('Missing restaurant name: '+str(path))
        if store_id in ids or slug in slugs:raise ValueError('Duplicate Uber Eats source/output slug: '+str(path))
        ids.add(store_id);slugs.add(slug)
        result.append(UberEatsTarget(r['name'],r.get('city',''),slug,url,lat,lon,r.get('timezone','America/Detroit')))
    if not result:raise ValueError('No Uber Eats targets in '+str(root))
    return result


def modes(value):return ('delivery','pickup') if value=='both' else (value,)


def batch_path(root,target,mode='delivery'):
    return Path(root)/target.slug/'menus'/mode/'ubereats-harvest-state.json'


def worker(args):
    target=UberEatsTarget(**json.loads(args.target_json));profile=worker_profile_id(args.profile_id)
    mode=args.mode;run_id=uuid.uuid4().hex;state_path=batch_path(args.output,target,mode)
    before=harvest_metrics(state_path,target,mode);exit_code=1;route_validated=False
    try:
        resolved=resolve_profile(json.loads(Path(args.pool).read_text()),json.loads(Path(args.profile_map).read_text()),profile,load_export_file(Path(args.secrets)))
        require_resolved_route(resolved,'Uber Eats worker');route_validated=True
        env=os.environ.copy();env.update(resolved)
        env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in resolved.items() if k.startswith('CAMOFOX_')})
        base=Path(args.output)/target.slug/'menus'
        command=[sys.executable,str(SCRAPER),target.ordering_url,str(base/'ubereats-jsonld.json'),str(base/'ubereats-ratings.json'),
                 '--menu-output',str(base/'ubereats-menu.json'),'--order-mode',mode,'--user',profile,
                 *location_flags(env, 'ubereats', target),
                 '--evidence-dir',str(base/'ubereats-evidence'),
                 '--max-option-items',str(args.ubereats_max_option_items),'--pacing',args.pacing,'--run-id',run_id]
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
        after=harvest_metrics(state_path,target,mode);run=after['last_run'];current=run.get('run_id')==run_id
        metrics={'successful_before':before['successful'],'successful_after':after['successful'],
                 'new_successful':run.get('new_successful',0) if current else 0,
                 'active_batch_items':after['active_batch_items'],'active_batch_pending':after['active_batch_pending'],
                 'artifact_complete':after['artifact_complete'] if current else False,
                 'menu_complete':bool(run.get('menu_complete')) if current else False,'current_run_reported':current}
        unproductive=not current or not metrics['menu_complete'] or worker_is_unproductive(exit_code,metrics)
        if current and isinstance(run.get('ordering_availability'), dict):
            metrics['ordering_availability'] = dict(run['ordering_availability'])
            if exit_code == 2 and run.get('status') == 'ordering_unavailable':
                metrics['ordering_availability']['status'] = 'ordering_unavailable'
                unproductive = False
        if current and run.get('initial_tab_retry'):
            metrics['initial_tab_retry'] = run['initial_tab_retry']
        try:
            if route_validated:close_current_tab_only(profile)
        except (requests.RequestException,RuntimeError):pass
        done=Path(args.done_file)
        atomic_json(done,browser_worker_receipt(exit_code,metrics,unproductive))


def launch_worker(*,profile_id,target,mean_per_section,args,state,mode='delivery'):
    job_id=uuid.uuid4().hex[:12];args.log_dir.mkdir(parents=True,exist_ok=True)
    log=args.log_dir/f"{iso().replace(':','')}-{job_id}.log";done=args.log_dir/(job_id+'.done.json')
    command=[sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,
             '--target-json',json.dumps(target.__dict__),'--mode',mode,*sampling_cli_flags(state,args,mean_per_section),
             '--output',str(args.output_dir),'--done-file',str(done),'--pool',str(args.pool),'--profile-map',str(args.profile_map),
             '--secrets',str(args.secrets),'--pacing',args.pacing,'--ubereats-max-option-items',str(args.ubereats_max_option_items)]
    with log.open('w') as handle:process=subprocess.Popen(command,stdout=handle,stderr=subprocess.STDOUT,start_new_session=True)
    job={'job_id':job_id,'pid':process.pid,'profile_id':profile_id,'target_key':target.key,'target_name':target.name,
         'city':target.city,'mode':mode,'mean_per_section':mean_per_section,'configured_mean_per_section':args.mean_per_section,
         'mean_per_section_jitter':args.mean_per_section_jitter,'started_at':iso(),'output':str(batch_path(args.output_dir,target,mode)),
         'log':str(log),'done_file':str(done),'status':'running'}
    state['jobs'][job_id]=job;return job


def provider_adapter(args):
    requested=modes(args.order_mode)
    def recent(targets,cooldown):
        return {t.key for t in targets for mode in ('delivery','pickup')
                if (p:=batch_path(args.output_dir,t,mode)).exists() and p.stat().st_mtime>=time.time()-cooldown.total_seconds()}
    return HarvestProvider(name='ubereats',modes=requested,load_targets=lambda:load_targets(args.ubereats_sources_root),
        completed=lambda targets:{(t.key,m) for t in targets for m in requested if harvest_metrics(batch_path(args.output_dir,t,m),t,m)['artifact_complete']},
        recent=recent,output_path=lambda t,m:batch_path(args.output_dir,t,m),
        launch=lambda profile,t,m,mean,state:launch_worker(profile_id=profile,target=t,mode=m,mean_per_section=mean,args=args,state=state))


def parser():
    import orchestrate_doordash_harvests as dd
    p=dd.parser();p.description=__doc__
    p.set_defaults(output_dir=DEFAULT_OUTPUT_DIR,state=DEFAULT_STATE,log_dir=DEFAULT_LOG_DIR,order_mode='both')
    p.add_argument('--ubereats-sources-root',type=Path,default=DEFAULT_SOURCES_ROOT)
    p.add_argument('--ubereats-max-option-items',type=int,default=0)
    p.add_argument('--target-json',help=argparse.SUPPRESS)
    for action in p._actions:
        if action.dest=='pacing':action.choices=('human','fast')
    return p


def scheduler(args):return run_dispatch(args,[provider_adapter(args)])


def main():
    args=parser().parse_args()
    install_interrupt_handler()
    if args.ubereats_max_option_items<0:raise SystemExit('--ubereats-max-option-items cannot be negative')
    if args.pacing=='human-breaks':raise SystemExit('Uber Eats supports --pacing human or fast')
    if args._worker:
        for key in ('profile_id','target_json','output','done_file','mode'):
            if not getattr(args,key):raise SystemExit('internal worker missing '+key)
        if getattr(args,'mean_per_section',None) is None and getattr(args,'target_fraction',None) is None:
            raise SystemExit('internal worker missing mean_per_section|target_fraction')
        return worker(args)
    return scheduler(args)


if __name__=='__main__':raise SystemExit(main())
