"""Hashed Blizzfull receipts, pure queue planning and publication validation."""
from copy import deepcopy
from pathlib import Path
import json,random,uuid
from blizzfull_contract import *
from blizzfull_data import *
from menu_capture_storage import atomic_json,atomic_write,read_artifact
from menu_detail_queue import plan_batch,resume_batch,sample_categories,capture_progress

class Store:
    def __init__(self,output,run_id):self.root=Path(output).parent/(Path(output).stem+'-raw');self.run_id=run_id
    def save(self,label,value):
        v=deepcopy(value)
        if isinstance(v,dict) and isinstance(v.get('body'),str):
            content=v.pop('body').encode();sha=hashlib.sha256(content).hexdigest();p=self.root/'bodies'/(sha+'.source')
            if p.exists():
                if p.read_bytes()!=content:raise BlizzfullError('damaged_body_pool')
                ref={'path':str(p.resolve()),'sha256':sha}
            else:ref=atomic_write(p,content)
            v['source_body']=ref
        return atomic_json(self.root/self.run_id/(label+'-'+uuid.uuid4().hex[:8]+'.json'),v)
def read(ref):
    try:
        v=json.loads(read_artifact(ref))
        if isinstance(v,dict) and 'source_body' in v:v['body']=read_artifact(v['source_body']).decode()
        return v
    except (ValueError,OSError):raise BlizzfullError('damaged_evidence') from None

def catalog_from_packet(p,c):
    if p.get('requested_url')!=c['source_url']+'?orderType=take-out' or p.get('url')!=p.get('requested_url') or p.get('status')!=200 or str(p.get('content_type')or'').split(';')[0].lower()!='text/html':raise BlizzfullError('invalid_catalog_packet')
    instant(p['started_at']);instant(p['finished_at'])
    if instant(p['finished_at'])<instant(p['started_at']):raise BlizzfullError('invalid_acquisition_window')
    return parse_catalog(parse_document(p['body']),c['source_url'],c['restaurant_id'],c['location_id'])
def receipt(ref,catalog,context,age=24,clock=None):
    r=read(ref)
    if r.get('kind')!='blizzfull_detail' or r.get('context')!=validate_context(context):raise BlizzfullError('incompatible_receipt_context')
    p=next((i for i in catalog['items'] if i['id']==r.get('product_id')),None)
    if not p or not p['capture_eligible'] or binding(p)!=r.get('binding'):raise BlizzfullError('incompatible_product_binding')
    initial=read(r['inventory']);old=catalog_from_packet(initial,context);op=next((i for i in old['items'] if i['id']==p['id']),None)
    if not op or binding(op)!=r['binding']:raise BlizzfullError('original_product_binding_mismatch')
    packet=read(r['response']);detail=parse_detail(response_json(packet,detail_url(context,p['id'])),p)
    verify_fulfillment(context,read(r['before']),read(r['after']),started_at=packet['started_at'],finished_at=packet['finished_at'])
    verify_fulfillment(context,read(r['inventory_before']),read(r['after']),started_at=initial['started_at'],finished_at=packet['finished_at'])
    if not fresh(initial['started_at'],min(age,r['max_age_hours']),clock) or not fresh(packet['started_at'],min(age,r['max_age_hours']),clock):raise BlizzfullError('expired_receipt')
    if detail!=r.get('normalized') or not detail['supported']:raise BlizzfullError('unsupported_or_changed_detail')
    return {'reference':ref,'normalized':detail,'acquired_at':packet['started_at']}
def scan(work,catalog,context,age=24,clock=None):
    results={};rejected=[]
    for pid,entry in work.get('entries',{}).items():
        for ref in ([entry['receipt']] if entry.get('receipt') else [])+list(reversed(entry.get('history',[]))):
            try:results[pid]=receipt(ref,catalog,context,age,clock);break
            except (BlizzfullError,ValueError,KeyError,TypeError) as e:rejected.append({'id':pid,'reason':getattr(e,'code','invalid_receipt')})
    return results,rejected

def select(work,catalog,context,results,*,requested=(),count=None,mean=None,seed=None):
    ids=set(catalog['eligible_ids']);old=work.get('selection',{})
    if old and old.get('context')!=context:work.setdefault('selection_history',[]).append(deepcopy(old));old={}
    historical=set(old.get('selected_keys',[]))|{k for b in work.get('selection_history',[]) for k in b.get('selected_keys',[])}
    if set(requested)-ids-historical:raise BlizzfullError('requested_product_not_eligible')
    cats={c['id']:[i for i in c['item_ids'] if i in ids] for c in catalog['categories']}
    def sample():
        if requested:return [k for k in dict.fromkeys(requested) if k in ids]
        return sample_categories(cats,results,count=count,mean=mean,rng=random.Random(seed))[0]
    plan=plan_batch(ids,results,sample,selected_keys=old.get('selected_keys',[]),deferred_keys=old.get('deferred_keys',[]))
    if not plan['resumed']:
        if old:work.setdefault('selection_history',[]).append(deepcopy(old))
        work['selection']={'batch_id':uuid.uuid4().hex,'committed_at':now(),'context':deepcopy(context),**plan}
    else:work['selection']={**old,**plan}
    return plan

def progress(catalog,selection,results):
    ids=set(catalog['eligible_ids']);successful=ids&set(results);b=resume_batch(selection.get('selected_keys',[]),ids,successful,selection.get('deferred_keys',[]));active=set(b['selected_keys'])-set(b['deferred_keys']);batch=capture_progress(active,successful)
    return {'successful':len(successful),'inventory_products':len(catalog['items']),'eligible_products':len(ids),'pending_products':len(ids-successful),'batch_complete':batch['complete'],'selected_batch':batch,'deferred_product_ids':b['deferred_keys'],'served_menu_complete':bool(ids) and ids==successful and not catalog['warnings'],'restaurant_complete':False}
def validate_publication(cap,age=None,clock=None):
    if cap.get('platform')!='blizzfull' or cap.get('schema_version')!=1:raise BlizzfullError('invalid_publication')
    c=validate_context(cap['context']);run=cap['run'];ev=cap['evidence'];age=min(age or cap['max_age_hours'],cap['max_age_hours'])
    if run.get('backend')!='official-camoufox' or run.get('proxy_verified') is not True or run.get('cleanup_verified') is not True:raise BlizzfullError('runtime_unverified')
    first=read(ev['initial']);last=read(ev['final']);catalog=catalog_from_packet(first,c);final=catalog_from_packet(last,c)
    if catalog['inventory_signature']!=final['inventory_signature']:raise BlizzfullError('inventory_drift')
    if not fresh(first['started_at'],age,clock) or not fresh(last['started_at'],age,clock):raise BlizzfullError('expired_inventory')
    verify_fulfillment(c,read(ev['before']),read(ev['after']),started_at=first['started_at'],finished_at=last['finished_at'])
    results={pid:receipt(ref,catalog,c,age,clock) for pid,ref in cap['receipts'].items()}
    if any(pid!=v['normalized']['id'] for pid,v in results.items()):raise BlizzfullError('wrong_receipt_key')
    p=progress(catalog,cap['selection'],results)
    if p!=cap['completion'] or cap['complete']!=p['served_menu_complete']:raise BlizzfullError('invalid_completion')
    if any(cap.get(k)!=v for k,v in raw_menu(catalog,{k:v['normalized'] for k,v in results.items()}).items()):raise BlizzfullError('normalized_publication_mismatch')
    return results
