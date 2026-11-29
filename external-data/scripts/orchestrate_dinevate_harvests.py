#!/usr/bin/env python3
"""Opt-in bulk Dinevate adapter for the shared menu fleet."""
import argparse,copy,json,os,re,signal,subprocess,sys,uuid
from dataclasses import dataclass,asdict
from datetime import datetime,timezone
from pathlib import Path
from dinevate_contract import *
from dinevate_data import parse_catalog
import dinevate_lifecycle as life
from menu_capture_storage import atomic_json,load_checkpoint
from menu_capture_control import Pacing
from menu_harvest_orchestrator_core import HarvestProvider,run_dispatch,worker_profile_id,iso
from resolve_proxy_env import resolve_profile,load_export_file
from scrape_network_policy import require_resolved_route
ROOT=Path(__file__).resolve().parents[2]
DEFAULT_TARGETS=ROOT/'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS=ROOT/'external-data/menu-scraping/dinevate-target-supplements.json'
DEFAULT_OUTPUT_DIR=ROOT/'external-data/menu-scraping/dinevate_spike'

@dataclass(frozen=True)
class DinevateTarget:
    name:str
    city:str
    ordering_url:str
    expected_restaurant_id:str|None=None
    provenance:tuple=()
    def __post_init__(self):
        object.__setattr__(self,'ordering_url',canonical_url(self.ordering_url))
        if self.expected_restaurant_id:object.__setattr__(self,'expected_restaurant_id',identifier(self.expected_restaurant_id))
        if self.expected_restaurant_id and self.expected_restaurant_id!=restaurant_id(self.ordering_url):raise DinevateError('target_identity_mismatch')
        object.__setattr__(self,'provenance',tuple(self.provenance))
        if not self.name or not self.city:raise DinevateError('invalid_target')
    @property
    def key(self):return self.ordering_url

def discover_targets(paths):
    targets={};rows=[];closed=set()
    for path in dict.fromkeys(p for p in paths if p and Path(p).exists()):
        p=Path(path);raw=p.read_bytes()
        if p.suffix=='.json':
            value=json.loads(raw)
            if value.get('schema_version')!=1 or not isinstance(value.get('targets'),list):raise DinevateError('invalid_targets_schema')
            entries=value['targets']
        elif p.suffix=='.jsonl':entries=[json.loads(l) for l in raw.decode().splitlines() if l.strip()]
        else:continue
        for n,row in enumerate(entries,1):
            if row.get('result') in ('permanently_closed','temporarily_closed','resolution_failed','maintenance'):closed.add((row.get('name'),row.get('city')))
            rows.append((row,{'path':str(p),'sha256':hashlib.sha256(raw).hexdigest(),'record':n}))
    aliases={}
    for row,proof in rows:
        for alias in row.get('verified_aliases',[]):
            dest=canonical_url(row['ordering_url']);source=canonical_url(alias)
            if not row.get('expected_restaurant_id') or restaurant_id(source)!=restaurant_id(dest) or restaurant_id(dest)!=row['expected_restaurant_id']:raise DinevateError('unbound_target_alias')
            if source in aliases and aliases[source]!=dest:raise DinevateError('conflicting_target_alias')
            aliases[source]=dest
    for row,proof in rows:
        if (row.get('name'),row.get('city')) in closed:continue
        links=[row.get(k) for k in ('ordering_url','dinevate_url','pos_url')]+[x.get('url') if isinstance(x,dict) else x for x in row.get('ordering_urls',[])]
        for link in filter(None,links):
            try:url=aliases.get(canonical_url(link),canonical_url(link))
            except (ValueError,DinevateError):continue
            labels=' '.join(map(str,row.get('providers',[])))+' '+str(row.get('provider',''))
            if not ('dinevate' in labels.lower() or row.get('source_verified') is True or __import__('urllib.parse',fromlist=['urlsplit']).urlsplit(url).hostname in ('seminolesubs.com','onlineorderforrestaurants.com','www.onlineorderforrestaurants.com')):continue
            t=DinevateTarget(row['name'],row['city'],url,row.get('expected_restaurant_id'),(proof,))
            if t.key in targets:
                old=targets[t.key]
                if old.expected_restaurant_id and t.expected_restaurant_id and old.expected_restaurant_id!=t.expected_restaurant_id:raise DinevateError('conflicting_target_identity')
                t=DinevateTarget(t.name,t.city,t.ordering_url,t.expected_restaurant_id or old.expected_restaurant_id,old.provenance+t.provenance)
            targets[t.key]=t
    return list(targets.values())

def batch_path(root,target,mode='pickup'):
    require_supported(mode);return Path(root)/mode/(digest(target.key)+'.json')
def failure_effect(kind):
    if kind in ('browser_transport_error','proxy_verification_error'):return 'profile'
    if kind in ('unsupported_source','source_data_rejected','source_auth_error','evidence_invalid'):return 'target'
    return 'neutral'

def harvest_metrics(output,target,*,max_age_hours=24,run_id=None,pickup_at=None):
    require_supported(pickup_at=pickup_at)
    m={'successful':0,'new_successful':0,'acquisition_ready':False,'runtime_verified':False,'accepted':False,'menu_complete':False,'batch_complete':False,'state':'missing','latest_attempt':None,'failure_kind':None,'failure_effect':'neutral','unproductive':False,'target_failure':None}
    try:
        attempt=load_checkpoint(str(output)+'.attempts.json');work=load_checkpoint(str(output)+'.checkpoint.json');cap=load_checkpoint(output)
        if attempt:
            if attempt.get('platform')!='dinevate' or attempt.get('source_url')!=target.ordering_url:raise DinevateError('attempt_identity_mismatch')
            m.update(latest_attempt=attempt,state=attempt['status'])
        if work and work.get('context'):
            c=work['context']
            if c['source_url']!=target.ordering_url or target.expected_restaurant_id and c['restaurant_id']!=target.expected_restaurant_id:raise DinevateError('target_identity_mismatch')
            if work.get('acquisition'):
                try:
                    acquired=life.acquisition(work['acquisition'],c,max_age_hours);m.update(acquisition_ready=True)
                except DinevateError as e:m['acquisition_rejection']=e.code
            if work.get('receipt'):
                try:
                    r=life.receipt(work['receipt'],c,max_age_hours);m.update(successful=len(r['supported_ids']),progress=life.progress(r['catalog']))
                except DinevateError as e:m['receipt_rejection']=e.code
        if cap:
            c=cap['context']
            if c['source_url']!=target.ordering_url or target.expected_restaurant_id and c['restaurant_id']!=target.expected_restaurant_id:raise DinevateError('target_identity_mismatch')
            try:
                r=life.validate_publication(cap,max_age_hours)
                current=attempt and attempt['run_id']==cap['run']['run_id'] and attempt['status'] in ('partial','complete') and (not run_id or run_id==attempt['run_id'])
                if current:
                    if life.read(attempt['capture'])!=cap:raise DinevateError('changed_publication')
                    m.update(runtime_verified=True,accepted=True,successful=len(r['supported_ids']),menu_complete=cap['complete'],batch_complete=cap['completion']['batch_complete'],new_successful=cap['new_successful'])
            except DinevateError as e:
                if e.code.startswith('expired'):m['state']='stale'
                elif e.code=='incompatible_interpretation_version':m['state']='incompatible'
                else:raise
        if attempt and attempt['status'] in ('failed','interrupted'):
            kind=attempt.get('diagnostic',{}).get('kind');m.update(failure_kind=kind,failure_effect=failure_effect(kind))
        if run_id and (not attempt or attempt['run_id']!=run_id):m.update(runtime_verified=False,accepted=False,menu_complete=False,batch_complete=False,failure_kind='missing_current_attempt')
    except (ValueError,OSError,TypeError,KeyError):m.update(state='damaged',failure_kind='evidence_invalid',failure_effect='target',accepted=False,runtime_verified=False)
    m['unproductive']=m['failure_effect']=='profile';m['profile_health_effect']='negative' if m['unproductive'] else 'neutral'
    if m['failure_effect']=='target':m['target_failure']={'reason':m['failure_kind']}
    return m

def add_options(p,*,mixed=False):
    p.add_argument('--dinevate-discovery-state',type=Path,default=DEFAULT_TARGETS if mixed else None);p.add_argument('--dinevate-supplements',type=Path,default=DEFAULT_SUPPLEMENTS);p.add_argument('--dinevate-cohort-only',action='store_true')
    p.add_argument('--dinevate-max-age-hours',type=float,default=24);p.add_argument('--dinevate-max-source-requests',type=int,default=8);p.add_argument('--dinevate-max-request-attempts',type=int,default=2)
    p.add_argument('--dinevate-pickup-at');p.add_argument('--dinevate-server',default='http://localhost:9377');p.add_argument('--dinevate-force-refresh',action='store_true')
    p.add_argument('--dinevate-request-delay',nargs=2,type=float,default=(1,2));p.add_argument('--dinevate-retry-delay',nargs=2,type=float,default=(3,6));p.add_argument('--dinevate-validation-control',type=Path)

def validate_settings(a):
    fresh(now(),a.dinevate_max_age_hours);require_supported(pickup_at=a.dinevate_pickup_at)
    if a.order_mode not in ('pickup','both'):raise DinevateError('unsupported_order_mode')
    if a.run and not a.status and not a.once:raise DinevateError('development_requires_once')
    if a.dinevate_max_request_attempts<1 or a.dinevate_max_source_requests<2:raise DinevateError('invalid_capture_limits')
    Pacing({'request':a.dinevate_request_delay,'retry':a.dinevate_retry_delay}).draw('request')

def record_failure(output,target,run_id,started,kind):
    from menu_capture_storage import capture_lock
    with capture_lock(str(output)+'.lock'):
        old=load_checkpoint(str(output)+'.attempts.json') or {}
        if old.get('run_id')==run_id and old.get('status') in ('failed','interrupted'):return
        r={'schema_version':1,'platform':'dinevate','source_url':target.ordering_url,'order_mode':'pickup','run_id':run_id,'started_at':started,'finished_at':now(),'status':'interrupted' if kind=='interrupted' else 'failed','complete':False,'diagnostic':{'kind':kind}}
        atomic_json(str(output)+'.attempts.json',r)

def worker(a):
    target=DinevateTarget(**json.loads(a.target_json));profile=worker_profile_id(a.profile_id);output=Path(a.output);rid=a.run_id;started=now();code=2;kind=None
    before=harvest_metrics(output,target,max_age_hours=a.dinevate_max_age_hours)
    try:
        values=resolve_profile(json.loads(a.pool.read_text()),json.loads(a.profile_map.read_text()),profile,load_export_file(a.secrets));require_resolved_route(values,'Dinevate worker')
        if values.get('CAMOFOX_PROXY_KIND') not in ('static','datacenter'):raise ValueError('datacenter_required')
        env={k:v for k,v in os.environ.items() if not k.startswith(('CAMOFOX_PROXY_','CAMOUFOX_PROXY_'))};env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in values.items()})
        cmd=[sys.executable,str(Path(__file__).with_name('scrape_dinevate_menu.py')),target.ordering_url,str(output),'--user',profile,'--run-id',rid]
        if target.expected_restaurant_id:cmd+=['--expected-restaurant-id',target.expected_restaurant_id]
        if a.dinevate_force_refresh:cmd+=['--force-refresh']
        for source,dest in [('max-age-hours','max-age-hours'),('max-source-requests','max-source-requests'),('max-request-attempts','max-request-attempts'),('server','server'),('pickup-at','pickup-at'),('validation-control','validation-control')]:
            value=getattr(a,'dinevate_'+source.replace('-','_'))
            if value is not None:cmd+=['--'+dest,str(value)]
        for k in ['request-delay','retry-delay']:cmd+=['--'+k,*map(str,getattr(a,'dinevate_'+k.replace('-','_')))]
        p=subprocess.Popen(cmd,env=env)
        try:code=p.wait()
        except KeyboardInterrupt:
            p.terminate()
            try:p.wait(timeout=30)
            except subprocess.TimeoutExpired:p.kill();p.wait(timeout=5)
            raise
        current=harvest_metrics(output,target,max_age_hours=a.dinevate_max_age_hours,run_id=rid)
        if not current['latest_attempt'] or current['latest_attempt']['run_id']!=rid or code!=0 and current['latest_attempt']['status'] not in ('failed','interrupted'):kind='worker_process_failed'
    except KeyboardInterrupt:code=130;kind='interrupted'
    except (OSError,ValueError,KeyError):code=2;kind='route_configuration_error'
    finally:
        if kind:record_failure(output,target,rid,started,kind)
        m=harvest_metrics(output,target,max_age_hours=a.dinevate_max_age_hours,run_id=rid)
        if code!=0:m.update(accepted=False,runtime_verified=False,menu_complete=False,batch_complete=False)
        if kind and m['state']!='damaged':
            effect=failure_effect(kind);m.update(failure_kind=kind,failure_effect=effect,unproductive=effect=='profile',target_failure={'reason':kind} if effect=='target' else None)
        if code==0 and not m['accepted']:code=2
        m.update(successful_before=before['successful'],successful_after=m['successful']);atomic_json(a.done_file,{'finished_at':now(),'exit_code':code,'metrics':m,'unproductive':m['unproductive'],'target_failure':m['target_failure']})
    return code

def launch_worker(*,profile_id,target,mode,mean_per_section,args,state):
    require_supported(mode);rid=uuid.uuid4().hex;job_id=rid[:12];output=batch_path(args.output_dir,target);args.log_dir.mkdir(parents=True,exist_ok=True);log=args.log_dir/(job_id+'.log');done=args.log_dir/(job_id+'.done.json')
    cmd=[sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,'--target-json',json.dumps(asdict(target)),'--output',str(output),'--done-file',str(done),'--mode','pickup','--run-id',rid,'--pool',str(args.pool),'--profile-map',str(args.profile_map),'--secrets',str(args.secrets)]
    for k in ['max-age-hours','max-source-requests','max-request-attempts','server','pickup-at','validation-control']:
        value=getattr(args,'dinevate_'+k.replace('-','_'))
        if value is not None:cmd+=['--dinevate-'+k,str(value)]
    if args.dinevate_force_refresh:cmd+=['--dinevate-force-refresh']
    for k in ['request-delay','retry-delay']:cmd+=['--dinevate-'+k,*map(str,getattr(args,'dinevate_'+k.replace('-','_')))]
    with log.open('w') as h:p=subprocess.Popen(cmd,stdout=h,stderr=subprocess.STDOUT,start_new_session=True)
    job={'job_id':job_id,'run_id':rid,'pid':p.pid,'profile_id':profile_id,'target_key':target.key,'target_name':target.name,'city':target.city,'mode':mode,'started_at':iso(),'output':str(output),'log':str(log),'done_file':str(done),'status':'running','acquisition_scope':'bulk_ordering_graph_with_availability'};state['jobs'][job_id]=job;return job

def provider_adapter(a):
    validate_settings(a)
    def targets():
        out=discover_targets([a.restaurants] if a.dinevate_cohort_only else [a.restaurants,a.dinevate_discovery_state,a.dinevate_supplements])
        if not out:raise DinevateError('no_dinevate_ordering_targets')
        return out
    def metrics(t):return harvest_metrics(batch_path(a.output_dir,t),t,max_age_hours=a.dinevate_max_age_hours)
    def recent(ts,cooldown):return {t.key for t in ts if (r:=metrics(t)['latest_attempt']) and datetime.now(timezone.utc)-cooldown<=instant(r['started_at'])<=datetime.now(timezone.utc)}
    def blocked(ts):return {(t.key,'pickup'):{'reason':m['failure_kind']} for t in ts if (m:=metrics(t))['failure_effect']=='target' and not a.clear_blocked_work}
    def completed(ts):
        if a.dinevate_force_refresh:return set()
        return {(t.key,'pickup') for t in ts if metrics(t)['accepted'] and metrics(t)['menu_complete']}
    return HarvestProvider('dinevate',('pickup',),targets,completed,recent,lambda t,m:batch_path(a.output_dir,t,m),lambda p,t,m,mean,s:launch_worker(profile_id=p,target=t,mode=m,mean_per_section=mean,args=a,state=s),blocked)
def parser():
    import orchestrate_doordash_harvests as dd
    p=dd.parser();p.description=__doc__;p.set_defaults(restaurants=DEFAULT_TARGETS,output_dir=DEFAULT_OUTPUT_DIR,state=ROOT/'external-data/raw-untracked/dinevate-orchestrator-state.local.json',log_dir=ROOT/'external-data/raw-untracked/dinevate-orchestrator-logs',order_mode='pickup');add_options(p);p.add_argument('--target-json',help=argparse.SUPPRESS);p.add_argument('--run-id',help=argparse.SUPPRESS);return p
def main():
    signal.signal(signal.SIGTERM,lambda *_:(_ for _ in ()).throw(KeyboardInterrupt()));a=parser().parse_args();return worker(a) if a._worker else run_dispatch(a,[provider_adapter(a)])
if __name__=='__main__':raise SystemExit(main())
