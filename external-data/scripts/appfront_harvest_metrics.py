"""Current-run metrics never accept historical publication over a newer failure."""
from datetime import datetime,timezone
import math

from appfront_contract import AppFrontError, instant
from appfront_capture_storage import validate_publication
from menu_capture_storage import load_checkpoint


def harvest_metrics(output,target,*,run_id=None,max_age_hours=24,clock=None):
    clock=clock or datetime.now(timezone.utc)
    if isinstance(max_age_hours,bool)or not isinstance(max_age_hours,(int,float))or not math.isfinite(max_age_hours)or max_age_hours<=0:
        raise ValueError('Freshness age must be finite and positive')
    result={'state':'missing','successful':0,'new_successful':0,'runtime_verified':False,'accepted':False,
        'menu_complete':False,'batch_complete':False,'artifact_complete':False,'restaurant_complete':False,
        'latest_attempt':None,'failure_kind':None,'failure_effect':'neutral','profile_health_effect':'neutral',
        'unproductive':False,'target_failure':None,'evidence_issues':[]}
    try:
        report=load_checkpoint(str(output)+'.attempts.json',schema_version=1)
        work=load_checkpoint(str(output)+'.checkpoint.json',schema_version=1)
        reports=[r for r in (report,(work or{}).get('last_attempt'))if r]
        latest=max(reports,key=lambda r:(instant(r['started_at']),instant(r.get('finished_at',r['started_at']))))if reports else None
        result['latest_attempt']=latest
        if latest:
            if latest.get('platform')!='appfront'or latest.get('branch_id')!=target.branch_id or latest.get('source_url')not in target.entry_urls:raise AppFrontError('attempt_identity_mismatch')
            result.update(state=latest['status'],failure_kind=(latest.get('diagnostic')or{}).get('kind'))
            if run_id and latest.get('run_id')!=run_id:return result
        value=load_checkpoint(output,schema_version=1)
        if work and work.get('workflow_version')==2 and work.get('inventory'):
            from appfront_capture_storage import read
            from appfront_inventory_receipts import validate_inventory_document
            from appfront_lifecycle import scan,tasks
            try:
                inventory=validate_inventory_document(read(work['inventory']),clock=clock,max_age_hours=max_age_hours)
                units,rejected=scan(work,inventory,clock=clock,max_age_hours=max_age_hours)
                mapping,_,_=tasks(inventory,inventory['catalog']['context']['scope'])
                result.update(successful=sum(v['supported']for k,v in units.items()if k in mapping),saved_units=len(units),
                    partial_details=sum(not v['supported']for v in units.values()),reuse_rejections=rejected,
                    context=inventory['catalog']['context'])
            except AppFrontError as error:
                if error.code=='inventory_evidence_stale':result.update(stale_evidence=True,successful=0)
                else:raise
        if value:
            try:
                if value.get('workflow_version')==2:
                    from appfront_lifecycle import validate_batch_publication
                    validate_batch_publication(value,clock=clock,max_age_hours=max_age_hours)
                else:validate_publication(value)
            except AppFrontError as error:
                if error.code in ('inventory_evidence_stale','detail_receipt_stale'):
                    result.update(state='stale',successful=0,stale_evidence=True);return result
                raise
            if value['identity']['branch_id']!=target.branch_id or target.business_id and value['identity']['business_id']!=target.business_id:raise AppFrontError('publication_identity_mismatch')
            result['historical_saved_details']=len(value['details'])
            if latest and latest['run_id']==value['capture_run']['run_id']and latest['status']in ('partial','preview','complete'):
                stamps=[value['capture_run']['started_at']]
                if any((clock-instant(t)).total_seconds()>max_age_hours*3600 or instant(t)>clock for t in stamps):result['state']='stale';return result
                progress=latest.get('progress',{})
                result.update(runtime_verified=True,successful=progress.get('successful_items',progress.get('successful',0)),
                    new_successful=latest.get('new_successful',progress.get('successful_items',progress.get('successful',0))),batch_complete=value['completion']['batch_complete'],
                    menu_complete=value['completion']['complete'],artifact_complete=value['completion']['complete'],
                    accepted=bool(latest.get('context_verified')),context=value['context'])
        if result['failure_kind']in ('browser_transport_error','proxy_verification_error','source_rate_limited'):
            result.update(failure_effect='profile',profile_health_effect='failure',unproductive=True)
    except (OSError,ValueError,KeyError,TypeError)as error:
        result.update(state='damaged',failure_kind='evidence_invalid',failure_effect='target',target_failure={'reason':'evidence_invalid'},
            accepted=False,runtime_verified=False)
        result['evidence_issues'].append(getattr(error,'code',type(error).__name__))
    return result
