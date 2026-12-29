"""Menufy receipt reuse and batch publication over shared storage/queues.

Raw inventories/options remain content-addressed; later runs reference the
original receipt and its source inventory rather than copying or renewing it.
"""
import copy
from datetime import datetime,timezone
import json
import math
import random
import secrets
import uuid
from zoneinfo import ZoneInfo

from menu_capture_storage import read_artifact
from menu_ratings import menufy_approval
from menu_detail_queue import plan_batch,sample_categories
from menufy_contract import MenufyContractError,detail_task,context_key,completion_summary,validate_context
from menufy_data import parse_catalog,validate_rendered
from menufy_browser import identity_from_state
import menufy_observation_history as observations

DEFAULT_MAX_AGE_HOURS=24.
ERRORS=(OSError,ValueError,KeyError,TypeError,AttributeError,StopIteration)


def instant(value):
    stamp=datetime.fromisoformat(value)
    if stamp.utcoffset() is None:raise MenufyContractError('invalid_evidence_timeline')
    return stamp


def validate_age(value):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or value<=0:
        raise ValueError('Receipt age must be finite and positive')


def fresh(stamp,context,*,max_age_hours=DEFAULT_MAX_AGE_HOURS,clock=None):
    validate_age(max_age_hours);clock=clock or datetime.now(timezone.utc)
    return (0<=(clock-instant(stamp)).total_seconds()<=max_age_hours*3600
        and clock.astimezone(ZoneInfo(context['timezone'])).date().isoformat()==context['capture_date']
        and (context['schedule']['kind']!='scheduled' or clock<instant(context['schedule']['requested_for'])))


def envelope(reference):
    value=json.loads(read_artifact(reference))
    if (value.get('platform')!='menufy' or value.get('schema_version')!=1
            or not isinstance(value.get('run_id'),str) or not value['run_id']):
        raise MenufyContractError('invalid_artifact_run_binding')
    return value


def task_rows(catalog,context):
    sections={s['section_id']:s for s in catalog['sections']}
    return {detail_task(row,sections[row['section_id']],context)['key']:(row,sections[row['section_id']])
            for row in catalog['result'] if row['detail_eligible']}


def inventory(reference,*,cache=None):
    from menufy_capture_storage import read,validate_packet,validate_window,checked_observation
    token=reference['sha256']
    if cache is not None and token in cache:return cache[token]
    saved=envelope(reference);run=saved['run_id'];value=read(reference,run)
    if value.get('kind')!='verified_inventory':raise MenufyContractError('missing_inventory_proof')
    context=validate_context(value['context']);evidence=value['evidence']
    state=read(evidence['identity'],run)
    identity=identity_from_state(state,expected_location_id=context['location_id'])
    if identity['source_url']!=context['source_url']:raise MenufyContractError('identity_mismatch')
    backend=read(evidence['backend'],run);egress=read(evidence['egress'],run)
    if backend.get('backend')!='official-camoufox' or backend.get('verified') is not True:
        raise MenufyContractError('invalid_backend_evidence')
    import re
    if (egress.get('verified') is not True or egress.get('method')!='browser_ip_echo_vs_direct'
            or egress.get('browser_sha256')==egress.get('direct_sha256')
            or any(not re.fullmatch('[0-9a-f]{64}',egress.get(k,'')) for k in ('browser_sha256','direct_sha256'))):
        raise MenufyContractError('invalid_egress_evidence')
    prepared=checked_observation(read(evidence['fulfillment'],run),identity,context,run)
    packet=read(evidence['catalog'],run)
    validate_packet(packet,identity,context,run,f"https://api.menufy.com/v1/locations/{identity['location_id']}/categories/all")
    catalog=parse_catalog(packet['body'],identity)
    native=read(evidence['rendered'],run);validate_window(native,identity,context,run)
    validate_rendered(catalog,native['snapshot'],context=context,observed_at=native['context_before']['observed_at'])
    observations.binding(value['observation'],catalog,context,evidence['catalog'],run)
    stamps=[value['started_at'],egress['verified_at'],prepared['observed_at']]
    for p in (packet,native):stamps.extend((p['context_before']['observed_at'],p['started_at'],p['finished_at'],p['context_after']['observed_at']))
    times=[instant(s) for s in stamps]
    if times!=sorted(times):raise MenufyContractError('invalid_evidence_timeline')
    result={'catalog':catalog,'context':context,'run_id':run,'finished_at':stamps[-1],'packet':packet,'native':native,'value':value}
    if value.get('include_ratings') is True:
        result['approval']=menufy_approval(state)
    if cache is not None:cache[token]=result
    return result


def reusable(reference,catalog,context,*,origin=None,max_age_hours=DEFAULT_MAX_AGE_HOURS,clock=None,cache=None):
    from menufy_capture_storage import read,validate_detail,validate_capture
    saved=envelope(reference);run=saved['run_id'];receipt=read(reference,run)
    if receipt.get('inventory'):
        inv=inventory(receipt['inventory'],cache=cache)
        if inv['run_id']!=run or inv['context']!=context:raise MenufyContractError('detail_context_changed')
        original=inv['catalog'];earliest=inv['finished_at']
    elif origin:
        parent=envelope(origin);old=read(origin,parent['run_id'])
        if old.get('workflow_version') or old.get('detail_receipt')!=reference:raise MenufyContractError('invalid_legacy_receipt_origin')
        validate_capture(old);original=old;earliest=read(old['evidence']['initial_rendered'],run)['context_after']['observed_at']
    else:raise MenufyContractError('missing_detail_inventory_proof')
    item,task,detailed=validate_detail(reference,original,context,run)
    current=task_rows(catalog,context)
    if task['key'] not in current or detail_task(*current[task['key']],context)!=task:
        raise MenufyContractError('detail_binding_changed')
    packet=read(receipt['response'],run);native=read(receipt['native'],run)
    stamps=[earliest]
    for p in (packet,native):stamps.extend((p['context_before']['observed_at'],p['started_at'],p['finished_at'],p['context_after']['observed_at']))
    times=[instant(s) for s in stamps]
    if times!=sorted(times) or times[-1]>(clock or datetime.now(timezone.utc)):
        raise MenufyContractError('invalid_evidence_timeline')
    captured=packet['started_at']
    if not fresh(captured,context,max_age_hours=max_age_hours,clock=clock):raise MenufyContractError('detail_receipt_stale')
    return {'receipt':reference,'normalized':detailed,'task':task,'captured_at':captured,'finished_at':stamps[-1],'run_id':run,
            **({'origin':origin} if origin else {})}


def scan(work,catalog,context,*,max_age_hours=DEFAULT_MAX_AGE_HOURS,clock=None,cache=None):
    results={};rejected=[];cache={} if cache is None else cache
    for key in task_rows(catalog,context):
        entry=work['entries'].get(key,{})
        if entry.get('status')!='success':continue
        try:
            value=reusable(entry['receipt'],catalog,context,origin=entry.get('origin'),max_age_hours=max_age_hours,clock=clock,cache=cache)
            if value['task']['key']!=key:raise MenufyContractError('detail_binding_changed')
            results[key]=value
        except ERRORS as error:rejected.append({'key':key,'reason':getattr(error,'code',type(error).__name__)})
    return results,rejected


def validate_policy(mean=None,count=None,seed=None):
    if mean is not None and (isinstance(mean,bool) or not math.isfinite(mean) or mean<=0):raise ValueError('Invalid category mean')
    if count is not None and (type(count) is not int or count<=0):raise ValueError('Invalid category count')
    if mean is not None and count is not None:raise ValueError('Choose category count or mean')
    if seed is not None and type(seed) is not int:raise ValueError('Invalid sampling seed')


def select(work,tasks,visible,successful,*,context,inventory_reference,requested=(),mean=None,count=None,seed=None,clock=None):
    validate_policy(mean,count,seed);scope=context_key(context)
    if seed is None and (mean is not None or count is not None):seed=secrets.randbits(64)
    previous=work.get('selection',{})
    if previous and previous.get('context_key')!=scope:
        work.setdefault('batch_history',[]).append({**previous,'retired_reason':'context_changed'});previous={}
    available={k:v for k,v in tasks.items() if (v[0]['section_id'],v[0]['item_id']) in visible}
    eligible=[k for k in available if k not in successful and (not requested or tasks[k][0]['item_id'] in requested)]
    if set(requested)-{row['item_id'] for row,_ in tasks.values()}:raise MenufyContractError('selected_item_missing')
    def sample():
        if mean is None and count is None:return eligible
        groups={}
        for key in eligible:groups.setdefault(tasks[key][0]['section_id'],[]).append(key)
        return sample_categories(groups,mean=mean,count=count,rng=random.Random(seed))[0]
    plan=plan_batch(available,successful,sample,selected_keys=previous.get('selected_keys',()),deferred_keys=previous.get('deferred_keys',()))
    if plan['resumed']:
        previous['deferred_keys']=plan['deferred_keys'];work['selection']=previous
    else:
        if previous:work.setdefault('batch_history',[]).append({**previous,'deferred_keys':plan['previous_deferred_keys'],'retired_reason':'exhausted'})
        work['selection']={'batch_id':uuid.uuid4().hex,'context_key':scope,'selected_keys':plan['selected_keys'],
            'deferred_keys':plan['deferred_keys'],'inventory_reference':inventory_reference,
            'created_at':(clock or datetime.now(timezone.utc)).isoformat(),
            'mean_per_category':mean,'per_category':count,'sample_seed':seed,'requested_item_ids':list(requested)}
    return plan


def progress(catalog,context,selection,results,baseline=()):
    value=completion_summary(list(task_rows(catalog,context)),selection['selected_keys'],list(results),selection['deferred_keys'],inventory_validated=True)
    value.update(new_successful=len(set(results)-set(baseline)),reused_successful=len(set(results)&set(baseline)),
        batch_id=selection['batch_id'],worker_scope='persistent_batch',captured_pairs=len(results),
        inventory_pairs=value['inventory_tasks'])
    return value


def publication(catalog,context,run,evidence,pointers,inventory_ref,selection,results,baseline,max_age_hours,*,approval=None):
    result=copy.deepcopy(catalog);sections={s['section_id']:s for s in catalog['sections']}
    # Feedback can change without changing restaurant identity or invalidating option receipts.
    if approval:
        result['restaurant'].update(approval)
    for row in result['result']:
        value=results.get(detail_task(row,sections[row['section_id']],context)['key']) if row['detail_eligible'] else None
        if value:
            row.update(copy.deepcopy(value['normalized']),option_capture_status='success',option_receipt=value['receipt'])
            if value.get('origin'):row['option_origin']=value['origin']
        row.update(order_mode='pickup',order_mode_verified=True)
    complete=progress(catalog,context,selection,results,baseline)
    result.update(workflow_version=2,order_mode='pickup',order_mode_verified=True,context=context,
        status='complete' if complete['menu_complete'] else 'partial',complete=complete['menu_complete'],capture_run=run,
        evidence=evidence,inventory_proof=inventory_ref,discovery_observations=pointers,completion=complete,
        detail_batch=copy.deepcopy(selection),baseline_keys=sorted(baseline),max_age_hours=max_age_hours,
        detail_receipts={k:{'receipt':v['receipt'],**({'origin':v['origin']} if v.get('origin') else {})} for k,v in results.items()})
    result['inventory']['inventory_validated']=True
    return result


def validate_publication(capture,*,run_id=None,clock=None,max_age_hours=None):
    from menufy_capture_storage import read,validate_packet,validate_window
    context=validate_context(capture['context']);run=capture['capture_run'];run_id=run_id or run['run_id']
    age=capture['max_age_hours'];validate_age(age);cache={}
    inv=inventory(capture['inventory_proof'],cache=cache);catalog=inv['catalog'];identity=catalog['restaurant']
    if (run.get('run_id')!=run_id or inv['run_id']!=run_id or inv['context']!=context or run.get('status')!='success'
            or run.get('started_at')!=inv['value']['started_at']
            or run.get('backend')!='official-camoufox' or run.get('proxy_verified') is not True or run.get('cleanup_verified') is not True):
        raise MenufyContractError('invalid_capture_run')
    selection=capture['detail_batch'];tasks=task_rows(catalog,context)
    for field in ('selected_keys','deferred_keys'):
        keys=selection[field]
        if not isinstance(keys,list) or len(set(keys))!=len(keys):raise MenufyContractError('invalid_batch_keys')
    original=inventory(selection['inventory_reference'],cache=cache)
    if (selection['context_key']!=context_key(context) or original['context']!=context
            or not set(selection['selected_keys'])<=set(task_rows(original['catalog'],context))
            or not set(selection['deferred_keys'])<=set(selection['selected_keys'])):
        raise MenufyContractError('invalid_batch_keys')
    if not instant(original['finished_at'])<=instant(selection['created_at'])<=instant(run['finished_at']):
        raise MenufyContractError('invalid_batch_chronology')
    # Historical publication validity is replayed at its finish; current expiry
    # is a separate reader decision and never rewrites original timestamps.
    finish=instant(run['finished_at']);results={}
    if clock is not None and finish>clock:raise MenufyContractError('invalid_evidence_timeline')
    for key,entry in capture['detail_receipts'].items():
        value=reusable(entry['receipt'],catalog,context,origin=entry.get('origin'),max_age_hours=age,clock=finish,cache=cache)
        if key not in tasks or value['task']['key']!=key:raise MenufyContractError('detail_binding_changed')
        results[key]=value
    baseline=capture['baseline_keys']
    if len(baseline)!=len(set(baseline)) or set(baseline)!={k for k,v in results.items() if v['run_id']!=run_id}:
        raise MenufyContractError('invalid_batch_baseline')
    for key in set(results)-set(baseline):
        if results[key]['run_id']!=run_id:raise MenufyContractError('invalid_batch_baseline')
    evidence=capture['evidence']
    if any(evidence[k]!=inv['value']['evidence'][v] for k,v in [('initial_catalog','catalog'),('initial_rendered','rendered'),('backend','backend'),('egress','egress'),('identity','identity'),('fulfillment','fulfillment')]):
        raise MenufyContractError('inventory_proof_changed')
    if capture['discovery_observations']['initial']!=inv['value']['observation']:raise MenufyContractError('observation_binding_changed')
    final=read(evidence['final_catalog'],run_id);native=read(evidence['final_rendered'],run_id)
    if any(instant(v['finished_at'])>instant(final['context_before']['observed_at']) for v in results.values() if v['run_id']==run_id):
        raise MenufyContractError('invalid_evidence_timeline')
    validate_packet(final,identity,context,run_id,f"https://api.menufy.com/v1/locations/{identity['location_id']}/categories/all")
    validate_window(native,identity,context,run_id)
    final_catalog=parse_catalog(final['body'],identity)
    validate_rendered(final_catalog,native['snapshot'],context=context,observed_at=native['context_before']['observed_at'])
    observations.binding(capture['discovery_observations']['final'],final_catalog,context,evidence['final_catalog'],run_id)
    if not observations.same_inventory(catalog,final_catalog):raise MenufyContractError('inventory_changed_during_capture')
    stamps=[inv['finished_at']]
    for p in (final,native):stamps.extend((p['context_before']['observed_at'],p['started_at'],p['finished_at'],p['context_after']['observed_at']))
    stamps.append(run['finished_at'])
    times=[instant(t) for t in stamps]
    if times!=sorted(times):raise MenufyContractError('invalid_evidence_timeline')
    expected=publication(catalog,context,run,evidence,capture['discovery_observations'],capture['inventory_proof'],
                         selection,results,baseline,age,approval=inv.get('approval'))
    if expected!=capture:raise MenufyContractError('capture_normalization_mismatch')
    if clock is not None:
        limit=age if max_age_hours is None else max_age_hours
        if not fresh(inv['packet']['started_at'],context,max_age_hours=limit,clock=clock):raise MenufyContractError('inventory_evidence_stale')
        for value in results.values():
            if not fresh(value['captured_at'],context,max_age_hours=limit,clock=clock):raise MenufyContractError('detail_receipt_stale')
    return {'status':capture['status'],'captured_pairs':len(results),'inventory_pairs':len(tasks),'complete':capture['complete']}
