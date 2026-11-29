#!/usr/bin/env python3
"""Opt-in Blizzfull provider adapter for the shared menu fleet."""
from dataclasses import dataclass,asdict,replace
from datetime import datetime,timezone
from pathlib import Path
import argparse,json,os,re,signal,subprocess,sys,uuid
from blizzfull_contract import *
import blizzfull_lifecycle as life
from menu_capture_storage import atomic_json,load_checkpoint,capture_lock
from menu_capture_control import Pacing
from menu_harvest_orchestrator_core import HarvestProvider,run_dispatch,worker_profile_id,iso
from resolve_proxy_env import resolve_profile,load_export_file
from scrape_network_policy import require_resolved_route
ROOT=Path(__file__).resolve().parents[2]
DEFAULT_TARGETS=ROOT/'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS=ROOT/'external-data/menu-scraping/blizzfull-target-supplements.json'
DEFAULT_OUTPUT_DIR=ROOT/'external-data/menu-scraping/blizzfull_spike'
@dataclass(frozen=True)
class BlizzfullTarget:
    name:str
    city:str
    ordering_url:str
    expected_restaurant_id:str|None=None
    expected_location_id:str|None=None
    custom_domain_verified:bool=False
    provenance:tuple=()
    def __post_init__(self):
        if not self.name or not self.city:raise BlizzfullError('invalid_target')
        object.__setattr__(self,'ordering_url',canonical_url(self.ordering_url,allow_custom=self.custom_domain_verified))
        if self.expected_restaurant_id:identifier(self.expected_restaurant_id)
        if self.expected_location_id:identifier(self.expected_location_id)
        if self.custom_domain_verified and not (self.expected_restaurant_id and self.expected_location_id):raise BlizzfullError('unbound_custom_domain')
    @property
    def key(self):return self.ordering_url+'#location='+str(self.expected_location_id or 'native')

def discover_targets(paths):
    rows=[];closed=set();targets={}
    for path in dict.fromkeys(p for p in paths if p and Path(p).exists()):
        p=Path(path);raw=p.read_bytes()
        if p.suffix=='.json':
            value=json.loads(raw)
            if value.get('schema_version')!=1 or not isinstance(value.get('targets'),list):raise BlizzfullError('invalid_targets_schema')
            entries=value['targets']
        elif p.suffix=='.jsonl':entries=[json.loads(l) for l in raw.decode().splitlines() if l.strip()]
        else:
            entries=[]
            for line in raw.decode().splitlines():
                if not line.startswith('|'):continue
                cells=[c.strip() for c in line.strip('|').split('|')]
                if cells and cells[0].isdigit():cells=cells[1:]
                if len(cells)>2:
                    for url in re.findall(r'https://[^\s<>\[\]()`|]*\.blizzfull\.com[^\s<>\[\]()`|]*',' '.join(cells[2:])):entries.append({'name':cells[0],'city':cells[1],'ordering_url':url})
        for n,row in enumerate(entries,1):
            if row.get('result') in ('permanently_closed','temporarily_closed','resolution_failed'):closed.add((str(row.get('name','')).casefold(),str(row.get('city','')).casefold()))
            rows.append((row,{'path':str(p),'sha256':hashlib.sha256(raw).hexdigest(),'record':n}))
    for row,provenance in rows:
        if (str(row.get('name','')).casefold(),str(row.get('city','')).casefold()) in closed:continue
        links=[row.get(k) for k in ('ordering_url','blizzfull_url','pos_url')]+[x.get('url') if isinstance(x,dict) else x for x in row.get('ordering_urls',[])]
        for link in filter(None,links):
            try:url=canonical_url(link,allow_custom=row.get('custom_domain_verified',False))
            except (ValueError,BlizzfullError):continue
            t=BlizzfullTarget(row['name'],row['city'],url,row.get('expected_restaurant_id'),row.get('expected_location_id'),row.get('custom_domain_verified',False),(provenance,))
            if t.key in targets:
                old=targets[t.key]
                if old.expected_restaurant_id and t.expected_restaurant_id and old.expected_restaurant_id!=t.expected_restaurant_id:raise BlizzfullError('conflicting_target_identity')
                t=replace(t,expected_restaurant_id=t.expected_restaurant_id or old.expected_restaurant_id,provenance=old.provenance+t.provenance)
            targets[t.key]=t
    return list(targets.values())

def batch_path(root,target,mode='pickup'):
    require_supported(mode);return Path(root)/mode/(digest(target.key)+'.json')
def failure_effect(kind):
    if kind in ('browser_transport_error','proxy_verification_error','route_configuration_error'):return 'profile'
    if kind in ('unsupported_source','source_data_rejected','source_auth_error','evidence_invalid'):return 'target'
    return 'neutral'
def _target_context(c,t):
    if c.get('source_url')!=t.ordering_url or t.expected_restaurant_id and c.get('restaurant_id')!=t.expected_restaurant_id or t.expected_location_id and c.get('location_id')!=t.expected_location_id:raise BlizzfullError('target_identity_mismatch')

def harvest_metrics(output,target,*,max_age_hours=24,run_id=None,pickup_at=None):
    require_supported(pickup_at=pickup_at);m={'successful':0,'new_successful':0,'runtime_verified':False,'accepted':False,'menu_complete':False,'batch_complete':False,'state':'missing','latest_attempt':None,'failure_kind':None,'failure_effect':'neutral','unproductive':False,'target_failure':None}
    try:
        a=load_checkpoint(str(output)+'.attempts.json');w=load_checkpoint(str(output)+'.checkpoint.json');cap=load_checkpoint(output)
        if a:m.update(latest_attempt=a,state=a['status'])
        if w and w.get('inventory_reference'):
            c=w['context'];_target_context(c,target);cat=life.catalog_from_packet(life.read(w['inventory_reference']),c);results,rejected=life.scan(w,cat,c,max_age_hours);m.update(successful=len(results),reuse_rejections=rejected,progress=life.progress(cat,w.get('selection',{}),results))
        if cap:
            _target_context(cap['context'],target)
            try:
                results=life.validate_publication(cap,max_age_hours)
                current=a and a.get('source_url')==target.ordering_url and a['run_id']==cap['run']['run_id'] and a['status'] in ('partial','complete') and (not run_id or run_id==a['run_id'])
                if current:
                    if life.read(a['capture'])!=cap:raise BlizzfullError('changed_publication')
                    m.update(runtime_verified=True,accepted=True,successful=len(results),menu_complete=cap['complete'],batch_complete=cap['completion']['batch_complete'],new_successful=cap['new_successful'])
            except BlizzfullError as e:
                if e.code.startswith('expired'):m['state']='stale'
                else:raise
        if a and a['status'] in ('failed','interrupted'):
            kind=a.get('diagnostic',{}).get('kind');m.update(failure_kind=kind,failure_effect=failure_effect(kind))
        if run_id and (not a or a['run_id']!=run_id):m.update(runtime_verified=False,accepted=False,menu_complete=False,batch_complete=False,failure_kind='missing_current_attempt')
    except (ValueError,OSError,KeyError,TypeError):m.update(state='damaged',failure_kind='evidence_invalid',failure_effect='target',accepted=False,runtime_verified=False)
    m['unproductive']=m['failure_effect']=='profile';m['profile_health_effect']='negative' if m['unproductive'] else 'neutral'
    if m['failure_effect']=='target':m['target_failure']={'reason':m['failure_kind']}
    return m

def add_options(p,*,mixed=False):
    p.add_argument('--blizzfull-discovery-state',type=Path,default=DEFAULT_TARGETS if mixed else None);p.add_argument('--blizzfull-supplements',type=Path,default=DEFAULT_SUPPLEMENTS);p.add_argument('--blizzfull-cohort-only',action='store_true');p.add_argument('--blizzfull-item-ids',nargs='+',type=identifier)
    p.add_argument('--blizzfull-max-option-items',type=int,default=1);p.add_argument('--blizzfull-max-age-hours',type=float,default=24);p.add_argument('--blizzfull-max-source-requests',type=int,default=8);p.add_argument('--blizzfull-max-request-attempts',type=int,default=2)
    p.add_argument('--blizzfull-per-category',type=int);p.add_argument('--blizzfull-mean-per-category',type=float);p.add_argument('--blizzfull-sample-seed',type=int);p.add_argument('--blizzfull-pickup-at');p.add_argument('--blizzfull-server',default='http://localhost:9377');p.add_argument('--blizzfull-request-delay',nargs=2,type=float,default=(1,2));p.add_argument('--blizzfull-retry-delay',nargs=2,type=float,default=(3,6));p.add_argument('--blizzfull-validation-control',type=Path)
def validate_settings(a):
    fresh(now(),a.blizzfull_max_age_hours);require_supported(pickup_at=a.blizzfull_pickup_at)
    if a.run and not a.status and not a.once:raise BlizzfullError('development_requires_once')
    if a.blizzfull_max_option_items<1 or a.blizzfull_max_source_requests<3 or a.blizzfull_max_request_attempts<1:raise BlizzfullError('invalid_capture_limits')
    Pacing({'request':a.blizzfull_request_delay,'retry':a.blizzfull_retry_delay}).draw('request')
def record_failure(output,target,rid,started,kind):
    with capture_lock(str(output)+'.lock'):
        old=load_checkpoint(str(output)+'.attempts.json') or {}
        if old.get('run_id')==rid and old.get('status') in ('failed','interrupted'):return
        if old.get('run_id')!=rid and old.get('started_at') and instant(old['started_at'])>=instant(started):return
        report={**(old if old.get('run_id')==rid else {}),'schema_version':1,'platform':'blizzfull','source_url':target.ordering_url,'order_mode':'pickup','run_id':rid,'started_at':started,'finished_at':now(),'status':'interrupted' if kind=='interrupted' else 'failed','complete':False,'diagnostic':{'kind':kind}}
        work=load_checkpoint(str(output)+'.checkpoint.json')
        if work:work['last_attempt']=report;atomic_json(str(output)+'.checkpoint.json',work)
        atomic_json(str(output)+'.attempts.json',report)
def worker(a):
    target=BlizzfullTarget(**json.loads(a.target_json));profile=worker_profile_id(a.profile_id);output=Path(a.output);rid=a.run_id;started=now();code=2;kind=None;write_error=None
    before=harvest_metrics(output,target,max_age_hours=a.blizzfull_max_age_hours)
    try:
        values=resolve_profile(json.loads(a.pool.read_text()),json.loads(a.profile_map.read_text()),profile,load_export_file(a.secrets));require_resolved_route(values,'Blizzfull worker')
        if values.get('CAMOFOX_PROXY_KIND',values.get('CAMOUFOX_PROXY_KIND')) not in ('static','datacenter'):raise ValueError('datacenter_required')
        env={k:v for k,v in os.environ.items() if not k.startswith(('CAMOFOX_PROXY_','CAMOUFOX_PROXY_'))};env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in values.items()})
        cmd=[sys.executable,str(Path(__file__).with_name('scrape_blizzfull_menu.py')),target.ordering_url,str(output),'--user',profile,'--run-id',rid]
        if target.expected_restaurant_id:cmd+=['--expected-restaurant-id',target.expected_restaurant_id]
        if target.expected_location_id:cmd+=['--expected-location-id',target.expected_location_id]
        if target.custom_domain_verified:cmd+=['--custom-domain-verified']
        if a.blizzfull_item_ids:cmd+=['--item-ids',*a.blizzfull_item_ids]
        for source,dest in [('max-option-items','detail-limit'),('max-age-hours','max-age-hours'),('max-source-requests','max-source-requests'),('max-request-attempts','max-request-attempts'),('server','server'),('per-category','per-category'),('mean-per-category','mean-per-category'),('sample-seed','sample-seed'),('pickup-at','pickup-at'),('validation-control','validation-control')]:
            value=getattr(a,'blizzfull_'+source.replace('-','_'))
            if value is not None:cmd+=['--'+dest,str(value)]
        for k in ('request-delay','retry-delay'):cmd+=['--'+k,*map(str,getattr(a,'blizzfull_'+k.replace('-','_')))]
        child=subprocess.Popen(cmd,env=env)
        try:code=child.wait()
        except KeyboardInterrupt:
            child.terminate()
            try:child.wait(timeout=30)
            except subprocess.TimeoutExpired:child.kill();child.wait(timeout=5)
            raise
        current=harvest_metrics(output,target,max_age_hours=a.blizzfull_max_age_hours,run_id=rid);report=current['latest_attempt'] or {}
        if report.get('run_id')!=rid or code and report.get('status') not in ('failed','interrupted'):kind='worker_process_failed'
    except KeyboardInterrupt:code=130;kind='interrupted'
    except (OSError,ValueError,KeyError):code=2;kind='route_configuration_error'
    finally:
        if kind:
            try:record_failure(output,target,rid,started,kind)
            except Exception as e:write_error=type(e).__name__
        m=harvest_metrics(output,target,max_age_hours=a.blizzfull_max_age_hours,run_id=rid)
        if code:m.update(accepted=False,runtime_verified=False,menu_complete=False,batch_complete=False)
        if kind and m['state']!='damaged':
            effect=failure_effect(kind);m.update(failure_kind=kind,failure_effect=effect,unproductive=effect=='profile',target_failure={'reason':kind} if effect=='target' else None)
        if code==0 and not m['accepted']:code=2
        m.update(successful_before=before['successful'],successful_after=m['successful']);atomic_json(a.done_file,{'finished_at':now(),'exit_code':code,'metrics':m,'unproductive':m['unproductive'],'target_failure':m['target_failure'],'attempt_report_write_error':write_error})
    return code

def launch_worker(*,profile_id,target,mode,mean_per_section,args,state):
    require_supported(mode);rid=uuid.uuid4().hex;job_id=rid[:12];out=batch_path(args.output_dir,target);args.log_dir.mkdir(parents=True,exist_ok=True);log=args.log_dir/(job_id+'.log');done=args.log_dir/(job_id+'.done.json')
    cmd=[sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,'--target-json',json.dumps(asdict(target)),'--output',str(out),'--done-file',str(done),'--mode','pickup','--run-id',rid,'--pool',str(args.pool),'--profile-map',str(args.profile_map),'--secrets',str(args.secrets)]
    for k in ('max-option-items','max-age-hours','max-source-requests','max-request-attempts','server','per-category','mean-per-category','sample-seed','pickup-at','validation-control'):
        value=getattr(args,'blizzfull_'+k.replace('-','_'))
        if value is not None:cmd+=['--blizzfull-'+k,str(value)]
    if args.blizzfull_item_ids:cmd+=['--blizzfull-item-ids',*args.blizzfull_item_ids]
    elif args.blizzfull_per_category is None and args.blizzfull_mean_per_category is None:cmd+=['--blizzfull-mean-per-category',str(mean_per_section)]
    for k in ('request-delay','retry-delay'):cmd+=['--blizzfull-'+k,*map(str,getattr(args,'blizzfull_'+k.replace('-','_')))]
    with log.open('w') as h:p=subprocess.Popen(cmd,stdout=h,stderr=subprocess.STDOUT,start_new_session=True)
    job={'job_id':job_id,'run_id':rid,'pid':p.pid,'profile_id':profile_id,'target_key':target.key,'target_name':target.name,'city':target.city,'mode':mode,'started_at':iso(),'output':str(out),'log':str(log),'done_file':str(done),'status':'running'};state['jobs'][job_id]=job;return job

def provider_adapter(a):
    validate_settings(a)
    def targets():
        out=discover_targets([a.restaurants] if a.blizzfull_cohort_only else [a.restaurants,a.blizzfull_discovery_state,a.blizzfull_supplements])
        if not out:raise BlizzfullError('no_verified_blizzfull_targets')
        return out
    def metrics(t):return harvest_metrics(batch_path(a.output_dir,t),t,max_age_hours=a.blizzfull_max_age_hours)
    def recent(ts,cooldown):return {t.key for t in ts if (r:=metrics(t)['latest_attempt']) and datetime.now(timezone.utc)-cooldown<=instant(r['started_at'])<=datetime.now(timezone.utc)}
    def blocked(ts):return {(t.key,'pickup'):{'reason':m['failure_kind']} for t in ts if (m:=metrics(t))['failure_effect']=='target' and not a.clear_blocked_work}
    return HarvestProvider('blizzfull',('pickup',),targets,lambda ts:{(t.key,'pickup') for t in ts if metrics(t)['accepted'] and metrics(t)['menu_complete']},recent,lambda t,m:batch_path(a.output_dir,t,m),lambda p,t,m,mean,s:launch_worker(profile_id=p,target=t,mode=m,mean_per_section=mean,args=a,state=s),blocked)
def parser():
    import orchestrate_doordash_harvests as dd
    p=dd.parser();p.description=__doc__;p.set_defaults(restaurants=DEFAULT_TARGETS,output_dir=DEFAULT_OUTPUT_DIR,state=ROOT/'external-data/raw-untracked/blizzfull-orchestrator-state.local.json',log_dir=ROOT/'external-data/raw-untracked/blizzfull-orchestrator-logs',order_mode='pickup');add_options(p);p.add_argument('--target-json',help=argparse.SUPPRESS);p.add_argument('--run-id',help=argparse.SUPPRESS);return p
def main():
    signal.signal(signal.SIGTERM,lambda *_:(_ for _ in ()).throw(KeyboardInterrupt()));a=parser().parse_args();return worker(a) if a._worker else run_dispatch(a,[provider_adapter(a)])
if __name__=='__main__':raise SystemExit(main())
