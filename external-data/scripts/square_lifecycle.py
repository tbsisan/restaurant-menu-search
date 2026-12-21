"""Square bulk receipts, conservative reuse and scoped completion.

Every invocation rereads the expanded catalog: this source has no demonstrated
whole-catalog revision token. Reuse avoids repeating valid availability work and
retains original detail receipts after their data matches the fresh inventory.
"""
from copy import deepcopy
from datetime import datetime,timezone
import math
import uuid
from zoneinfo import ZoneInfo

from menu_capture_storage import read_artifact
from menu_detail_queue import plan_batch
from square_contract import SquareContractError,bulk_task,completion_summary
from square_data import CURRENT_PARSER_REVISION,decode_source,parse_categories,parse_item_availability,assemble_catalog
from square_capture_storage import read,validate_runtime,validate_packet,descriptor,parse_catalog_unit
import square_observation_history as observations

DEFAULT_MAX_AGE_HOURS=24.
ERRORS=(OSError,ValueError,KeyError,TypeError,AttributeError,StopIteration)


def instant(value):
    stamp=datetime.fromisoformat(value)
    if stamp.utcoffset() is None:raise SquareContractError('invalid_evidence_timeline')
    return stamp


def validate_age(value):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or value<=0:
        raise ValueError('Receipt age must be finite and positive')


def fresh(stamp,context,*,max_age_hours=DEFAULT_MAX_AGE_HOURS,clock=None):
    validate_age(max_age_hours);clock=clock or datetime.now(timezone.utc)
    return (0<=(clock-instant(stamp)).total_seconds()<=max_age_hours*3600
        and clock.astimezone(ZoneInfo(context['timezone'])).date().isoformat()==context['capture_date']
        and (context['schedule']['kind']!='scheduled' or clock<instant(context['schedule']['requested_for'])))


def run_for(reference):
    value=decode_source(read_artifact(reference))
    if value.get('platform')!='square' or type(value.get('schema_version')) is not int or value['schema_version']!=1 or not isinstance(value.get('run_id'),str):
        raise SquareContractError('invalid_artifact_run_binding')
    return value['run_id']


def checked_unit(reference,proof,run_id,categories):
    unit=read(reference,run_id);task=unit['task'];packet=validate_packet(unit['packet'],task,proof,run_id)
    if task['kind']=='categories':parsed=parse_categories(packet['body'],proof['context'],effective_ready_at=proof['effective_ready_at'])
    elif task['kind']=='catalog_page':
        parsed=parse_catalog_unit(unit,packet,proof,run_id,categories)
        if parsed['pagination']['current_page']!=task['page'] or parsed['pagination']['per_page']!=task['per_page']:
            raise SquareContractError('pagination_request_mismatch')
    else:parsed=parse_item_availability(packet['body'],proof['context'],effective_ready_at=proof['effective_ready_at'],product_ids=task['product_ids'])
    actual,complete=descriptor(task,packet,unit['packet'],parsed,run_id)
    if observations.digest(actual)!=observations.digest(unit['descriptor']) or unit['coverage_complete'] is not complete:
        raise SquareContractError('unit_receipt_mismatch')
    finished=packet['finished_at']
    for detail in unit.get('details',[]):
        for ref in [detail['product'],*detail['skus']]:
            extra=read(ref,run_id)
            if instant(extra['started_at'])<instant(finished):raise SquareContractError('invalid_detail_timeline')
            finished=extra['finished_at']
    return {'task':task,'parsed':parsed,'packet':packet,'complete':complete,'receipt':reference,'run_id':run_id,
            'captured_at':packet['started_at'],'finished_at':finished}


def inventory(reference,*,cache=None):
    token=reference['sha256']
    if cache is not None and token in cache:return cache[token]
    run=run_for(reference);value=read(reference,run)
    if value.get('kind')!='catalog_inventory':raise SquareContractError('missing_inventory_proof')
    proof=validate_runtime(value['evidence'],run);categories=None;pages=[];units={};refs=value['references']
    if instant(value['started_at'])>instant(value['finished_at']):raise SquareContractError('invalid_evidence_timeline')
    if not isinstance(refs,list) or not refs:raise SquareContractError('missing_inventory_proof')
    for ref in refs:
        u=checked_unit(ref,proof,run,categories);task=u['task']
        if task['key'] in units:raise SquareContractError('duplicate_worker_units')
        if task['kind']=='categories':
            if categories is not None or pages:raise SquareContractError('invalid_inventory_order')
            categories=u['parsed']
        elif task['kind']=='catalog_page':
            if categories is None:raise SquareContractError('invalid_inventory_order')
            pages.append(u['parsed'])
        else:raise SquareContractError('invalid_inventory_unit')
        if instant(u['finished_at'])>instant(value['finished_at']):raise SquareContractError('invalid_evidence_timeline')
        units[task['key']]=u
    catalog=assemble_catalog(pages,proof['identity'],categories,location_settings=proof['location'])
    result={'value':value,'catalog':catalog,'categories':categories,'units':units,'proof':proof,'run_id':run,
            'reference':reference,'finished_at':max(u['finished_at'] for u in units.values())}
    if cache is not None:cache[token]=result
    return result


def item_fingerprint(catalog,ids):
    rows={row['item_id']:row for row in catalog['result']}
    if not set(ids)<=set(rows):raise SquareContractError('receipt_items_disappeared')
    return observations.digest([rows[k] for k in sorted(ids)])


def current_projection(inv):
    """Keep historical decoding stable; requeue data changed by a newer parser."""
    for value in inv['units'].values():
        if value['task']['kind']!='catalog_page':continue
        unit=read(value['receipt'],inv['run_id'])
        if unit.get('parser_revision',1)>=CURRENT_PARSER_REVISION:continue
        try:
            current=parse_catalog_unit({**unit,'parser_revision':CURRENT_PARSER_REVISION},value['packet'],inv['proof'],inv['run_id'],inv['categories'])
        except ERRORS:return False
        if observations.digest(current)!=observations.digest(value['parsed']):return False
    return True


def reusable(entry,current,*,max_age_hours=DEFAULT_MAX_AGE_HOURS,clock=None,cache=None):
    old=inventory(entry['inventory'],cache=cache);proof=old['proof'];now=clock or datetime.now(timezone.utc)
    if (proof['context']!=current['proof']['context'] or proof['effective_ready_at']!=current['proof']['effective_ready_at']
            or observations.digest(proof['identity'])!=observations.digest(current['proof']['identity'])
            or observations.digest(proof['location'])!=observations.digest(current['proof']['location'])
            or observations.digest(old['categories'])!=observations.digest(current['categories'])):
        raise SquareContractError('receipt_context_or_categories_changed')
    unit=checked_unit(entry['receipt'],proof,old['run_id'],old['categories']);task=unit['task']
    if not fresh(unit['captured_at'],proof['context'],max_age_hours=max_age_hours,clock=now) or instant(unit['finished_at'])>now:
        raise SquareContractError('bulk_receipt_stale')
    if task['kind']=='catalog_page':
        other=current['units'].get(task['key'])
        if not other or observations.digest(unit['parsed'])!=observations.digest(other['parsed']):raise SquareContractError('receipt_inventory_changed')
        if not any(ref==entry['receipt'] for ref in old['value']['references']):raise SquareContractError('receipt_inventory_binding_changed')
    elif task['kind']=='availability_batch':
        if instant(unit['captured_at'])<instant(old['finished_at']):raise SquareContractError('invalid_evidence_timeline')
        if item_fingerprint(old['catalog'],task['product_ids'])!=item_fingerprint(current['catalog'],task['product_ids']):
            raise SquareContractError('receipt_inventory_changed')
    else:raise SquareContractError('unsupported_reuse_kind')
    return {**unit,'inventory':entry['inventory']}


def scan(work,current,*,max_age_hours=DEFAULT_MAX_AGE_HOURS,clock=None,cache=None):
    results={};rejected=[];cache={} if cache is None else cache
    for key,entry in work.get('bulk_entries',{}).items():
        try:
            value=reusable(entry,current,max_age_hours=max_age_hours,clock=clock,cache=cache)
            if value['task']['key']!=key:raise SquareContractError('checkpoint_task_binding_mismatch')
            results[key]=value
        except ERRORS as error:rejected.append({'key':key,'reason':getattr(error,'code',type(error).__name__)})
    return results,rejected


def availability_tasks(current,batch_size):
    if type(batch_size) is not int or not 1<=batch_size<=100:raise SquareContractError('invalid_availability_batch_size')
    ids=sorted(row['item_id'] for row in current['catalog']['result']);proof=current['proof']
    return [bulk_task(proof['context'],'availability_batch',effective_ready_at=proof['effective_ready_at'],product_ids=ids[i:i+batch_size]) for i in range(0,len(ids),batch_size)]


def selection_scope(current,tasks):
    return observations.digest({'context':current['proof']['context'],'ready_at':current['proof']['effective_ready_at'],
        'inventory':observations.discovery_signature(current['catalog']),'tasks':tasks})


def select(work,current,tasks,successful,*,clock=None):
    scope=selection_scope(current,tasks)
    previous=work.get('selection') or {}
    if previous and previous['scope']!=scope:
        missing=set(previous['selected_keys'])-{t['key'] for t in tasks}
        work.setdefault('batch_history',[]).append({**previous,'deferred_keys':sorted(set(previous['deferred_keys'])|missing),
            'retired_reason':'inventory_or_context_changed'});previous={}
    keys=[t['key'] for t in tasks]
    plan=plan_batch(keys,successful,lambda:[k for k in keys if k not in successful],
        selected_keys=previous.get('selected_keys',()),deferred_keys=previous.get('deferred_keys',()))
    if plan['resumed']:previous['deferred_keys']=plan['deferred_keys'];selection=previous
    else:
        if previous:work.setdefault('batch_history',[]).append({**previous,'retired_reason':'exhausted'})
        selection={'batch_id':uuid.uuid4().hex,'scope':scope,'selected_keys':plan['selected_keys'],
            'deferred_keys':plan['deferred_keys'],'created_at':(clock or datetime.now(timezone.utc)).isoformat()}
    work['selection']=selection
    return plan


def progress(current,results,tasks,selection,*,verified=False):
    catalog=current['catalog'];proof=current['proof'];units=current['units'];page=next(u['task'] for u in units.values() if u['task']['kind']=='catalog_page')
    expected=[bulk_task(proof['context'],'categories',effective_ready_at=proof['effective_ready_at'])]
    expected += [bulk_task(proof['context'],'catalog_page',effective_ready_at=proof['effective_ready_at'],page=i,per_page=page['per_page'])
                 for i in range(1,catalog['inventory']['source_total_pages']+1)]
    expected+=tasks;actual={t['key'] for t in expected}
    good={k for k,v in units.items() if v['complete']}
    good.update(k for k,v in results.items() if k in actual and v['complete'])
    selected=list(units)+[k for k in selection['selected_keys'] if k in actual and k not in selection['deferred_keys']]
    value=completion_summary(expected,selected,sorted(good),inventory_validated=catalog['inventory']['source_pagination_complete'],
        relations_validated=catalog['inventory']['parsed_details_complete'],context_verified=True,latest_attempt_valid=verified)
    rows=catalog['result'];fresh_details={}
    for key,u in units.items():
        if u['task']['kind']=='catalog_page':
            original=results.get(key,u)
            for row in u['parsed']['result']:
                if row['options_captured']:fresh_details[row['item_id']]=original['run_id']
    available=set()
    for t in tasks:
        if t['key'] in results:available.update(t['product_ids'])
    value.update(worker_scope='resumable_bulk_catalog',inventory_items=catalog['inventory']['source_total_products'],
        successful=len(fresh_details),pending_items=catalog['inventory']['source_total_products']-len(fresh_details),
        new_successful=sum(run==current['run_id'] for run in fresh_details.values()),
        reused_successful=sum(run!=current['run_id'] for run in fresh_details.values()),
        availability_checked=len(available),pending_availability=len(rows)-len(available),
        active_batch_items=len(set(selection['selected_keys'])-set(selection['deferred_keys'])),
        active_batch_pending=len(set(selection['selected_keys'])-set(selection['deferred_keys'])-set(results)),batch_id=selection['batch_id'])
    return value


def publication(initial,final,results,tasks,selection,run,pointers,max_age_hours):
    if observations.discovery_signature(initial['catalog'])!=observations.discovery_signature(final['catalog']):
        raise SquareContractError('inventory_changed_during_capture')
    pages=[u['parsed'] for u in final['units'].values() if u['task']['kind']=='catalog_page']
    batches=[results[t['key']]['parsed'] for t in tasks if t['key'] in results]
    result=assemble_catalog(pages,final['proof']['identity'],final['categories'],availability_batches=batches,location_settings=final['proof']['location'])
    value=progress(initial,results,tasks,selection,verified=True)
    result.update(workflow_version=2,status='complete' if value['menu_complete'] else 'partial',complete=value['menu_complete'],
        capture_run=run,order_mode='pickup',order_mode_verified=True,completion=value,max_age_hours=max_age_hours,
        inventory_proof=initial['reference'],final_inventory_proof=final['reference'],detail_batch=deepcopy(selection),
        availability_batch_size=max(len(t['product_ids']) for t in tasks),discovery_observations=pointers,
        bulk_receipts={k:{'receipt':v['receipt'],'inventory':v.get('inventory',initial['reference'])} for k,v in results.items()},
        evidence={**initial['value']['evidence'],'initial':initial['value']['references'],'final':final['value']['references']},
        coverage={'scope':'pickup_catalog_at_verified_time','location_id':result['restaurant']['location_id'],
            'effective_ready_at':result['effective_ready_at'],'captured_pages':result['inventory']['captured_pages'],
            'source_total_pages':result['inventory']['source_total_pages'],
            'unverified':['other_modes','other_locations','other_service_times','other_storefront_formats']})
    for row in result['result']:row.update(order_mode='pickup',order_mode_verified=True)
    result['inventory']['inventory_validated']=result['inventory']['source_pagination_complete']
    return result


def validate_publication(capture,*,run_id=None,clock=None,max_age_hours=None):
    run=capture['capture_run'];run_id=run_id or run['run_id'];cache={};finish=instant(run['finished_at']);age=capture['max_age_hours'];validate_age(age)
    if (run['run_id']!=run_id or run.get('status')!='success' or run.get('backend')!='official-camoufox'
            or run.get('proxy_verified') is not True or run.get('cleanup_verified') is not True
            or instant(run['started_at'])>finish or clock is not None and finish>clock):raise SquareContractError('invalid_capture_run')
    initial=inventory(capture['inventory_proof'],cache=cache);final=inventory(capture['final_inventory_proof'],cache=cache)
    if (initial['run_id']!=run_id or final['run_id']!=run_id or initial['proof']!=final['proof']
            or instant(initial['finished_at'])>instant(final['finished_at'])
            or instant(final['finished_at'])>finish):raise SquareContractError('inventory_binding_changed')
    for inv in (initial,final):
        if not instant(run['started_at'])<=instant(inv['value']['started_at'])<=instant(inv['value']['finished_at'])<=finish:
            raise SquareContractError('invalid_evidence_timeline')
    if any(not fresh(u['captured_at'],inv['proof']['context'],max_age_hours=age,clock=finish) for inv in (initial,final) for u in inv['units'].values()):
        raise SquareContractError('inventory_evidence_stale')
    results={}
    for key,entry in capture['bulk_receipts'].items():
        value=reusable(entry,initial,max_age_hours=age,clock=finish,cache=cache)
        if key!=value['task']['key']:raise SquareContractError('receipt_task_binding_changed')
        results[key]=value
    tasks=availability_tasks(initial,capture['availability_batch_size']);allowed=set(initial['units'])|{t['key'] for t in tasks}
    if not set(results)<=allowed:raise SquareContractError('unexpected_bulk_receipts')
    selection=capture['detail_batch']
    if selection['scope']!=selection_scope(initial,tasks) or instant(selection['created_at'])>finish:
        raise SquareContractError('invalid_batch_binding')
    for field in ('selected_keys','deferred_keys'):
        values=selection[field]
        if not isinstance(values,list) or len(values)!=len(set(values)):raise SquareContractError('invalid_batch_keys')
    if not set(selection['deferred_keys'])<=set(selection['selected_keys']) or not set(selection['selected_keys'])<={t['key'] for t in tasks}:
        raise SquareContractError('invalid_batch_keys')
    for phase,inv in [('initial',initial),('final',final)]:
        observations.validate_pointer(capture['discovery_observations'][phase],inv['catalog'],inv['proof']['context'],inv['value']['references'],run_id,phase)
    expected=publication(initial,final,results,tasks,selection,run,capture['discovery_observations'],age)
    if observations.digest(expected)!=observations.digest(capture):raise SquareContractError('capture_evidence_mismatch')
    if clock is not None:
        if not all(current_projection(inv) for inv in (initial,final)):raise SquareContractError('parser_evidence_stale')
        effective=min(age,max_age_hours if max_age_hours is not None else age)
        for inv in (initial,final):
            if any(not fresh(u['captured_at'],inv['proof']['context'],max_age_hours=effective,clock=clock) for u in inv['units'].values()):
                raise SquareContractError('inventory_evidence_stale')
        for entry in capture['bulk_receipts'].values():reusable(entry,initial,max_age_hours=effective,clock=clock,cache=cache)
    return capture
