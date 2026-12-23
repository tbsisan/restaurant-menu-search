"""Current-attempt acceptance and partial capability completion for the fleet."""
from datetime import datetime,timezone
from urllib.parse import urlsplit
from menu_capture_storage import load_checkpoint
from hungerrush_contract import HungerRushError,detail_task
from hungerrush_capture_storage import validate_publication,scan,instant,read_checkpoint,read_publication

def failure_effect(kind):
 if kind in ('ProxyVerificationError','BrowserProfileError','proxy_egress_unverified','browser_state_unavailable','official_backend_required','headed_official_backend_required','HTTPError','ConnectionError','Timeout'):return 'profile'
 if kind in ('interrupted','KeyboardInterrupt','stale_evidence','source_get_budget_exhausted',None):return 'neutral'
 if kind and kind.startswith('unsupported_'):return 'target'
 return 'target'if kind else'neutral'

def matches_requested(ctx,requested):return isinstance(ctx,dict)and ctx.get('requested_time')==requested

def harvest_metrics(output,target,*,max_age_hours=24,requested_time=None,requested_categories=None,requested_item_id=None,require_headed=False):
 value={'state':'missing','latest_attempt':None,'successful':0,'new_successful':0,'saved_units':0,'runtime_verified':False,'batch_complete':False,
        'menu_complete':False,'full_price_complete':False,'scope_complete':False,'failure_kind':None,'failure_effect':'neutral','profile_health_effect':'neutral',
        'evidence_issues':[],'context':None,'request_scope':None,'unproductive':False,'target_failure':None,'stale_evidence':False}
 try:
  main=read_publication(output);work=read_checkpoint(str(output)+'.checkpoint.json');report=load_checkpoint(str(output)+'.attempts.json');value['latest_attempt']=report
  if report:
   if report.get('platform')!='hungerrush'or urlsplit(report['source_url']).hostname!=urlsplit(target.ordering_url).hostname:raise ValueError('Foreign attempt')
   value['state']=report['status'];value['failure_kind']=(report.get('diagnostic')or{}).get('kind')if report['status']in ('failed','interrupted')else None
  if report and report.get('capability_limits'):value['failure_kind']='unsupported_controls'
  if work:
   sel=work.get('selection')or{}
   value['acquired_category_fragments']=sum(len(rows)for rows in work.get('category_acquisitions',{}).values());value['sampling_applied']=bool(sel.get('mean_per_category')or sel.get('per_category')or sel.get('target_fraction'))
  if work and work.get('inventory')and work.get('context'):
   ctx=work['context'];items=work['inventory']['items'];good,rejected=scan(work,items,ctx,max_age_hours=max_age_hours,clock=datetime.now(timezone.utc),require_headed=require_headed)
   value.update(successful=len(good),saved_units=len(good),context=ctx,reuse_rejections=rejected,inventory_items=len(items),pending_items=len(items)-len(good))
   value['new_successful']=sum(work['units'][k]['acquired_run_id']==(report or{}).get('run_id')for k in good)
  if main:
   try:
    identity=main['context']['identity']
    if any(getattr(target,'expected_'+key,None)is not None and getattr(target,'expected_'+key)!=identity[key]for key in ('site_id','business_id','store_id')):raise HungerRushError('target_identity_mismatch')
    if '/order/menu/'in urlsplit(target.ordering_url).path.lower()and urlsplit(target.ordering_url).path.rsplit('/',1)[-1]!=identity['business_id']:raise HungerRushError('target_identity_mismatch')
    validate_publication(main,output=output,max_age_hours=max_age_hours,requested_time=requested_time,require_headed=require_headed)
    scope_matches=(requested_categories is None or main.get('request_scope')=={'categories':sorted(requested_categories),'item_id':requested_item_id})
    dp_cov=main.get('daypart_coverage');dp_assess=main.get('daypart_assessment')
    needs_dp_recheck=bool(isinstance(dp_cov,dict)and any(s.get('needs_recheck')for s in (dp_cov.get('slices')or[])))
    value.update(runtime_verified=scope_matches,batch_complete=main['completion']['batch_complete']if scope_matches else False,scope_complete=main['completion']['scoped_partial_complete']if scope_matches else False,context=main['context'],request_scope=main.get('request_scope'),daypart_coverage=dp_cov,daypart_assessment=dp_assess,store_status=main.get('store_status'),needs_daypart_recheck=needs_dp_recheck)
   except HungerRushError as e:
    if e.code=='stale_evidence':value.update(stale_evidence=True,state='stale')
    elif e.code in ('newer_attempt_invalidates_output','requested_time_mismatch'):pass
    else:raise
  kind=value['failure_kind'];effect=failure_effect(kind);value.update(failure_effect=effect,profile_health_effect='negative'if effect=='profile'else'neutral',target_failure={'reason':kind}if effect=='target'else None,unproductive=bool(effect=='profile'and value['new_successful']==0))
 except (OSError,ValueError,TypeError,KeyError)as e:
  value.update(state='damaged',failure_kind='evidence_invalid',failure_effect='target',target_failure={'reason':'evidence_invalid'},evidence_issues=[{'reason':getattr(e,'code',type(e).__name__)}])
 return value

def assess_attempt(output,target,run_id,exit_code,**kwargs):
 value=harvest_metrics(output,target,**kwargs);r=value['latest_attempt']or{}
 value['accepted']=bool(exit_code==0 and r.get('run_id')==run_id and value['runtime_verified']and r.get('status')in ('partial','complete'))
 return value
