#!/usr/bin/env python3
"""Opt-in menu-scoped Allset adapter for the shared fleet."""
import argparse,copy,json,os,re,signal,subprocess,sys,uuid
from dataclasses import dataclass,asdict
from datetime import datetime,timezone
from pathlib import Path
from allset_contract import *
from allset_data import parse_catalog
import allset_lifecycle as life
from menu_capture_storage import atomic_json,load_checkpoint
from menu_capture_control import Pacing
from menu_harvest_orchestrator_core import HarvestProvider,run_dispatch,worker_profile_id,iso
from resolve_proxy_env import resolve_profile,load_export_file
from scrape_network_policy import require_resolved_route
ROOT=Path(__file__).resolve().parents[2]
DEFAULT_TARGETS=ROOT/'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS=ROOT/'external-data/menu-scraping/allset-target-supplements.json'
DEFAULT_OUTPUT_DIR=ROOT/'external-data/menu-scraping/allset_spike'

@dataclass(frozen=True)
class AllsetTarget:
    name:str
    city:str
    ordering_url:str
    menu_id:str
    expected_restaurant_id:str|None=None
    provenance:tuple=()
    def __post_init__(self):
        object.__setattr__(self,'ordering_url',canonical_url(self.ordering_url));object.__setattr__(self,'menu_id',identifier(self.menu_id))
        if self.expected_restaurant_id:object.__setattr__(self,'expected_restaurant_id',identifier(self.expected_restaurant_id))
        object.__setattr__(self,'provenance',tuple(self.provenance))
        if not self.name or not self.city:raise AllsetError('invalid_target')
    @property
    def key(self):return self.ordering_url+'#menu='+self.menu_id

def discover_targets(paths,menu_id=None):
    targets={};rows=[];closed=set()
    for path in dict.fromkeys(p for p in paths if p and Path(p).exists()):
        p=Path(path);raw=p.read_bytes()
        if p.suffix=='.json':
            v=json.loads(raw)
            if v.get('schema_version')!=1 or not isinstance(v.get('targets'),list):raise AllsetError('invalid_targets_schema')
            entries=v['targets']
        elif p.suffix=='.jsonl':entries=[json.loads(l) for l in raw.decode().splitlines() if l.strip()]
        else:
            entries=[]
            for line in raw.decode().splitlines():
                if not line.startswith('|'):continue
                cells=[x.strip() for x in line.strip('|').split('|')]
                if cells and cells[0].isdigit():cells=cells[1:]
                if len(cells)>2:
                    for url in re.findall(r'https://(?:www\.)?allsetnow\.com/restaurant/[^\s<>\[\]()`|]+',' '.join(cells[2:])):entries.append({'name':cells[0],'city':cells[1],'ordering_url':url})
        for n,row in enumerate(entries,1):
            if row.get('result') in ('permanently_closed','temporarily_closed','resolution_failed'):closed.add((row.get('name'),row.get('city')))
            rows.append((row,{'path':str(p),'sha256':hashlib.sha256(raw).hexdigest(),'record':n}))
    aliases={}
    for row,provenance in rows:
        if row.get('verified_aliases'):
            destination=canonical_url(row['ordering_url'])
            if not row.get('expected_restaurant_id'):raise AllsetError('unbound_target_alias')
            for alias in row['verified_aliases']:
                alias=canonical_url(alias)
                if alias in aliases and aliases[alias]!=destination:raise AllsetError('conflicting_target_alias')
                aliases[alias]=destination
    for row,provenance in rows:
        if (row.get('name'),row.get('city')) in closed:continue
        links=[row.get(k) for k in ('ordering_url','allset_url','pos_url')]+[u.get('url') if isinstance(u,dict) else u for u in (row.get('ordering_urls') or [])]
        for link in filter(None,links):
            try:url=aliases.get(canonical_url(link),canonical_url(link))
            except (AllsetError,ValueError):continue
            mid=menu_id or row.get('menu_id')
            if not mid:continue # Recognized but unbound; explicit/saved menu metadata is required.
            t=AllsetTarget(row['name'],row['city'],url,str(mid),row.get('expected_restaurant_id'),(provenance,))
            if t.key in targets and targets[t.key].expected_restaurant_id and t.expected_restaurant_id and targets[t.key].expected_restaurant_id!=t.expected_restaurant_id:raise AllsetError('conflicting_target_identity')
            targets[t.key]=t
    return list(targets.values())

def batch_path(root,target,mode='pickup'):
    require_supported(mode);return Path(root)/mode/(digest(target.key)+'.json')
def failure_effect(kind):
    if kind in ('browser_transport_error','proxy_verification_error','route_configuration_error'):return 'profile'
    if kind in ('unsupported_source','source_data_rejected','source_auth_error','evidence_invalid'):return 'target'
    return 'neutral'

def harvest_metrics(output,target,*,max_age_hours=24,run_id=None,pickup_at=None):
    require_supported(pickup_at=pickup_at)
    m={'successful':0,'new_successful':0,'runtime_verified':False,'accepted':False,'menu_complete':False,'batch_complete':False,'state':'missing','latest_attempt':None,'failure_kind':None,'failure_effect':'neutral','unproductive':False,'target_failure':None}
    try:
        attempt=load_checkpoint(str(output)+'.attempts.json');work=load_checkpoint(str(output)+'.checkpoint.json');capture=load_checkpoint(output)
        if attempt:m.update(latest_attempt=attempt,state=attempt['status'])
        if work and work.get('inventory_reference'):
            c=work['context']
            if c['source_url']!=target.ordering_url or c['menu_id']!=target.menu_id or target.expected_restaurant_id and c['restaurant_id']!=target.expected_restaurant_id:raise AllsetError('target_identity_mismatch')
            p=life.read(work['inventory_reference']);cat=parse_catalog(response_body(p,'GetMenusByRestaurantId',c['restaurant_id']),c['restaurant_id'],c['menu_id']);results,rejections=life.scan(work,cat,c,max_age_hours)
            m.update(successful=len(results),reuse_rejections=rejections,progress=life.progress(cat,work.get('selection',{}),results))
        if capture:
            c=capture['context']
            if c['source_url']!=target.ordering_url or c['menu_id']!=target.menu_id or target.expected_restaurant_id and c['restaurant_id']!=target.expected_restaurant_id:raise AllsetError('target_identity_mismatch')
            if attempt and attempt.get('source_url')!=target.ordering_url:raise AllsetError('attempt_identity_mismatch')
            try:
                results=life.validate_publication(capture,max_age_hours)
                current=attempt and attempt['run_id']==capture['run']['run_id'] and attempt['status'] in ('partial','complete') and (not run_id or run_id==attempt['run_id'])
                if current:
                    if life.read(attempt['capture'])!=capture:raise AllsetError('changed_publication')
                    m.update(runtime_verified=True,accepted=True,successful=len(results),menu_complete=capture['complete'],batch_complete=capture['completion']['batch_complete'],new_successful=capture['new_successful'])
            except AllsetError as e:
                if e.code.startswith('expired'):m['state']='stale'
                else:raise
        if attempt and attempt['status'] in ('failed','interrupted'):
            kind=attempt.get('diagnostic',{}).get('kind');m.update(failure_kind=kind,failure_effect=failure_effect(kind))
        if run_id and (not attempt or attempt['run_id']!=run_id):m.update(runtime_verified=False,accepted=False,menu_complete=False,batch_complete=False,failure_kind='missing_current_attempt')
    except (ValueError,OSError,TypeError,KeyError):m.update(state='damaged',failure_kind='evidence_invalid',failure_effect='target',accepted=False,runtime_verified=False)
    m['unproductive']=m['failure_effect']=='profile';m['profile_health_effect']='negative' if m['unproductive'] else 'neutral'
    if m['failure_effect']=='target':m['target_failure']={'reason':m['failure_kind']}
    return m

def add_options(p,*,mixed=False):
    p.add_argument('--allset-discovery-state',type=Path,default=DEFAULT_TARGETS if mixed else None);p.add_argument('--allset-supplements',type=Path,default=DEFAULT_SUPPLEMENTS);p.add_argument('--allset-cohort-only',action='store_true')
    p.add_argument('--allset-menu-id',type=identifier);p.add_argument('--allset-item-ids',nargs='+',type=identifier)
    p.add_argument('--allset-max-option-items',type=int,default=1);p.add_argument('--allset-max-age-hours',type=float,default=24);p.add_argument('--allset-max-source-requests',type=int,default=8);p.add_argument('--allset-max-request-attempts',type=int,default=2)
    p.add_argument('--allset-per-category',type=int);p.add_argument('--allset-mean-per-category',type=float);p.add_argument('--allset-sample-seed',type=int);p.add_argument('--allset-pickup-at');p.add_argument('--allset-server',default='http://localhost:9377')
    p.add_argument('--allset-request-delay',nargs=2,type=float,default=(1,2));p.add_argument('--allset-retry-delay',nargs=2,type=float,default=(3,6))
    p.add_argument('--allset-validation-control',type=Path)

def validate_settings(a):
    fresh(now(),a.allset_max_age_hours);require_supported(pickup_at=a.allset_pickup_at)
    if a.run and not a.status and not a.once:raise AllsetError('development_requires_once')
    if a.allset_max_option_items<1 or a.allset_max_request_attempts<1 or a.allset_max_source_requests<3:raise AllsetError('invalid_capture_limits')
    Pacing({'request':a.allset_request_delay,'retry':a.allset_retry_delay}).draw('request')

def record_failure(output,target,run_id,started,kind):
    from menu_capture_storage import capture_lock
    with capture_lock(str(output)+'.lock'):
        old=load_checkpoint(str(output)+'.attempts.json') or {}
        if old.get('run_id')==run_id and old.get('status') in ('failed','interrupted'):return
        r={'schema_version':1,'platform':'allset','source_url':target.ordering_url,'order_mode':'pickup','run_id':run_id,'started_at':started,'finished_at':now(),'status':'interrupted' if kind=='interrupted' else 'failed','complete':False,'diagnostic':{'kind':kind}}
        atomic_json(str(output)+'.attempts.json',r)

def worker(a):
    target=AllsetTarget(**json.loads(a.target_json));profile=worker_profile_id(a.profile_id);output=Path(a.output);rid=a.run_id;started=now();code=2;kind=None
    before=harvest_metrics(output,target,max_age_hours=a.allset_max_age_hours)
    try:
        values=resolve_profile(json.loads(a.pool.read_text()),json.loads(a.profile_map.read_text()),profile,load_export_file(a.secrets));require_resolved_route(values,'Allset worker')
        if values.get('CAMOFOX_PROXY_KIND') not in ('static','datacenter'):raise ValueError('datacenter_required')
        env={k:v for k,v in os.environ.items() if not k.startswith(('CAMOFOX_PROXY_','CAMOUFOX_PROXY_'))};env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in values.items()})
        cmd=[sys.executable,str(Path(__file__).with_name('scrape_allset_menu.py')),target.ordering_url,str(output),'--user',profile,'--menu-id',target.menu_id,'--run-id',rid]
        if target.expected_restaurant_id:cmd+=['--expected-restaurant-id',target.expected_restaurant_id]
        if a.allset_item_ids:cmd+=['--item-ids',*a.allset_item_ids]
        for source,dest in [('max-option-items','detail-limit'),('max-age-hours','max-age-hours'),('max-source-requests','max-source-requests'),('max-request-attempts','max-request-attempts'),('server','server'),('per-category','per-category'),('mean-per-category','mean-per-category'),('sample-seed','sample-seed'),('pickup-at','pickup-at'),('validation-control','validation-control')]:
            value=getattr(a,'allset_'+source.replace('-','_'))
            if value is not None:cmd+=['--'+dest,str(value)]
        for k in ['request-delay','retry-delay']:cmd+=['--'+k,*map(str,getattr(a,'allset_'+k.replace('-','_')))]
        p=subprocess.Popen(cmd,env=env)
        try:code=p.wait()
        except KeyboardInterrupt:
            p.terminate()
            try:p.wait(timeout=30)
            except subprocess.TimeoutExpired:p.kill();p.wait(timeout=5)
            raise
        current=harvest_metrics(output,target,max_age_hours=a.allset_max_age_hours,run_id=rid)
        if not current['latest_attempt'] or current['latest_attempt']['run_id']!=rid or code!=0 and current['latest_attempt']['status'] not in ('failed','interrupted'):kind='worker_process_failed'
    except KeyboardInterrupt:code=130;kind='interrupted'
    except (OSError,ValueError,KeyError):code=2;kind='route_configuration_error'
    finally:
        if kind:record_failure(output,target,rid,started,kind)
        m=harvest_metrics(output,target,max_age_hours=a.allset_max_age_hours,run_id=rid)
        if code!=0:m.update(accepted=False,runtime_verified=False,menu_complete=False,batch_complete=False)
        if kind and m['state']!='damaged':
            effect=failure_effect(kind);m.update(failure_kind=kind,failure_effect=effect,unproductive=effect=='profile',target_failure={'reason':kind} if effect=='target' else None)
        if code==0 and not m['accepted']:code=2
        m.update(successful_before=before['successful'],successful_after=m['successful']);atomic_json(a.done_file,{'finished_at':now(),'exit_code':code,'metrics':m,'unproductive':m['unproductive'],'target_failure':m['target_failure']})
    return code

def launch_worker(*,profile_id,target,mode,mean_per_section,args,state):
    require_supported(mode);rid=uuid.uuid4().hex;job_id=rid[:12];output=batch_path(args.output_dir,target);args.log_dir.mkdir(parents=True,exist_ok=True);log=args.log_dir/(job_id+'.log');done=args.log_dir/(job_id+'.done.json')
    cmd=[sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,'--target-json',json.dumps(asdict(target)),'--output',str(output),'--done-file',str(done),'--mode','pickup','--run-id',rid,'--pool',str(args.pool),'--profile-map',str(args.profile_map),'--secrets',str(args.secrets)]
    for k in ['max-option-items','max-age-hours','max-source-requests','max-request-attempts','server','per-category','mean-per-category','sample-seed','pickup-at','validation-control']:
        value=getattr(args,'allset_'+k.replace('-','_'))
        if value is not None:cmd+=['--allset-'+k,str(value)]
    if args.allset_item_ids:cmd+=['--allset-item-ids',*args.allset_item_ids]
    elif args.allset_per_category is None and args.allset_mean_per_category is None:cmd+=['--allset-mean-per-category',str(mean_per_section)]
    for k in ['request-delay','retry-delay']:cmd+=['--allset-'+k,*map(str,getattr(args,'allset_'+k.replace('-','_')))]
    with log.open('w') as h:p=subprocess.Popen(cmd,stdout=h,stderr=subprocess.STDOUT,start_new_session=True)
    job={'job_id':job_id,'run_id':rid,'pid':p.pid,'profile_id':profile_id,'target_key':target.key,'target_name':target.name,'city':target.city,'mode':mode,'started_at':iso(),'output':str(output),'log':str(log),'done_file':str(done),'status':'running'};state['jobs'][job_id]=job;return job

def provider_adapter(a):
    validate_settings(a)
    def targets():
        out=discover_targets([a.restaurants] if a.allset_cohort_only else [a.restaurants,a.allset_discovery_state,a.allset_supplements],a.allset_menu_id)
        if not out:raise AllsetError('no_menu_bound_allset_targets')
        return out
    def metrics(t):return harvest_metrics(batch_path(a.output_dir,t),t,max_age_hours=a.allset_max_age_hours)
    def recent(ts,cooldown):return {t.key for t in ts if (r:=metrics(t)['latest_attempt']) and datetime.now(timezone.utc)-cooldown<=instant(r['started_at'])<=datetime.now(timezone.utc)}
    def blocked(ts):return {(t.key,'pickup'):{'reason':m['failure_kind']} for t in ts if (m:=metrics(t))['failure_effect']=='target' and not a.clear_blocked_work}
    return HarvestProvider('allset',('pickup',),targets,lambda ts:{(t.key,'pickup') for t in ts if metrics(t)['accepted'] and metrics(t)['menu_complete']},recent,lambda t,m:batch_path(a.output_dir,t,m),lambda p,t,m,mean,s:launch_worker(profile_id=p,target=t,mode=m,mean_per_section=mean,args=a,state=s),blocked)
def parser():
    import orchestrate_doordash_harvests as dd
    p=dd.parser();p.description=__doc__;p.set_defaults(restaurants=DEFAULT_TARGETS,output_dir=DEFAULT_OUTPUT_DIR,state=ROOT/'external-data/raw-untracked/allset-orchestrator-state.local.json',log_dir=ROOT/'external-data/raw-untracked/allset-orchestrator-logs',order_mode='pickup');add_options(p);p.add_argument('--target-json',help=argparse.SUPPRESS);p.add_argument('--run-id',help=argparse.SUPPRESS);return p
def main():
    signal.signal(signal.SIGTERM,lambda *_:(_ for _ in ()).throw(KeyboardInterrupt()));a=parser().parse_args();return worker(a) if a._worker else run_dispatch(a,[provider_adapter(a)])
if __name__=='__main__':raise SystemExit(main())
