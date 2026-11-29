"""Fresh receipt progress and current-attempt acceptance, including legacy runs."""
import copy
from datetime import datetime, timezone
from pathlib import Path

from menu_capture_storage import load_checkpoint
from menufy_browser import identity_from_state
from menufy_capture_storage import (load_work, read, validate_capture, validate_detail,
                                    validate_packet, validate_window)
from menufy_contract import MenufyContractError, validate_context
from menufy_data import parse_catalog, validate_rendered
import menufy_observation_history as observations
import menufy_lifecycle as lifecycle

ERRORS=(OSError,ValueError,KeyError,TypeError,AttributeError,StopIteration)


def instant(value):
    result=datetime.fromisoformat(value)
    if result.utcoffset() is None:raise ValueError('Aware timestamp required')
    return result


def failure_effect(kind):
    if kind in ('browser_transport_error','browser_access_denied','browser_rate_limited','browser_loading_error','proxy_verification_error'):return 'profile'
    if kind in ('unsupported_menu_structure','data_rejected','local_storage_error','evidence_invalid','output_lookup_ambiguous','ordering_unavailable'):return 'target'
    return 'neutral'


def target_identity(identity,target):
    if (identity['source_url']!=target.ordering_url or identity['city'].strip().casefold()!=target.city.strip().casefold()
            or target.expected_location_id and identity['location_id']!=target.expected_location_id):
        raise MenufyContractError('identity_mismatch')


def validate_attempt(report,target,clock):
    if (not isinstance(report,dict) or type(report.get('schema_version')) is not int or report['schema_version']!=1
            or report.get('platform')!='menufy' or report.get('source_url')!=target.ordering_url
            or report.get('order_mode')!='pickup' or not isinstance(report.get('run_id'),str) or not report['run_id']
            or report.get('status') not in ('running','partial','complete','failed','interrupted')):
        raise MenufyContractError('invalid_attempt_identity')
    start=instant(report['started_at']);end=instant(report['finished_at']) if 'finished_at' in report else clock
    if not start<=end<=clock or report['status']!='running' and 'finished_at' not in report:
        raise MenufyContractError('invalid_attempt_chronology')
    if not isinstance(report.get('diagnostic',{}),dict):raise MenufyContractError('invalid_attempt_diagnostic')


def checkpoint_progress(work,target):
    """Revalidate only this prototype's committed current-run detail, without reuse."""
    task=work.get('selected_task');context=work.get('context');reference=work.get('inventory_reference')
    if not task or not context or not reference:return None
    validate_context(context);run_id=work['run_id'];entry=work['entries'].get(task['key'],{})
    if entry.get('status')!='success' or entry.get('run_id')!=run_id:return None
    packet=read(reference,run_id)
    identity=identity_from_state(packet['native'],expected_location_id=target.expected_location_id)
    target_identity(identity,target)
    validate_packet(packet,identity,context,run_id,f"https://api.menufy.com/v1/locations/{identity['location_id']}/categories/all")
    catalog=parse_catalog(packet['body'],identity,expected_location_id=target.expected_location_id)
    observations.binding(work['observations']['initial'],catalog,context,reference,run_id)
    native_ref=next(a['reference'] for a in work['artifacts'] if a['run_id']==run_id and a['label']=='native-inventory')
    native=read(native_ref,run_id);validate_window(native,identity,context,run_id)
    validate_rendered(catalog,native['snapshot'],context=context,observed_at=native['context_before']['observed_at'])
    item,actual_task,_=validate_detail(entry['receipt'],catalog,context,run_id)
    if actual_task!=task:raise MenufyContractError('detail_binding_changed')
    return {'run_id':run_id,'successful':1,'inventory_items':sum(r['detail_eligible'] for r in catalog['result']),
            'context':context,'receipt':entry['receipt'],
            'inventory_at':packet['started_at'],
            'captured_at':read(read(entry['receipt'],run_id)['response'],run_id)['started_at']}


def batch_metrics(value,work,main,target,clock,max_age_hours):
    latest=value['latest_attempt'];cache={};progress=None
    def issue(area,error):value['evidence_issues'].append({'area':area,'reason':getattr(error,'code',type(error).__name__)})
    if main:
        try:
            validate_capture(main);target_identity(main['restaurant'],target)
            if main.get('workflow_version')!=2:
                # Migration can retain a legacy publication while the new run
                # is interrupted. Its structural validity remains independent.
                main_current=False
            else:main_current=True
            if main_current and latest and latest['status'] in ('partial','complete') and latest['run_id']==main['capture_run']['run_id']:
                if (read(latest['capture'],latest['run_id'])!=main or latest['started_at']!=main['capture_run']['started_at']
                        or instant(latest['finished_at'])<instant(main['capture_run']['finished_at'])):
                    raise MenufyContractError('current_publication_changed')
                try:
                    lifecycle.validate_publication(main,clock=clock,max_age_hours=min(max_age_hours,main['max_age_hours']))
                    value.update(runtime_verified=True,batch_complete=main['completion']['batch_complete'],
                        menu_complete=main['completion']['menu_complete'],artifact_complete=main['complete'])
                except MenufyContractError as error:
                    if error.code not in ('inventory_evidence_stale','detail_receipt_stale'):raise
                    value['stale_evidence']=True
        except ERRORS as error:issue('publication',error)
    if work and work.get('inventory'):
        try:
            inv=lifecycle.inventory(work['inventory'],cache=cache);catalog=inv['catalog'];context=inv['context']
            target_identity(catalog['restaurant'],target)
            results,rejected=lifecycle.scan(work,catalog,context,max_age_hours=min(max_age_hours,work.get('max_age_hours',max_age_hours)),clock=clock,cache=cache)
            value['reuse_rejections']=rejected
            selection=work.get('selection') or {'selected_keys':[],'deferred_keys':[],'batch_id':None}
            progress=lifecycle.progress(catalog,context,selection,results)
            new=sum(v['run_id']==work['run_id'] for v in results.values()) if latest and latest['run_id']==work['run_id'] else 0
            value.update(successful=len(results),new_successful=new,inventory_items=progress['inventory_tasks'],
                pending_items=progress['pending_tasks'],context=context,checkpoint_detail_verified=bool(results),
                active_batch_items=progress['selected_tasks']-progress['deferred_tasks'],
                active_batch_pending=len(set(selection['selected_keys'])-set(selection['deferred_keys'])-set(results)),
                worker_scope='persistent_batch',sampling_applied=selection.get('mean_per_category') is not None or selection.get('per_category') is not None)
            if not lifecycle.fresh(inv['packet']['started_at'],context,max_age_hours=min(max_age_hours,work.get('max_age_hours',max_age_hours)),clock=clock):
                value.update(stale_evidence=True,runtime_verified=False,batch_complete=False,menu_complete=False,artifact_complete=False)
        except ERRORS as error:issue('checkpoint_detail',error)
    kind=(latest.get('diagnostic') or {}).get('kind') if latest and latest['status'] in ('failed','interrupted') else None
    if value['evidence_issues']:
        kind='evidence_invalid';value.update(runtime_verified=False,batch_complete=False,menu_complete=False,artifact_complete=False)
    value.update(failure_kind=kind,failure_effect=failure_effect(kind))
    value['state']='damaged' if value['evidence_issues'] else 'stale' if value.get('stale_evidence') else latest['status'] if latest else 'missing'
    return value


def harvest_metrics(output,target,*,clock=None,max_age_hours=lifecycle.DEFAULT_MAX_AGE_HOURS):
    lifecycle.validate_age(max_age_hours)
    clock=clock or datetime.now(timezone.utc);output=Path(output)
    if clock.utcoffset() is None:raise ValueError('Aware clock required')
    value={'state':'missing','successful':0,'new_successful':0,'inventory_items':0,'pending_items':None,
        'artifact_complete':False,'menu_complete':False,'restaurant_complete':False,'batch_complete':False,
        'active_batch_items':0,'active_batch_pending':0,'worker_scope':'one_item_category_pair',
        'sampling_applied':False,'completion_scope':'served_catalog','runtime_verified':False,
        'latest_attempt':None,'context':None,'failure_kind':None,'failure_effect':'neutral','evidence_issues':[]}
    def issue(area,error):value['evidence_issues'].append({'area':area,'reason':getattr(error,'code',type(error).__name__)})
    work=main=None;reports=[]
    try:work=load_work(output,target.ordering_url)
    except ERRORS as error:issue('checkpoint',error)
    try:main=load_checkpoint(output,schema_version=1)
    except ERRORS as error:issue('publication',error)
    try:
        report=load_checkpoint(str(output)+'.attempts.json',schema_version=1)
        if report:validate_attempt(report,target,clock);reports.append(report)
    except ERRORS as error:issue('attempt',error)
    mirror=(work or {}).get('last_attempt')
    if mirror:
        try:validate_attempt(mirror,target,clock);reports.append(mirror)
        except ERRORS as error:issue('checkpoint_attempt',error)
    if reports:
        stamp=max(instant(r['started_at']) for r in reports);peers=[r for r in reports if instant(r['started_at'])==stamp]
        if len({r['run_id'] for r in peers})!=1:issue('attempt_identity',MenufyContractError('conflicting_attempts'))
        rank={'partial':0,'complete':0,'running':1,'interrupted':2,'failed':2}
        value['latest_attempt']=copy.deepcopy(max(peers,key=lambda r:rank[r['status']]))
    latest=value['latest_attempt']
    if (main or {}).get('workflow_version')==2 or (work or {}).get('workflow_version')==2:
        return batch_metrics(value,work,main,target,clock,max_age_hours)
    if main:
        try:
            validate_capture(main);target_identity(main['restaurant'],target)
            count=main['completion']['inventory_tasks']
            receipt=read(main['detail_receipt'],main['capture_run']['run_id'])
            captured=read(receipt['response'],main['capture_run']['run_id'])['started_at']
            inventory_at=read(main['evidence']['initial_catalog'],main['capture_run']['run_id'])['started_at']
            valid=all(lifecycle.fresh(t,main['context'],clock=clock,max_age_hours=max_age_hours) for t in (captured,inventory_at))
            value.update(successful=int(valid),inventory_items=count,pending_items=count-int(valid),context=main['context'])
            if not valid:value['stale_evidence']=True
            if valid and latest and latest['status']=='partial' and latest['run_id']==main['capture_run']['run_id']:
                if (read(latest['capture'],latest['run_id'])!=main
                        or latest['started_at']!=main['capture_run']['started_at']
                        or instant(latest['finished_at'])<instant(main['capture_run']['finished_at'])):
                    raise MenufyContractError('current_publication_changed')
                validate_capture(main,run_id=latest['run_id'])
                value.update(runtime_verified=True,batch_complete=True,new_successful=1,active_batch_items=1,active_batch_pending=0)
        except ERRORS as error:issue('publication',error)
    if work:
        try:
            progress=checkpoint_progress(work,target)
            if progress and all(lifecycle.fresh(t,progress['context'],clock=clock,max_age_hours=max_age_hours) for t in (progress['captured_at'],progress['inventory_at'])):
                value.update(successful=1,inventory_items=progress['inventory_items'],pending_items=progress['inventory_items']-1,
                             context=progress['context'],checkpoint_detail_verified=True)
                if latest and latest['run_id']==progress['run_id']:value['new_successful']=1
            elif progress:
                value.update(stale_evidence=True,successful=0,new_successful=0,inventory_items=progress['inventory_items'],
                    pending_items=progress['inventory_items'],context=progress['context'],runtime_verified=False,batch_complete=False)
        except ERRORS as error:issue('checkpoint_detail',error)
    kind=(latest.get('diagnostic') or {}).get('kind') if latest and latest['status'] in ('failed','interrupted') else None
    if value['evidence_issues']:kind='evidence_invalid';value['runtime_verified']=False;value['batch_complete']=False
    value.update(failure_kind=kind,failure_effect=failure_effect(kind))
    value['state']=('damaged' if value['evidence_issues'] else 'stale' if value.get('stale_evidence') else latest['status'] if latest else 'partial' if main else 'missing')
    return value


def assess_attempt(output,target,run_id,exit_code,**kwargs):
    value=harvest_metrics(output,target,**kwargs);report=value['latest_attempt'] or {}
    current=report.get('run_id')==run_id
    accepted=bool(exit_code==0 and current and value['runtime_verified'] and report.get('status') in ('partial','complete') and not value['evidence_issues'])
    kind=value['failure_kind']
    if not current:
        value['new_successful']=0
        if kind!='evidence_invalid':kind=None
    if not accepted and not kind:kind='interrupted' if exit_code in (130,-2,-15) else 'current_run_not_verified'
    effect=failure_effect(kind)
    pause=bool(not accepted and effect=='profile' and (not value['new_successful'] or kind=='browser_rate_limited'))
    value.update(accepted=accepted,run_id=run_id,failure_kind=None if accepted else kind,
        failure_effect='neutral' if accepted else effect,unproductive=pause,
        profile_health_effect='pause' if pause else 'neutral',
        target_failure={'reason':kind} if not accepted and effect=='target' else None)
    return value
