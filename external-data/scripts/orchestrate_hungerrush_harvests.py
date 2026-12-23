#!/usr/bin/env python3
"""Opt-in HungerRush partial-capability adapter for the actual shared scheduler."""
from datetime import datetime,timezone
import json,os,signal,subprocess,sys,uuid
from pathlib import Path
from menu_capture_control import Pacing
from menu_capture_storage import atomic_json,capture_lock,load_checkpoint
from menu_harvest_orchestrator_core import HarvestProvider,iso,run_dispatch,sampling_cli_flags,worker_profile_id
from resolve_proxy_env import resolve_profile,load_export_file
from scrape_network_policy import require_resolved_route
from hungerrush_contract import PARTIAL_CAPABILITY,require_supported
from hungerrush_capture_storage import validate_age,instant
from hungerrush_harvest_targets import HungerRushTarget,discover_targets,batch_path
from hungerrush_harvest_metrics import harvest_metrics,assess_attempt,matches_requested
ROOT=Path(__file__).resolve().parents[2];SCRAPER=Path(__file__).with_name('scrape_hungerrush_menu.py')
DEFAULT_TARGETS=ROOT/'external-data/menu-scraping/provider-discovery-state.jsonl'
DEFAULT_SUPPLEMENTS=ROOT/'external-data/menu-scraping/hungerrush-target-supplements.json'
DEFAULT_OUTPUT_DIR=ROOT/'external-data/menu-scraping/hungerrush_spike'
DEFAULT_STATE=ROOT/'external-data/raw-untracked/hungerrush-orchestrator-state.local.json'
DEFAULT_LOG_DIR=ROOT/'external-data/raw-untracked/hungerrush-orchestrator-logs'

def add_options(p,*,mixed=False):
 p.add_argument('--hungerrush-discovery-state',type=Path,default=DEFAULT_TARGETS if mixed else None)
 p.add_argument('--hungerrush-supplements',type=Path,default=DEFAULT_SUPPLEMENTS);p.add_argument('--hungerrush-cohort-only',action='store_true');p.add_argument('--hungerrush-category',action='append')
 p.add_argument('--hungerrush-category-limit',type=int,default=0);p.add_argument('--hungerrush-detail-limit',type=int,default=0)
 p.add_argument('--hungerrush-per-category',type=int);p.add_argument('--hungerrush-sample-seed',type=int);p.add_argument('--hungerrush-get-limit',type=int,default=0);p.add_argument('--hungerrush-item-id');p.add_argument('--hungerrush-pickup-at');p.add_argument('--hungerrush-daypart-slice');p.add_argument('--hungerrush-capability',default=PARTIAL_CAPABILITY)
 p.add_argument('--hungerrush-native-compare',action='store_true');p.add_argument('--hungerrush-max-age-hours',type=float,default=24)
 p.add_argument('--hungerrush-server',default='http://localhost:9377');p.add_argument('--hungerrush-max-request-attempts',type=int,default=2)
 p.add_argument('--hungerrush-request-delay',nargs=2,type=float,default=(1.,2.));p.add_argument('--hungerrush-retry-delay',nargs=2,type=float,default=(3.,6.))
 p.add_argument('--hungerrush-require-headed',action='store_true')

def validate_settings(args):
 require_supported(capability=args.hungerrush_capability);validate_age(args.hungerrush_max_age_hours)
 if args.hungerrush_category_limit<0:raise ValueError('Category limit cannot be negative')
 if args.hungerrush_category and args.hungerrush_category_limit>0 and len(args.hungerrush_category)>args.hungerrush_category_limit:raise ValueError('Explicit bounded HungerRush categories exceed --hungerrush-category-limit')
 if args.hungerrush_per_category is not None and args.hungerrush_per_category<1:raise ValueError('Positive sampling count required')
 if args.hungerrush_get_limit<0:raise ValueError('Source GET budget cannot be negative')
 if args.hungerrush_detail_limit<0 or args.hungerrush_max_request_attempts<1:raise ValueError('Non-negative detail limit and positive attempt limit required')
 if args.hungerrush_pickup_at not in (None,'asap'):raise ValueError('Scheduled pickup unsupported until observed acceptance')
 p=Pacing({'request':args.hungerrush_request_delay,'retry':args.hungerrush_retry_delay});p.draw('request');p.draw('retry')

def forward_options(args,prefix=''):
 cmd=[]
 for field in ('category-limit','detail-limit','get-limit','capability','max-age-hours','server','max-request-attempts'):
  cmd+=['--'+prefix+field,str(getattr(args,'hungerrush_'+field.replace('-','_')))]
 for field in ('item-id','pickup-at','daypart-slice','per-category','sample-seed'):
  if (v:=getattr(args,'hungerrush_'+field.replace('-','_')))is not None:cmd+=['--'+prefix+field,str(v)]
 for category in args.hungerrush_category or[]:cmd+=['--'+prefix+'category',category]
 for field in ('request-delay','retry-delay'):cmd+=['--'+prefix+field,*map(str,getattr(args,'hungerrush_'+field.replace('-','_')))]
 if args.hungerrush_native_compare:cmd+=['--'+prefix+'native-compare']
 if getattr(args,'hungerrush_require_headed',False):cmd+=['--'+prefix+'require-headed']
 return cmd

def record_worker_failure(output,target,run_id,started,kind):
 try:
  with capture_lock(str(output)+'.lock'):
   work=load_checkpoint(str(output)+'.checkpoint.json');old=load_checkpoint(str(output)+'.attempts.json')
   if old and old.get('run_id')!=run_id and instant(old['started_at'])>=instant(started):return
   report=dict(old)if old and old.get('run_id')==run_id else{}
   report.update(schema_version=1,platform='hungerrush',source_url=target.ordering_url,order_mode='pickup',run_id=run_id,started_at=report.get('started_at',started),finished_at=datetime.now(timezone.utc).isoformat(),complete=False,status='interrupted'if kind=='interrupted'else'failed')
   report['worker_diagnostic']={'kind':kind,'phase':'fleet_worker'}
   report.setdefault('diagnostic',report['worker_diagnostic'])
   if work is not None:work['last_attempt']=report;atomic_json(str(output)+'.checkpoint.json',work)
   atomic_json(str(output)+'.attempts.json',report)
 except (OSError,ValueError)as e:return type(e).__name__

def worker(args):
 try:target=HungerRushTarget(**json.loads(args.target_json))
 except (ValueError,TypeError,KeyError):
  atomic_json(args.done_file,{'finished_at':iso(),'exit_code':2,'unproductive':False,'target_failure':{'reason':'evidence_invalid'},'metrics':{'accepted':False,'runtime_verified':False,'state':'damaged','failure_kind':'evidence_invalid','failure_effect':'target','profile_health_effect':'neutral'}})
  return 2
 profile=worker_profile_id(args.profile_id);output=Path(args.output);run_id=args.run_id or uuid.uuid4().hex;started=iso();code=1;kind=None;write_error=None
 require_headed=bool(getattr(args,'hungerrush_require_headed',False))
 before=harvest_metrics(output,target,max_age_hours=args.hungerrush_max_age_hours,requested_time=args.hungerrush_pickup_at,requested_categories=args.hungerrush_category,requested_item_id=args.hungerrush_item_id,require_headed=require_headed)
 try:
  validate_settings(args)
  if args.mode!='pickup':raise ValueError('Unsupported mode')
  values=resolve_profile(json.loads(Path(args.pool).read_text()),json.loads(Path(args.profile_map).read_text()),profile,load_export_file(Path(args.secrets)))
  require_resolved_route(values,'HungerRush worker')
  if values.get('CAMOUFOX_PROXY_KIND',values.get('CAMOFOX_PROXY_KIND'))not in ('static','datacenter'):raise ValueError('Datacenter route required')
  env={k:v for k,v in os.environ.items()if not k.startswith(('CAMOUFOX_PROXY_','CAMOFOX_PROXY_'))and k not in ('CAMOUFOX_USER_ID','CAMOFOX_USER_ID')};env.update({k.replace('CAMOFOX_','CAMOUFOX_',1):v for k,v in values.items()})
  command=[sys.executable,str(SCRAPER),target.ordering_url,str(output),'--user',profile,'--run-id',run_id]+forward_options(args)
  for key in ('site_id','business_id','store_id'):
   if value:=getattr(target,'expected_'+key):command+=['--expected-'+key.replace('_','-'),value]
  command+=['--expected-city',target.city]
  if not args.hungerrush_item_id:
   if args.hungerrush_per_category is None:
    if getattr(args,'target_fraction',None)is not None:command+=['--target-fraction',str(args.target_fraction)]
    elif getattr(args,'mean_per_section',None)is not None:command+=['--mean-per-category',str(args.mean_per_section)]
   if getattr(args,'max_per_section',None)is not None:command+=['--max-per-section',str(args.max_per_section)]
   if (getattr(args,'overlap_rate',0.0)or 0.0)>0:command+=['--overlap-rate',str(args.overlap_rate)]
  child=subprocess.Popen(command,env=env)
  try:code=child.wait()
  except KeyboardInterrupt:
   child.terminate()
   try:child.wait(timeout=30)
   except subprocess.TimeoutExpired:child.kill();child.wait(timeout=5)
   raise
  check=assess_attempt(output,target,run_id,code,max_age_hours=args.hungerrush_max_age_hours,requested_time=args.hungerrush_pickup_at,requested_categories=args.hungerrush_category,requested_item_id=args.hungerrush_item_id,require_headed=require_headed)
  if code==0 and not check['accepted']:code=2;kind='current_run_not_verified'
  elif code and (check['latest_attempt']or{}).get('run_id')!=run_id:kind='worker_process_failed'
 except KeyboardInterrupt:code=130;kind='interrupted'
 except (OSError,ValueError,RuntimeError):code=2;kind='worker_configuration_error'
 finally:
  if kind:write_error=record_worker_failure(output,target,run_id,started,kind)
  check=assess_attempt(output,target,run_id,code,max_age_hours=args.hungerrush_max_age_hours,requested_time=args.hungerrush_pickup_at,requested_categories=args.hungerrush_category,requested_item_id=args.hungerrush_item_id,require_headed=require_headed)
  check.update(successful_before=before['successful'],successful_after=check['successful'])
  atomic_json(args.done_file,{'finished_at':iso(),'exit_code':code,'metrics':check,'unproductive':check['unproductive'],'target_failure':check['target_failure'],'attempt_report_write_error':write_error})
 return code

def launch_worker(*,profile_id,target,mode,mean_per_section,args,state):
 if mode!='pickup':raise ValueError('HungerRush supports pickup only')
 output=batch_path(args.output_dir,target);run_id=uuid.uuid4().hex;job_id=run_id[:12];args.log_dir.mkdir(parents=True,exist_ok=True)
 log=args.log_dir/(job_id+'.log');done=args.log_dir/(job_id+'.done.json')
 command=[sys.executable,str(Path(__file__).resolve()),'--_worker','--profile-id',profile_id,'--target-json',json.dumps(target.__dict__),'--output',str(output),'--done-file',str(done),'--mode',mode,'--run-id',run_id,*sampling_cli_flags(state,args,mean_per_section),'--pool',str(args.pool),'--profile-map',str(args.profile_map),'--secrets',str(args.secrets)]+forward_options(args,'hungerrush-')
 if args.hungerrush_sample_seed is None:command+=['--hungerrush-sample-seed',str(int(run_id[:16],16))]
 with log.open('w')as handle:process=subprocess.Popen(command,stdout=handle,stderr=subprocess.STDOUT,start_new_session=True)
 scope='bounded_partial_batch'if (args.hungerrush_category or args.hungerrush_item_id)else'multi_pass_proportional_batch'
 job={'job_id':job_id,'run_id':run_id,'pid':process.pid,'profile_id':profile_id,'target_key':target.key,'target_name':target.name,'city':target.city,'mode':mode,'worker_scope':scope,'started_at':iso(),'output':str(output),'log':str(log),'done_file':str(done),'status':'running'}
 state['jobs'][job_id]=job;return job

def provider_adapter(args):
 validate_settings(args)
 require_headed=bool(getattr(args,'hungerrush_require_headed',False))
 def targets():
  values=discover_targets([args.restaurants]if args.hungerrush_cohort_only else[args.restaurants,args.hungerrush_discovery_state,args.hungerrush_supplements])
  if not values:raise ValueError('No saved HungerRush URLs')
  return values
 def metrics(t):return harvest_metrics(batch_path(args.output_dir,t),t,max_age_hours=args.hungerrush_max_age_hours,requested_time=args.hungerrush_pickup_at,requested_categories=args.hungerrush_category,requested_item_id=args.hungerrush_item_id,require_headed=require_headed)
 def completed(values):
  done=set()
  for t in values:
   m=metrics(t)
   if not m['runtime_verified']or not matches_requested(m['context'],args.hungerrush_pickup_at):continue
   if args.hungerrush_category is None and args.hungerrush_item_id is None:
    rs=m.get('request_scope')
    if isinstance(rs,dict)and (rs.get('categories')is not None or rs.get('item_id')is not None):continue
   if m['scope_complete']or (args.hungerrush_item_id and m['batch_complete']):done.add((t.key,'pickup'))
  return done
 def recent(values,cooldown):
  clock=datetime.now(timezone.utc);return {t.key for t in values if (r:=metrics(t)['latest_attempt'])and clock-cooldown<=instant(r['started_at'])<=clock}
 def blocked(values):return {(t.key,'pickup'):{'reason':m['failure_kind']}for t in values if (m:=metrics(t))['state']=='damaged'or not args.clear_blocked_work and m['failure_effect']=='target'}
 return HarvestProvider('hungerrush',('pickup',),targets,completed,recent,lambda t,mode:batch_path(args.output_dir,t,mode),lambda p,t,m,mean,state:launch_worker(profile_id=p,target=t,mode=m,mean_per_section=mean,args=args,state=state),blocked)

def parser():
 import orchestrate_doordash_harvests as dd
 p=dd.parser();p.description=__doc__;p.set_defaults(restaurants=DEFAULT_TARGETS,output_dir=DEFAULT_OUTPUT_DIR,state=DEFAULT_STATE,log_dir=DEFAULT_LOG_DIR,order_mode='pickup');add_options(p)
 p.add_argument('--target-json');p.add_argument('--run-id');return p

def main():
 def interrupted(*_):raise KeyboardInterrupt
 signal.signal(signal.SIGTERM,interrupted);args=parser().parse_args()
 if args._worker:return worker(args)
 return run_dispatch(args,[provider_adapter(args)])
if __name__=='__main__':raise SystemExit(main())
