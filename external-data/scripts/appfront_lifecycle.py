"""Persistent AppFront queues, original-age receipts and scoped completion."""
from copy import deepcopy
from collections import Counter
from datetime import datetime,timezone
import math
import random
from zoneinfo import ZoneInfo

from appfront_contract import AppFrontError,digest,instant,detail_task,completion
from appfront_capture_storage import read,validate_packet
from appfront_data import parse_detail,INTERPRETATION_VERSION
from appfront_inventory_receipts import validate_inventory_document
from menu_detail_queue import sample_categories,plan_batch,resume_batch,capture_progress

DEFAULT_MAX_AGE_HOURS=24


def validate_age(value):
    if isinstance(value,bool)or not isinstance(value,(int,float))or not math.isfinite(value)or value<=0:raise AppFrontError('invalid_freshness_policy')
    return value


def product_context(context):
    result=deepcopy(context);result['scope']='explicit_items'
    return result


def task(item_id,context):return detail_task(item_id,product_context(context))


def tasks(inventory,scope):
    if scope not in ('explicit_items','ordinary_menu','ordinary_and_promotional'):raise AppFrontError('unsupported_scope')
    if not inventory['gate']['discovery_complete']:raise AppFrontError('incomplete_discovery')
    ordinary=inventory['evaluation']['ordinary_item_ids'];promotional=[]
    if scope=='ordinary_and_promotional':
        if not inventory['gate']['promotional_inventory_validated']:raise AppFrontError('incomplete_promotional_inventory')
        listed=set(inventory['gate']['listed_offer_ids'])
        promotional=sorted({ident for offer in inventory['evaluation']['offers']if offer['offer_id']in listed
                            for link in offer['product_links']for ident in link['item_ids']})
    ids=list(dict.fromkeys([*ordinary,*promotional]))
    mapping={task(i,inventory['catalog']['context'])['key']:{'item_id':i,'task':task(i,inventory['catalog']['context'])}for i in ids}
    return mapping,ordinary,promotional


def product_signature(product):
    return digest({k:product[k]for k in ('item_id','description','serving_sizes','visibility','category_id')})


def compatibility(inventory):
    result={'context':product_context(inventory['catalog']['context']),
            'inventory_time_basis':inventory['gate']['inventory_time_basis'],
            'inventory_local_date':instant(inventory['evaluation']['effective_at']).astimezone(ZoneInfo(inventory['catalog']['context']['timezone'])).date().isoformat(),
            'interpretation_version':inventory['catalog']['interpretation_version']}
    if inventory['catalog']['interpretation_version']>=4:
        result['temporary_unavailability_sha256']=digest(sorted(inventory['evaluation']['availability_current'].get('temporarilyUnavailablePosItems')or[]))
    return result


def reusable(unit,current,*,clock,max_age_hours,cache=None):
    validate_age(max_age_hours);cache={}if cache is None else cache
    max_age_hours=min(max_age_hours,validate_age(unit.get('max_age_hours',DEFAULT_MAX_AGE_HOURS)))
    if unit.get('unit_version')!=2:raise AppFrontError('legacy_detail_requires_revalidation')
    key=unit['inventory']['sha256']
    if key not in cache:
        document=read(unit['inventory'])
        cache[key]=validate_inventory_document(document,max_age_hours=max_age_hours,clock=clock)
    original=cache[key];ident=unit['item_id'];context=original['catalog']['context']
    inventory_age=(clock-instant(original['original_started_at'])).total_seconds()
    if inventory_age<0 or inventory_age>max_age_hours*3600:raise AppFrontError('inventory_evidence_stale')
    if compatibility(original)!=compatibility(current)or unit['compatibility']!=compatibility(original):raise AppFrontError('detail_context_changed')
    if (ident not in current['catalog']['products']or not current['catalog']['products'][ident]['branch_candidate']
            or unit['product_signature']!=product_signature(current['catalog']['products'][ident])):raise AppFrontError('detail_binding_changed')
    if unit['task']!=task(ident,context):raise AppFrontError('detail_task_changed')
    packet=validate_packet(read(unit['packet'],unit['run_id']),context,ident)
    runtime=read(unit['runtime'],unit['run_id']);egress=runtime.get('egress')or{}
    if runtime.get('backend')!='official-camoufox'or runtime.get('headless')is not False or egress.get('verified')is not True or egress.get('browser_sha256')==egress.get('direct_sha256'):
        raise AppFrontError('invalid_capture_runtime')
    from appfront_browser import native_observation
    for phase in ('native_before','native_after'):
        if native_observation(packet[phase]['raw_state'],original['identity'],context['schedule'])!=packet[phase]:raise AppFrontError('native_context_projection_mismatch')
    if instant(packet['started_at'])<instant(original['original_finished_at']):raise AppFrontError('detail_before_committed_inventory')
    age=(clock-instant(packet['started_at'])).total_seconds()
    if age<0 or age>max_age_hours*3600:raise AppFrontError('detail_receipt_stale')
    if unit['acquired_at']!=packet['finished_at']:raise AppFrontError('detail_original_age_changed')
    parsed=parse_detail(packet['body'],original['catalog'],ident,request_url=packet['requested_url'],
                        interpretation_version=original['catalog']['interpretation_version'])
    if unit['status']!=('success'if parsed['detail_supported']else'unsupported'):raise AppFrontError('detail_status_changed')
    return {'item_id':ident,'supported':parsed['detail_supported'],'detail':parsed,'run_id':unit['run_id'],
            'acquired_at':packet['finished_at'],'unit':deepcopy(unit)}


def scan(work,current,*,max_age_hours=DEFAULT_MAX_AGE_HOURS,clock=None):
    clock=clock or datetime.now(timezone.utc);results={};rejected=[];cache={}
    for key,unit in work.get('units',{}).items():
        try:
            value=reusable(unit,current,clock=clock,max_age_hours=max_age_hours,cache=cache)
            actual=task(value['item_id'],current['catalog']['context'])['key']
            if key!=actual:raise AppFrontError('detail_task_changed')
            results[key]=value
        except (OSError,ValueError,KeyError,TypeError)as error:rejected.append({'task_key':key,'reason':getattr(error,'code',type(error).__name__)})
    return results,rejected


def successful(results):return {k for k,v in results.items()if v['supported']}

def unsupported(results):return {k for k,v in results.items()if not v['supported']}


def select(work,inventory,results,*,scope,requested_ids=(),mean=None,count=None,seed=None):
    mapping,ordinary,promo=tasks(inventory,scope);context=inventory['catalog']['context'];good=successful(results);blocked=unsupported(results)
    selected=work.get('selection')or{};scope_key=digest({'context':compatibility(inventory),'scope':scope})
    if selected and selected.get('scope_key')!=scope_key:
        work.setdefault('batch_history',[]).append({**selected,'retired_reason':'context_or_scope_changed'});selected={}
    requested=list(dict.fromkeys(requested_ids))
    current_ids={v['item_id']for v in mapping.values()}
    if not selected and any(i not in current_ids for i in requested):raise AppFrontError('selected_item_not_in_scope')
    categories={}
    for key,row in mapping.items():categories.setdefault(inventory['catalog']['products'][row['item_id']]['category_id'],[]).append(key)
    def sample():
        if requested:return [task(i,context)['key']for i in requested if i in current_ids]
        return sample_categories(categories,good|blocked,mean=mean,count=count,rng=random.Random(seed))[0]
    plan=plan_batch(mapping,good|blocked,sample,selected_keys=selected.get('selected_keys',()),deferred_keys=selected.get('deferred_keys',()))
    if not plan['resumed']and selected:work.setdefault('batch_history',[]).append({**selected,'retired_reason':'batch_finished_or_deferred'})
    work['selection']={'scope_key':scope_key,'scope':scope,'batch_id':selected.get('batch_id')if plan['resumed']else digest({'scope':scope_key,'seed':seed,'previous':len(work.get('batch_history',[])),'selected':plan['selected_keys']}),
        'selected_keys':plan['selected_keys'],'deferred_keys':plan['deferred_keys'],'blocked_keys':sorted(set(plan['selected_keys'])&blocked),
        'requested_item_ids':selected.get('requested_item_ids',requested)if plan['resumed']else requested,
        'mean_per_category':selected.get('mean_per_category',mean)if plan['resumed']else mean,
        'per_category':selected.get('per_category',count)if plan['resumed']else count,'seed':selected.get('seed',seed)if plan['resumed']else seed}
    return plan,mapping


def summarize(inventory,selection,results,*,scope,latest_attempt_valid=True):
    mapping,ordinary,promo=tasks(inventory,scope);good=successful(results);blocked=unsupported(results)
    successful_ids=[mapping[k]['item_id']for k in good if k in mapping]
    selected=selection.get('selected_keys',[])
    if selection.get('requested_item_ids'):selected=[task(i,inventory['catalog']['context'])['key']for i in selection['requested_item_ids']]
    selected_ids=[mapping[k]['item_id']for k in selected if k in mapping]
    value=completion(ordinary_ids=ordinary,promotional_ids=promo,selected_ids=selected_ids,successful_ids=successful_ids,
        discovery_complete=inventory['gate']['discovery_complete'],promotional_inventory_complete=inventory['gate']['promotional_inventory_validated']and scope=='ordinary_and_promotional',
        context_verified=inventory['catalog']['context']['schedule']['kind']!='preview',latest_attempt_valid=latest_attempt_valid)
    requested_basis=inventory['gate']['requested_time_inventory_verified']
    value.update(actual_time_ordinary_menu_complete=value['ordinary_menu_complete']if inventory['gate']['inventory_time_basis']=='actual_observation_time'else False,
        requested_time_menu_complete=value['ordinary_menu_complete']and requested_basis,
        complete=value['ordinary_menu_complete']and requested_basis and (scope!='ordinary_and_promotional'or value['promotional_complete']),
        restaurant_complete=False,inventory_time_basis=inventory['gate']['inventory_time_basis'],requested_time_inventory_verified=requested_basis,
        unsupported_items=len(blocked&mapping.keys()),pending_items=len(mapping.keys()-good-blocked),
        raw_saved_items=len(results),progress=capture_progress(selected,good),
        deferred_items=len(selection.get('deferred_keys',[])),supported_scope=scope,promotional_coverage_requested=scope=='ordinary_and_promotional')
    return value


def validate_batch_publication(value,*,run_id=None,clock=None,max_age_hours=DEFAULT_MAX_AGE_HOURS):
    if value.get('workflow_version')!=2 or value.get('platform')!='appfront':raise AppFrontError('unsupported_capture_workflow')
    run=value['capture_run'];clock=clock or datetime.now(timezone.utc)
    if run_id and run['run_id']!=run_id:raise AppFrontError('capture_run_mismatch')
    if not run.get('cleanup_verified')or run.get('backend')!='official-camoufox'or not run.get('proxy_verified'):raise AppFrontError('invalid_capture_runtime')
    document=read(value['inventory_evidence'],run['run_id']);inventory=validate_inventory_document(document,max_age_hours=max_age_hours,clock=clock)
    if value['context']!=inventory['catalog']['context']:raise AppFrontError('publication_context_mismatch')
    latest=validate_packet(read(value['evidence']['post_catalog'],run['run_id']),value['context'])
    from appfront_data import parse_catalog
    final=parse_catalog(latest['body'],value['context'],request_url=latest['requested_url'],interpretation_version=value['interpretation_version'])
    if final['inventory_version']!=inventory['catalog']['inventory_version']:raise AppFrontError('inventory_changed_during_capture')
    post_native=read(value['evidence']['post_native'],run['run_id'])
    mounted_key=lambda rows:Counter((r['sectionId'],r['name'],r.get('text'))for r in rows)
    if mounted_key(post_native['cards'])!=mounted_key(inventory['native']['cards']):raise AppFrontError('native_inventory_changed')
    if (value['inventory_version']!=inventory['catalog']['inventory_version']or value['products']!=inventory['catalog']['products']
            or value['result']!=inventory['catalog']['result']or value['offers']!=inventory['evaluation']['offers']
            or value['popularity']!=inventory['popularity']or value['coverage']!=inventory['gate']):raise AppFrontError('publication_projection_mismatch')
    work={'units':value['detail_receipts']};results,rejected=scan(work,inventory,max_age_hours=max_age_hours,clock=clock)
    if rejected:
        reasons={r['reason']for r in rejected}
        if reasons<={'detail_receipt_stale','inventory_evidence_stale'}:raise AppFrontError('detail_receipt_stale')
        raise AppFrontError('publication_detail_rejected')
    expected=summarize(inventory,value['selection'],results,scope=value['context']['scope'])
    if value['completion']!=expected or value['details']!={v['item_id']:v['detail']for v in results.values()}:raise AppFrontError('publication_projection_mismatch')
    return value
