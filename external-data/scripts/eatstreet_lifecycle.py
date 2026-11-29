"""EatStreet receipt validation and persistent batches using shared primitives."""
from __future__ import annotations
import copy
from datetime import datetime, timezone, timedelta
import json
import random
import uuid
from menu_capture_storage import read_artifact
from menu_detail_queue import plan_batch, sample_categories, resume_batch, capture_progress
from eatstreet_contract import *
from eatstreet_data import parse_restaurant, parse_catalog, parse_options, raw_menu

def now(): return datetime.now(timezone.utc).isoformat()

def read(reference):
    try:
        value=json.loads(read_artifact(reference))
        if isinstance(value,dict) and 'source_body' in value and 'requested_url' in value:
            content=read_artifact(value['source_body'])
            if value.get('body_sha256')!=__import__('hashlib').sha256(content).hexdigest():raise ValueError('body hash mismatch')
            if 'body' in value and value['body'].encode('utf-8')!=content:raise ValueError('conflicting body storage')
            value['body']=content.decode('utf-8')
        return value
    except (ValueError,OSError): raise EatStreetError('damaged_evidence') from None

def source_bytes(reference):
    try:return read_artifact(reference)
    except (ValueError,OSError):raise EatStreetError('damaged_evidence') from None

def validate_age(hours):
    import math
    if type(hours) not in (int,float) or not math.isfinite(hours) or hours<=0: raise EatStreetError('invalid_freshness_policy')

def fresh(stamp, max_age_hours, clock=None):
    validate_age(max_age_hours);clock=clock or datetime.now(timezone.utc)
    age=clock-instant(stamp)
    return timedelta(0)<=age<=timedelta(hours=max_age_hours)

def binding(product):
    return digest({'id':product['id'],'restaurant_id':product['restaurant_id'],'raw':product['raw'],'categories':product['category_ids']})

def receipt(reference, catalog, context, *, max_age_hours, clock=None):
    r=read(reference)
    if r.get('kind')!='eatstreet_detail' or r.get('context')!=validate_context(context): raise EatStreetError('incompatible_receipt_context')
    product=next((p for p in catalog['items'] if p['id']==r.get('product_id')),None)
    if product is None or r.get('binding')!=binding(product): raise EatStreetError('incompatible_product_binding')
    original_restaurant=read(r['restaurant']);original_menu=read(r['inventory'])
    original_ident=parse_restaurant(response_body(original_restaurant,endpoint(context,'restaurant'),'restaurant'),context['source_url'],context['restaurant_id'])
    original_catalog=parse_catalog(response_body(original_menu,endpoint(context,'menu'),'menu'),original_ident)
    original_product=next((p for p in original_catalog['items'] if p['id']==product['id']),None)
    if original_product is None or binding(original_product)!=r['binding']:raise EatStreetError('original_product_binding_mismatch')
    wrapper=read(r['response']);body=response_body(wrapper,endpoint(context,'options',product['id']),'options')
    if r.get('body_sha256')!=__import__('hashlib').sha256(wrapper['body'].encode()).hexdigest(): raise EatStreetError('damaged_source_hash')
    if r.get('body'):
        if source_bytes(r['body'])!=wrapper['body'].encode():raise EatStreetError('damaged_source_hash')
    verify_fulfillment(context,read(r['before']),read(r['after']),started_at=wrapper['started_at'],finished_at=wrapper['finished_at'])
    verify_fulfillment(context,read(r['inventory_before']),read(r['after']),started_at=original_menu['started_at'],finished_at=wrapper['finished_at'])
    if not fresh(wrapper['started_at'],max_age_hours,clock): raise EatStreetError('expired_receipt')
    parsed=parse_options(body,product)
    if not parsed['supported']: raise EatStreetError('unsupported_detail_rules')
    if parsed!=r.get('normalized'): raise EatStreetError('normalized_receipt_mismatch')
    return {'product_id':product['id'],'reference':reference,'normalized':parsed,'acquired_at':wrapper['started_at']}

def scan(work,catalog,context,*,max_age_hours,clock=None):
    results={};rejected=[]
    for key,entry in work.get('entries',{}).items():
        refs=([entry['receipt']] if entry.get('receipt') else [])+list(reversed(entry.get('history',[])))
        for ref in refs:
            try:
                result=receipt(ref,catalog,context,max_age_hours=max_age_hours,clock=clock)
                if result['product_id']!=key:raise EatStreetError('wrong_receipt_product')
                results[key]=result;break
            except (EatStreetError,KeyError,TypeError) as e: rejected.append({'key':key,'reason':getattr(e,'code','invalid_receipt')})
    return results,rejected

def select(work,catalog,results,*,requested=(),count=None,mean=None,seed=None,context=None):
    visible=[p['id'] for p in catalog['items']]
    old=work.get('selection',{})
    if context is not None and old and old.get('context')!=context:
        archived=copy.deepcopy(old);archived['stop_reason']='incompatible_fulfillment_context'
        work.setdefault('selection_history',[]).append(archived)
        work.pop('selection',None);old={}
    if old:
        retained=resume_batch(old.get('selected_keys',()),visible,results,old.get('deferred_keys',()))
        # Persist disappearance in the committed batch before considering a
        # later sample; the shared planner retires it only when pending is empty.
        if retained['deferred_keys']:
            old.update(retained)
    missing=set(requested)-set(visible)
    historical=set(old.get('selected_keys',()))|{key for batch in work.get('selection_history',[]) for key in batch.get('selected_keys',())}
    if missing-historical:raise EatStreetError('requested_product_not_in_inventory')
    categories={c['id']:c['item_ids'] for c in catalog['categories'] if not c.get('metadata_only')}
    def sample():
        if requested:return [key for key in dict.fromkeys(requested) if key in visible]
        if mean is None and count is None:raise EatStreetError('explicit_selection_required')
        return sample_categories(categories,results,mean=mean,count=count,rng=random.Random(seed))[0]
    plan=plan_batch(visible,results,sample,selected_keys=old.get('selected_keys',()),deferred_keys=old.get('deferred_keys',()))
    if not plan['resumed']:
        if old:work.setdefault('selection_history',[]).append(copy.deepcopy(old))
        work['selection']={'batch_id':uuid.uuid4().hex,'committed_at':now(),'context':copy.deepcopy(context or catalog['restaurant']['source_url']),**plan}
    else:work['selection'].update(plan)
    return plan

def progress(catalog,selection,results):
    ids={p['id'] for p in catalog['items']};supported=ids&set(results)
    selected=resume_batch(selection.get('selected_keys',()),ids,supported,selection.get('deferred_keys',()))
    active=set(selected['selected_keys'])-set(selected['deferred_keys'])
    batch=capture_progress(active,supported)
    return {'successful':len(supported),'inventory_products':len(ids),'pending_products':len(ids-supported),
            'supported_product_ids':sorted(supported),'batch_complete':batch['complete'],
            'selected_batch':batch,'deferred_product_ids':selected['deferred_keys'],
            'served_menu_complete':bool(ids) and ids==supported,'restaurant_complete':False}

def validate_publication(capture,*,clock=None,max_age_hours=None,run_id=None):
    if capture.get('schema_version')!=1 or capture.get('platform')!='eatstreet':raise EatStreetError('invalid_publication')
    context=validate_context(capture['context']);run=capture['run']
    if run_id is not None and run['run_id']!=run_id:raise EatStreetError('wrong_run')
    if not run.get('cleanup_verified') or not run.get('proxy_verified') or run.get('backend')!='official-camoufox':raise EatStreetError('runtime_unverified')
    evidence=capture['evidence'];initial=read(evidence['initial_menu']);final=read(evidence['final_menu']);restaurant=read(evidence['restaurant'])
    ident=parse_restaurant(response_body(restaurant,endpoint(context,'restaurant'),'restaurant'),context['source_url'],context['restaurant_id'])
    first=parse_catalog(response_body(initial,endpoint(context,'menu'),'menu'),ident)
    last=parse_catalog(response_body(final,endpoint(context,'menu'),'menu'),ident)
    if first['inventory_signature']!=last['inventory_signature']:raise EatStreetError('inventory_drift')
    age=max_age_hours if max_age_hours is not None else capture['max_age_hours']
    if not fresh(initial['started_at'],age,clock) or not fresh(final['started_at'],age,clock):raise EatStreetError('expired_inventory')
    if capture.get('status')=='preview':
        if capture.get('fulfillment_verified') is not False or capture.get('complete') is not False or capture.get('receipts'):
            raise EatStreetError('invalid_preview_completion')
        if capture.get('completion',{}).get('successful')!=0 or capture.get('completion',{}).get('served_menu_complete') is not False:
            raise EatStreetError('invalid_preview_completion')
        if capture.get('completion')!=progress(first,capture['selection'],{}):raise EatStreetError('invalid_preview_completion')
        before=read(evidence['before']);after=read(evidence['after'])
        if before.get('context')!=context or after.get('context')!=context:raise EatStreetError('incompatible_preview_context')
        parsed_details={}
        for pid,ref in capture.get('preview_details',{}).items():
            r=read(ref);product=next((p for p in first['items'] if p['id']==pid),None)
            if r.get('context')!=context or r.get('product_id')!=pid:raise EatStreetError('incompatible_preview_context')
            if product is None or r.get('binding')!=binding(product):raise EatStreetError('incompatible_product_binding')
            packet=read(r['response']);body=response_body(packet,endpoint(context,'options',pid),'options')
            if r.get('body_sha256')!=__import__('hashlib').sha256(packet['body'].encode()).hexdigest() or source_bytes(r['body'])!=packet['body'].encode():
                raise EatStreetError('damaged_source_hash')
            for name in ('before','after'):
                if read(r[name]).get('context')!=context:raise EatStreetError('incompatible_preview_context')
            parsed_details[pid]=parse_options(body,product)
            if parsed_details[pid]!=r['normalized']:raise EatStreetError('normalized_receipt_mismatch')
            if not fresh(packet['started_at'],age,clock):raise EatStreetError('expired_receipt')
        projected=raw_menu(first,parsed_details,fulfillment_verified=False)
        if any(capture.get(k)!=v for k,v in projected.items()):raise EatStreetError('normalized_menu_mismatch')
        return {}
    verify_fulfillment(context,read(evidence['before']),read(evidence['after']),started_at=initial['started_at'],finished_at=final['finished_at'])
    results={}
    for pid,ref in capture['receipts'].items():
        results[pid]=receipt(ref,first,context,max_age_hours=age,clock=clock)
        if results[pid]['product_id']!=pid:raise EatStreetError('wrong_receipt_product')
    expected=progress(first,capture['selection'],results)
    if expected!=capture['completion'] or capture['complete']!=expected['served_menu_complete']:raise EatStreetError('invalid_completion')
    projected=raw_menu(first,{k:v['normalized'] for k,v in results.items()},fulfillment_verified=True)
    if any(capture.get(k)!=v for k,v in projected.items()):raise EatStreetError('normalized_menu_mismatch')
    return results
