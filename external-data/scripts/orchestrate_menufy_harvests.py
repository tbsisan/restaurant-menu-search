#!/usr/bin/env python3
"""Opt-in Menufy one-item worker adapter for the existing shared scheduler."""
from __future__ import annotations

import argparse
import copy
from dataclasses import dataclass,replace
from datetime import datetime,timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from urllib.parse import urlsplit
import uuid
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from menu_capture_control import Pacing
from menu_capture_storage import atomic_json,capture_lock,load_checkpoint,read_artifact,CaptureLockedError
from menu_harvest_orchestrator_core import HarvestProvider,iso,run_dispatch,worker_profile_id
from resolve_proxy_env import resolve_profile,load_export_file
from scrape_network_policy import require_resolved_route
from menufy_browser import identity_from_state
from menufy_contract import canonical_url,stable_id
from menufy_harvest_metrics import harvest_metrics,assess_attempt,failure_effect,instant
from menufy_lifecycle import validate_age,validate_policy

ROOT=Path(__file__).resolve().parents[2]
SCRAPER=Path(__file__).with_name('scrape_menufy_menu.py')
DEFAULT_TARGETS=ROOT/'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS=ROOT/'external-data/menu-scraping/menufy-target-supplements.json'
DEFAULT_OUTPUT_DIR=ROOT/'external-data/menu-scraping/menufy_spike'
DEFAULT_STATE=ROOT/'external-data/raw-untracked/menufy-orchestrator-state.local.json'
DEFAULT_LOG_DIR=ROOT/'external-data/raw-untracked/menufy-orchestrator-logs'
CLOSED=('permanently_closed','temporarily_closed','resolution_failed')
SUFFIXES=('.checkpoint.json','.attempts.json','.discovery-history.json')


def normalized(value):return ' '.join(value.split()).casefold()


def now():return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class MenufyTarget:
    name:str
    city:str
    ordering_url:str
    expected_location_id:str|None=None
    aliases:tuple=()
    provenance:tuple=()

    def __post_init__(self):
        if any(not isinstance(v,str) or not v.strip() for v in (self.name,self.city)):raise ValueError('Menufy target lacks name/city')
        object.__setattr__(self,'ordering_url',canonical_url(self.ordering_url))
        if self.expected_location_id is not None:stable_id(self.expected_location_id)
        object.__setattr__(self,'aliases',tuple(self.aliases));object.__setattr__(self,'provenance',tuple(self.provenance))

    @property
    def key(self):return self.ordering_url


def native_host(url):
    host=urlsplit(url).hostname or ''
    return host.endswith('.menufy.com') and host not in ('www.menufy.com','api.menufy.com')


def target_rows(path):
    path=Path(path);content=path.read_bytes();tagged=False
    if path.suffix=='.jsonl':rows=[json.loads(line) for line in content.decode().splitlines() if line.strip()]
    elif path.suffix=='.json':
        value=json.loads(content)
        if (not isinstance(value,dict) or type(value.get('schema_version')) is not int or value['schema_version']!=1
                or not isinstance(value.get('targets'),list)):raise ValueError('Expected schema1 Menufy targets')
        tagged=value.get('provider')=='menufy';rows=value['targets']
    else:
        rows=[]
        for line in content.decode().splitlines():
            if not line.startswith('|'):continue
            cells=[c.strip() for c in line.strip().strip('|').split('|')]
            if cells and cells[0].isdigit():cells=cells[1:]
            if len(cells)<3:continue
            for cell in cells[2:]:
                for url in re.findall(r'https://[^\s<>\[\]\(\)`]+',cell):
                    if native_host(url) or 'menufy' in cell.casefold():
                        rows.append({'name':cells[0],'city':cells[1],'menufy_url':url})
    if any(not isinstance(r,dict) for r in rows):raise ValueError('Invalid Menufy target record')
    return rows,hashlib.sha256(content).hexdigest(),tagged


def candidate_urls(row,tagged):
    explicit=tagged or row.get('provider')=='menufy' or row.get('platform')=='menufy'
    values=[]
    if row.get('menufy_url'):values.append(row['menufy_url'])
    others=[row[k] for k in ('ordering_url','pos_url') if row.get(k)]
    links=row.get('ordering_urls',[])
    if not isinstance(links,list):raise ValueError('Menufy ordering_urls must be a list')
    others+=links
    for url in others:
        if not isinstance(url,str):raise ValueError('Ordering URL must be text')
        if explicit or native_host(url) or row.get('pos')=='Menufy':values.append(url)
    return list(dict.fromkeys(values))


def verify_identity_evidence(target,reference):
    soup=BeautifulSoup(read_artifact(reference).decode(),'html.parser')
    nodes=soup.select('settings-context,cart-context')
    if len(nodes)!=2 or any(n.get('host')!='api.menufy.com' or n.get('protocol')!='https' for n in nodes):
        raise ValueError('Saved storefront does not establish Menufy identity')
    restaurants=[]
    for node in soup.select('script[type="application/ld+json"]'):
        try:
            value=json.loads(node.get_text())
            if isinstance(value,dict) and value.get('@type')=='Restaurant':restaurants.append(value)
        except ValueError:continue
    if len(restaurants)!=1:raise ValueError('Saved storefront identity is ambiguous')
    identity=identity_from_state({'url':target.ordering_url,'location_ids':[n.get('location-id') for n in nodes],
        'jsonld':restaurants[0],'challenge':False},expected_location_id=target.expected_location_id)
    if normalized(identity['city'])!=normalized(target.city):raise ValueError('Conflicting Menufy city')
    return identity['location_id']


def discover_targets(paths):
    sources=[(Path(p),*target_rows(p)) for p in dict.fromkeys(paths) if p is not None]
    closed_names={(normalized(r['name']),normalized(r['city'])) for _,rows,_,_ in sources for r in rows
                  if r.get('result') in CLOSED and isinstance(r.get('name'),str) and isinstance(r.get('city'),str)}
    closed_urls={canonical_url(u) for _,rows,_,tagged in sources for r in rows if r.get('result') in CLOSED for u in candidate_urls(r,tagged)}
    targets={};ids={}
    for path,rows,checksum,tagged in sources:
        for number,row in enumerate(rows,1):
            if row.get('result') in CLOSED:continue
            for url in candidate_urls(row,tagged):
                target=MenufyTarget(row.get('name'),row.get('city'),url,row.get('expected_location_id'))
                if target.ordering_url in closed_urls or (normalized(target.name),normalized(target.city)) in closed_names:continue
                evidence=row.get('identity_evidence')
                if evidence:target=replace(target,expected_location_id=verify_identity_evidence(target,evidence))
                provenance={'path':str(path),'sha256':checksum,'record':number,'recorded_url':url,
                            'record_id':row.get('osm_id') or row.get('external_source_id')}
                if evidence:provenance['identity_evidence']=evidence
                prior=targets.get(target.key)
                if prior:
                    if (normalized(prior.city)!=normalized(target.city) or prior.expected_location_id and target.expected_location_id
                            and prior.expected_location_id!=target.expected_location_id):raise ValueError('Conflicting Menufy store identity')
                    target=replace(prior,expected_location_id=prior.expected_location_id or target.expected_location_id,
                        aliases=tuple(dict.fromkeys((*prior.aliases,target.name))) if target.name!=prior.name else prior.aliases,
                        provenance=(*prior.provenance,provenance))
                else:target=replace(target,provenance=(provenance,))
                if target.expected_location_id:
                    prior_url=ids.setdefault(target.expected_location_id,target.ordering_url)
                    if prior_url!=target.ordering_url:raise ValueError('Multiple storefront URLs for one Menufy location; reconcile explicitly')
                targets[target.key]=target
    return list(targets.values())


def batch_path(root,target,mode='pickup'):
    if mode!='pickup':raise ValueError('Menufy supports pickup only')
    root=Path(root)/mode;canonical=root/(hashlib.sha256(target.ordering_url.encode()).hexdigest()+'.json')
    candidates={canonical} if any(Path(str(canonical)+s).exists() for s in ('',*SUFFIXES)) else set()
    for path in root.glob('*.json'):
        output=path
        for suffix in SUFFIXES:
            if str(path).endswith(suffix):output=Path(str(path).removesuffix(suffix));break
        try:
            value=load_checkpoint(path)
            ident=value.get('scope') if str(path).endswith('.discovery-history.json') else value
            if (isinstance(ident,dict) and ident.get('provider',ident.get('platform'))=='menufy'
                    and ident.get('order_mode')==mode and canonical_url(ident.get('source_url'))==target.ordering_url):candidates.add(output)
        except (OSError,ValueError,TypeError,AttributeError):pass
    if len(candidates)>1:raise ValueError('Multiple Menufy outputs; reconcile streams before dispatch')
    return next(iter(candidates),canonical)


def add_options(p,*,mixed=False):
    p.add_argument('--menufy-discovery-state',type=Path,default=DEFAULT_TARGETS if mixed else None)
    p.add_argument('--menufy-supplements',type=Path,default=DEFAULT_SUPPLEMENTS)
    p.add_argument('--menufy-cohort-only',action='store_true')
    p.add_argument('--menufy-item-id');p.add_argument('--menufy-section-id');p.add_argument('--menufy-pickup-at')
    p.add_argument('--menufy-item-ids',nargs='+')
    p.add_argument('--menufy-max-option-items',type=int,default=0)
    p.add_argument('--menufy-max-age-hours',type=float,default=24.)
    p.add_argument('--menufy-mean-per-category',type=float);p.add_argument('--menufy-per-category',type=int)
    p.add_argument('--menufy-sample-seed',type=int)
    p.add_argument('--menufy-server',default='http://localhost:9377')
    p.add_argument('--menufy-request-delay',type=float,nargs=2,default=(4.,7.))
    p.add_argument('--menufy-retry-delay',type=float,nargs=2,default=(4.,7.))
    p.add_argument('--menufy-max-request-attempts',type=int,default=2)
    p.add_argument('--menufy-latitude',type=float,default=42.22);p.add_argument('--menufy-longitude',type=float,default=-83.27)
    p.add_argument('--menufy-timezone',default='America/Detroit')


def validate_settings(args):
    if args.run and not args.status and not args.once:raise ValueError('Menufy development dispatch requires --once')
    if args.menufy_section_id and not args.menufy_item_id:raise ValueError('Menufy category requires item ID')
    for value in (args.menufy_item_id,args.menufy_section_id):
        if value is not None:stable_id(value)
    for value in args.menufy_item_ids or []:stable_id(value)
    validate_age(args.menufy_max_age_hours)
    validate_policy(args.menufy_mean_per_category,args.menufy_per_category,args.menufy_sample_seed)
    if type(args.menufy_max_option_items) is not int or args.menufy_max_option_items<0:raise ValueError('Invalid Menufy detail limit')
    if type(args.menufy_max_request_attempts) is not int or args.menufy_max_request_attempts<1:raise ValueError('Request attempts must be positive')
    Pacing({'request':args.menufy_request_delay}).draw('request');Pacing({'retry':args.menufy_retry_delay}).draw('retry')
    for v,limit in ((args.menufy_latitude,90),(args.menufy_longitude,180)):
        if not math.isfinite(v) or not -limit<=v<=limit:raise ValueError('Invalid Menufy location')
    ZoneInfo(args.menufy_timezone)
    if args.menufy_pickup_at and args.menufy_pickup_at!='asap':instant(args.menufy_pickup_at)


def record_worker_failure(output,target,run_id,started,kind):
    try:
        with capture_lock(str(output)+'.lock'):
            report=load_checkpoint(str(output)+'.attempts.json')
            if report is None:
                mirror=(load_checkpoint(str(output)+'.checkpoint.json') or {}).get('last_attempt')
                if isinstance(mirror,dict) and mirror.get('run_id')==run_id:report=copy.deepcopy(mirror)
            if report and report.get('run_id')!=run_id and instant(report['started_at'])>=instant(started):return 'newer_attempt_owns_output'
            if report and (report.get('platform')!='menufy' or report.get('source_url')!=target.ordering_url):raise ValueError('Foreign attempt')
            report=report if report and report.get('run_id')==run_id else {}
            report.update(schema_version=1,platform='menufy',source_url=target.ordering_url,order_mode='pickup',run_id=run_id,
                started_at=report.get('started_at',started),finished_at=now(),complete=False,status='interrupted' if kind=='interrupted' else 'failed',
                diagnostic={'kind':kind,'phase':'fleet_worker'})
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


def worker(args):
    target=MenufyTarget(**json.loads(args.target_json));profile=worker_profile_id(args.profile_id)
    output=Path(args.output);run_id=args.run_id or uuid.uuid4().hex;started=now()
    before=harvest_metrics(output,target,max_age_hours=args.menufy_max_age_hours);code=1;kind=write_error=None
    try:
        validate_settings(args)
        if args.mode!='pickup':code,kind=2,'unsupported_order_mode'
        elif before['state']=='damaged':code,kind=3,'evidence_invalid'
        else:
            try:
                values=resolve_profile(json.loads(Path(args.pool).read_text()),json.loads(Path(args.profile_map).read_text()),profile,load_export_file(Path(args.secrets)))
                require_resolved_route(values,'Menufy worker')
                if values.get('CAMOUFOX_PROXY_KIND',values.get('CAMOFOX_PROXY_KIND')) not in ('static','datacenter'):raise ValueError('Datacenter route required')
            except (OSError,ValueError,KeyError,TypeError,RuntimeError):code,kind=5,'route_configuration_error'
            else:
                env={k:v for k,v in os.environ.items() if not k.startswith(('CAMOUFOX_PROXY_','CAMOFOX_PROXY_')) and k not in ('CAMOUFOX_USER_ID','CAMOFOX_USER_ID')}
                env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in values.items()})
                command=[sys.executable,str(SCRAPER),target.ordering_url,str(output),'--user',profile,'--run-id',run_id,'--order-mode','pickup']
                command+=['--detail-limit',str(args.menufy_max_option_items),'--max-age-hours',str(args.menufy_max_age_hours),'--server',args.menufy_server]
                if args.menufy_item_ids:command+=['--item-ids',*args.menufy_item_ids]
                for option in ('mean-per-category','per-category','sample-seed'):
                    if (v:=getattr(args,'menufy_'+option.replace('-','_'))) is not None:command+=['--'+option,str(v)]
                if target.expected_location_id:command+=['--expected-location-id',target.expected_location_id]
                for option in ('item-id','section-id','pickup-at'):
                    if (v:=getattr(args,'menufy_'+option.replace('-','_'))):command+=['--'+option,v]
                for option in ('max-request-attempts','latitude','longitude','timezone'):
                    command+=['--'+option,str(getattr(args,'menufy_'+option.replace('-','_')))]
                for option in ('request-delay','retry-delay'):command+=['--'+option,*map(str,getattr(args,'menufy_'+option.replace('-','_')))]
                code=run_scraper(command,env=env)
                check=assess_attempt(output,target,run_id,code,max_age_hours=args.menufy_max_age_hours);report=check['latest_attempt'] or {}
                if code==0 and not check['accepted']:code,kind=2,'evidence_invalid' if check['state']=='damaged' else 'current_run_not_verified'
                elif code!=0 and (report.get('run_id')!=run_id or report.get('status')=='running'):
                    kind='interrupted' if code in (130,-2,-15) else 'worker_process_failed'
    except KeyboardInterrupt:code,kind=130,'interrupted'
    except OSError:code,kind=3,'worker_process_failed'
    except (ValueError,RuntimeError):code,kind=2,'worker_configuration_error'
    finally:
        if kind:write_error='evidence_invalid' if before['state']=='damaged' else record_worker_failure(output,target,run_id,started,kind)
        check=assess_attempt(output,target,run_id,code,max_age_hours=args.menufy_max_age_hours)
        if kind:
            effect=failure_effect(kind)
            check.update(accepted=False,failure_kind=kind,failure_effect=effect,unproductive=False,profile_health_effect='neutral',
                         target_failure={'reason':kind} if effect=='target' else None)
        check.update(successful_before=before['successful'],successful_after=check['successful'])
        atomic_json(args.done_file,{'finished_at':now(),'exit_code':code,'metrics':check,'unproductive':check['unproductive'],
            'target_failure':check['target_failure'],'attempt_report_write_error':write_error})
    return code


def launch_worker(*,profile_id,target,mode,mean_per_section,args,state):
    if mode!='pickup':raise ValueError('Menufy supports pickup only')
    output=batch_path(args.output_dir,target);run_id=uuid.uuid4().hex;job_id=run_id[:12]
    args.log_dir.mkdir(parents=True,exist_ok=True);log=args.log_dir/(job_id+'.log');done=args.log_dir/(job_id+'.done.json')
    command=[sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,'--target-json',json.dumps(target.__dict__),
        '--output',str(output),'--done-file',str(done),'--mode',mode,'--run-id',run_id,
        '--pool',str(args.pool),'--profile-map',str(args.profile_map),'--secrets',str(args.secrets)]
    command+=['--menufy-max-option-items',str(args.menufy_max_option_items),'--menufy-max-age-hours',str(args.menufy_max_age_hours),
        '--menufy-server',args.menufy_server]
    if args.menufy_item_ids:command+=['--menufy-item-ids',*args.menufy_item_ids]
    mean=args.menufy_mean_per_category
    if mean is None and args.menufy_per_category is None and not args.menufy_item_id and not args.menufy_item_ids:mean=mean_per_section
    for option,value in [('mean-per-category',mean),('per-category',args.menufy_per_category),('sample-seed',args.menufy_sample_seed)]:
        if value is not None:command+=['--menufy-'+option,str(value)]
    for option in ('item-id','section-id','pickup-at'):
        if (v:=getattr(args,'menufy_'+option.replace('-','_'))):command+=['--menufy-'+option,v]
    for option in ('max-request-attempts','latitude','longitude','timezone'):command+=['--menufy-'+option,str(getattr(args,'menufy_'+option.replace('-','_')))]
    for option in ('request-delay','retry-delay'):command+=['--menufy-'+option,*map(str,getattr(args,'menufy_'+option.replace('-','_')))]
    with log.open('w') as handle:process=subprocess.Popen(command,stdout=handle,stderr=subprocess.STDOUT,start_new_session=True)
    job={'job_id':job_id,'run_id':run_id,'pid':process.pid,'profile_id':profile_id,'target_key':target.key,'target_name':target.name,
         'city':target.city,'mode':mode,'worker_scope':'persistent_batch','sampling_applied':mean is not None or args.menufy_per_category is not None,'mean_per_section':mean_per_section,
         'started_at':iso(),'output':str(output),'log':str(log),'done_file':str(done),'status':'running'}
    state['jobs'][job_id]=job;return job


def provider_adapter(args):
    validate_settings(args)
    def targets():
        paths=[args.restaurants] if args.menufy_cohort_only else [args.restaurants,args.menufy_discovery_state,args.menufy_supplements]
        values=discover_targets(paths)
        if not values:raise ValueError('No saved direct Menufy URLs; provider mentions alone are not runnable')
        return values
    def metrics(target):
        try:return harvest_metrics(batch_path(args.output_dir,target),target,max_age_hours=args.menufy_max_age_hours)
        except ValueError:return {'state':'damaged','latest_attempt':None,'failure_kind':'output_lookup_ambiguous','failure_effect':'target'}
    def recent(values,cooldown):
        now=datetime.now(timezone.utc)
        return {t.key for t in values if (r:=metrics(t)['latest_attempt']) and now-cooldown<=instant(r['started_at'])<=now}
    def blocked(values):
        return {(t.key,'pickup'):{'reason':m['failure_kind']} for t in values if (m:=metrics(t))['state']=='damaged'
                or not args.clear_blocked_work and m['failure_effect']=='target'}
    return HarvestProvider('menufy',('pickup',),targets,lambda values:{(t.key,'pickup') for t in values if (m:=metrics(t))['runtime_verified'] and m['menu_complete']},recent,
        lambda target,mode:batch_path(args.output_dir,target,mode),
        lambda profile,target,mode,mean,state:launch_worker(profile_id=profile,target=target,mode=mode,mean_per_section=mean,args=args,state=state),blocked)


def parser():
    import orchestrate_doordash_harvests as dd
    p=dd.parser();p.description=__doc__
    p.set_defaults(restaurants=DEFAULT_TARGETS,output_dir=DEFAULT_OUTPUT_DIR,state=DEFAULT_STATE,log_dir=DEFAULT_LOG_DIR,order_mode='pickup')
    add_options(p);p.add_argument('--target-json',help=argparse.SUPPRESS);p.add_argument('--run-id',help=argparse.SUPPRESS)
    return p


def main():
    def interrupted(*_):raise KeyboardInterrupt
    signal.signal(signal.SIGTERM,interrupted);args=parser().parse_args()
    if args._worker:
        if not all(getattr(args,k) for k in ('target_json','output','done_file','profile_id')):raise SystemExit('Internal Menufy worker missing arguments')
        return worker(args)
    if args.order_mode!='pickup':raise ValueError('Menufy supports pickup only')
    return run_dispatch(args,[provider_adapter(args)])


if __name__=='__main__':raise SystemExit(main())
