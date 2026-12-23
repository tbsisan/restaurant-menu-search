"""Fresh Square progress and current-attempt acceptance, retaining legacy readers."""
from datetime import datetime,timezone

from menu_capture_storage import load_checkpoint
from square_capture_storage import load_work,read,validate_capture,validate_runtime,replay_discovery
from square_contract import SquareContractError,validate_identity
from square_observation_history import digest
import square_lifecycle as lifecycle

ERRORS=(OSError,ValueError,KeyError,TypeError,AttributeError,StopIteration)


def instant(value):
    result=datetime.fromisoformat(value)
    if result.utcoffset() is None:raise ValueError('Aware timestamp required')
    return result


def failure_effect(kind):
    if kind in ('browser_transport_error','browser_access_denied','browser_capacity_or_rate_limit',
                'proxy_verification_error','source_transport_error','source_access_denied','source_rate_limited'):return 'profile'
    if kind in ('unsupported_menu_structure','data_rejected','local_storage_error','evidence_invalid',
                'output_lookup_ambiguous','ordering_unavailable','unsupported_order_mode'):return 'target'
    return 'neutral'


def target_identity(identity,target,aliases=None):
    validate_identity(identity,target.request_url,location_aliases=aliases)
    if (identity['source_url']!=target.ordering_url or ' '.join(identity['city'].split()).casefold()!=target.city.casefold()
            or target.expected_location_id and identity['location_id']!=target.expected_location_id):
        raise SquareContractError('target_identity_mismatch')


def validate_attempt(report,target,clock):
    if (not isinstance(report,dict) or type(report.get('schema_version')) is not int or report['schema_version']!=1
            or report.get('platform')!='square' or report.get('source_url')!=target.ordering_url
            or report.get('order_mode')!='pickup' or not isinstance(report.get('run_id'),str) or not report['run_id']
            or report.get('status') not in ('running','partial','complete','failed','interrupted')):
        raise SquareContractError('invalid_attempt_identity')
    start=instant(report['started_at']);end=instant(report['finished_at']) if 'finished_at' in report else clock
    if not start<=end<=clock or report['status']!='running' and 'finished_at' not in report:
        raise SquareContractError('invalid_attempt_chronology')
    if not isinstance(report.get('diagnostic',{}),dict):raise SquareContractError('invalid_attempt_diagnostic')


def progress(catalog,tasks,successful):
    rows=catalog['result'] if catalog else []
    count=sum(row['options_captured'] is True for row in rows)
    total=catalog['inventory']['source_total_products'] if catalog else 0
    return {'successful':count,'inventory_items':total,'pending_items':total-count,
            'active_batch_items':len(rows),'active_batch_pending':len(rows)-count,
            'successful_units':len(successful),'saved_units':len(tasks),
            'availability_checked':sum(row['contextual_availability'] is not None for row in rows)}


def finished_clock(work,main,clock,max_age_hours):
    """A complete menu only ages out. Its pickup slot passing, or the date changing, matters
    when resuming partial work, so judge finished evidence as of the moment it was finished."""
    if not main or main.get('complete') is not True or (work or {}).get('run_id')!=main['capture_run']['run_id']:return clock
    finish=instant(main['capture_run']['finished_at']);age=min(max_age_hours,main['max_age_hours'])
    return finish if 0<=(clock-finish).total_seconds()<=age*3600 else clock


def lifecycle_metrics(value,work,main,target,clock,max_age_hours,output):
    def issue(area,error):value['evidence_issues'].append({'area':area,'reason':getattr(error,'code',type(error).__name__)})
    try:clock=finished_clock(work,main,clock,max_age_hours)
    except ERRORS as error:issue('publication',error)
    latest=value['latest_attempt'];value.update(worker_scope='resumable_bulk_catalog',freshness_evaluated=True,reuse_rejections=[],stale_evidence=False,new_availability_batches=0)
    if main:
        try:
            validate_capture(main);target_identity(main['restaurant'],target,main['location_settings']['location_aliases'])
            if main.get('workflow_version')==2 and latest and latest['run_id']==main['capture_run']['run_id'] and latest['status'] in ('partial','complete'):
                if (digest(read(latest['capture'],latest['run_id']))!=digest(main) or latest['started_at']!=main['capture_run']['started_at']
                        or instant(latest['finished_at'])<instant(main['capture_run']['finished_at'])):raise SquareContractError('current_publication_changed')
                validate_capture(main,output=output)
                try:
                    lifecycle.validate_publication(main,clock=clock,max_age_hours=max_age_hours)
                    value.update(runtime_verified=True,batch_complete=main['completion']['batch_complete'],menu_complete=main['completion']['menu_complete'],artifact_complete=main['complete'])
                except SquareContractError as error:
                    if error.code not in ('bulk_receipt_stale','inventory_evidence_stale','parser_evidence_stale'):raise
                    value['stale_evidence']=True
        except ERRORS as error:issue('publication',error)
    if work and work.get('inventory'):
        try:
            inv=lifecycle.inventory(work['inventory']);proof=inv['proof'];target_identity(proof['identity'],target,proof['location']['location_aliases'])
            if inv['run_id']==work.get('run_id') and (digest(work['identity'])!=digest(proof['identity']) or digest(work['context'])!=digest(proof['context'])):
                raise SquareContractError('checkpoint_setup_binding_mismatch')
            age=min(max_age_hours,work.get('max_age_hours',max_age_hours));results,rejected=lifecycle.scan(work,inv,max_age_hours=age,clock=clock)
            value['reuse_rejections']=rejected
            tasks=lifecycle.availability_tasks(inv,work.get('availability_batch_size',100))
            selection=work.get('selection') or {'selected_keys':[],'deferred_keys':[],'batch_id':None}
            p=lifecycle.progress(inv,results,tasks,selection)
            for field in ('successful','new_successful','reused_successful','inventory_items','pending_items','availability_checked','pending_availability','active_batch_items','active_batch_pending'):
                value[field]=p[field]
            value.update(context=proof['context'],successful_units=p['successful_units'],saved_units=len(inv['units']))
            if latest:
                value['new_availability_batches']=sum(v['task']['kind']=='availability_batch' and v['run_id']==latest['run_id'] for v in results.values())
            if not latest or inv['run_id']!=latest['run_id']:value['new_successful']=0
            projection_current=lifecycle.current_projection(inv)
            if not projection_current:value['reuse_rejections'].append({'key':'inventory','reason':'parser_evidence_stale'})
            if not projection_current or any(not lifecycle.fresh(u['captured_at'],proof['context'],max_age_hours=age,clock=clock) for u in inv['units'].values()):
                value.update(stale_evidence=True,successful=0,new_successful=0,reused_successful=0,pending_items=p['inventory_items'],availability_checked=0,
                    pending_availability=len(inv['catalog']['result']),successful_units=0,new_availability_batches=0,
                    runtime_verified=False,batch_complete=False,menu_complete=False,artifact_complete=False)
        except ERRORS as error:issue('checkpoint_progress',error)
    kind=(latest.get('diagnostic') or {}).get('kind') if latest and latest['status'] in ('failed','interrupted') else None
    if kind=='source_transport_error' and latest.get('diagnostic',{}).get('http_status') in (400,404,410,422):kind='data_rejected'
    if value['evidence_issues']:
        kind='evidence_invalid';value.update(runtime_verified=False,batch_complete=False,menu_complete=False,artifact_complete=False)
    value.update(failure_kind=kind,failure_effect=failure_effect(kind),
        state='damaged' if value['evidence_issues'] else 'stale' if value['stale_evidence'] else latest['status'] if latest else 'missing')
    return value


def harvest_metrics(output,target,*,clock=None,max_age_hours=lifecycle.DEFAULT_MAX_AGE_HOURS):
    lifecycle.validate_age(max_age_hours)
    clock=clock or datetime.now(timezone.utc)
    if clock.utcoffset() is None:raise ValueError('Aware clock required')
    value={'state':'missing','successful':0,'new_successful':0,'inventory_items':0,'pending_items':None,
        'artifact_complete':False,'menu_complete':False,'restaurant_complete':False,'batch_complete':False,
        'active_batch_items':0,'active_batch_pending':0,'successful_units':0,'saved_units':0,'availability_checked':0,
        'worker_scope':'one_expanded_catalog_page','sampling_applied':False,'freshness_evaluated':False,
        'runtime_verified':False,'latest_attempt':None,'context':None,'failure_kind':None,'failure_effect':'neutral','evidence_issues':[]}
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
        except ERRORS as error:issue('attempt_mirror',error)
    latest=None
    if reports:
        newest=max(instant(r['started_at']) for r in reports);candidates=[r for r in reports if instant(r['started_at'])==newest]
        if len({r['run_id'] for r in candidates})!=1:issue('attempt',SquareContractError('ambiguous_latest_attempt'))
        latest=max(candidates,key=lambda r:({'running':0,'partial':1,'complete':1,'interrupted':2,'failed':3}[r['status']],instant(r.get('finished_at',r['started_at']))))
        value['latest_attempt']=latest
    if (work or {}).get('workflow_version')==2 or (main or {}).get('workflow_version')==2:
        return lifecycle_metrics(value,work,main,target,clock,max_age_hours,output)
    if main:
        try:
            validate_capture(main)
            target_identity(main['restaurant'],target,main['location_settings']['location_aliases'])
            if latest and latest['run_id']==main['capture_run']['run_id'] and latest['status']=='partial':
                if (digest(read(latest['capture'],latest['run_id']))!=digest(main)
                        or latest['started_at']!=main['capture_run']['started_at']
                        or instant(latest['finished_at'])<instant(main['capture_run']['finished_at'])):
                    raise SquareContractError('current_publication_changed')
                validate_capture(main,output=output)
                proof=validate_runtime(main['evidence'],latest['run_id'])
                catalog,tasks,successful=replay_discovery(main['evidence']['final'],proof,latest['run_id'])
                value.update(progress(catalog,tasks,successful),runtime_verified=True,
                             batch_complete=main['completion']['batch_complete'],context=main['context'])
        except ERRORS as error:issue('publication',error)
    if work and latest and work.get('run_id')==latest['run_id'] and work.get('evidence_run_id')==latest['run_id']:
        try:
            proof=validate_runtime(work['evidence'],latest['run_id'])
            target_identity(proof['identity'],target,proof['location']['location_aliases'])
            if digest(work['identity'])!=digest(proof['identity']) or digest(work['context'])!=digest(proof['context']):
                raise SquareContractError('checkpoint_setup_binding_mismatch')
            options=[]
            for phase in ('initial','final'):
                entries=[(key,u) for key,u in work['units'].items() if u.get('run_id')==latest['run_id'] and key.startswith(phase+':')]
                refs=[u['receipt'] for _,u in entries]
                catalog,tasks,successful=replay_discovery(refs,proof,latest['run_id'],allow_incomplete=True)
                if {key.split(':',1)[1] for key,_ in entries}!={t['key'] for t in tasks}:
                    raise SquareContractError('checkpoint_task_binding_mismatch')
                if any(u['status']!=('success' if key.split(':',1)[1] in successful else 'partial') for key,u in entries):
                    raise SquareContractError('checkpoint_status_mismatch')
                options.append(progress(catalog,tasks,successful))
            best=max(options,key=lambda p:(p['successful'],p['availability_checked'],p['saved_units']))
            value.update(best,context=proof['context'])
        except ERRORS as error:issue('checkpoint_progress',error)
    if latest and work and latest['run_id']==work.get('run_id'):value['new_successful']=value['successful']
    kind=(latest.get('diagnostic') or {}).get('kind') if latest and latest['status'] in ('failed','interrupted') else None
    if kind=='source_transport_error' and latest.get('diagnostic',{}).get('http_status') in (400,404,410,422):kind='data_rejected'
    if value['evidence_issues']:
        kind='evidence_invalid';value.update(runtime_verified=False,batch_complete=False)
    value.update(failure_kind=kind,failure_effect=failure_effect(kind),
        state='damaged' if value['evidence_issues'] else latest['status'] if latest else 'missing')
    return value


def assess_attempt(output,target,run_id,exit_code,*,clock=None,max_age_hours=lifecycle.DEFAULT_MAX_AGE_HOURS):
    value=harvest_metrics(output,target,clock=clock,max_age_hours=max_age_hours);latest=value['latest_attempt'] or {}
    current=latest.get('run_id')==run_id
    if not current:value.update(new_successful=0,new_availability_batches=0)
    accepted=exit_code==0 and current and latest.get('status') in ('partial','complete') and value['runtime_verified'] and not value['evidence_issues'] and value['successful']>0
    kind=value['failure_kind'] if current or value['state']=='damaged' else 'current_run_not_verified'
    effect=failure_effect(kind)
    new_progress=value['new_successful']+value.get('new_availability_batches',0)
    unproductive=effect=='profile' and (kind in ('source_rate_limited','browser_capacity_or_rate_limit') or new_progress==0)
    value.update(accepted=accepted,failure_kind=kind,failure_effect=effect,unproductive=unproductive,
        profile_health_effect='pause' if unproductive else 'neutral',target_failure={'reason':kind} if effect=='target' else None)
    return value
