"""Allset content-addressed evidence, persistent detail batches and validation."""
import copy,json,random,uuid
from pathlib import Path
from allset_contract import *
from allset_data import *
from allset_browser import AllsetBrowser
from menu_capture_storage import read_artifact,atomic_json,atomic_write,load_checkpoint,validate_object
from menu_detail_queue import plan_batch,resume_batch,sample_categories,capture_progress

class Store:
    def __init__(self,output,run_id):self.root=Path(output).parent/(Path(output).stem+'-raw');self.run_id=run_id
    def body(self,content):
        encoded=content.encode();h=hashlib.sha256(encoded).hexdigest();p=self.root/'bodies'/(h+'.json')
        if p.exists():
            if p.read_bytes()!=encoded:raise AllsetError('damaged_body_pool')
            return {'path':str(p.resolve()),'sha256':h}
        return atomic_write(p,encoded)
    def save(self,label,value):
        v=deepcopy(value)
        if isinstance(v,dict) and v.get('kind')=='allset_detail' and 'normalized' in v:
            normalized=v.pop('normalized');v.update(normalized_signature=digest(normalized),supported=normalized['supported'],unsupported_reasons=normalized['unsupported_reasons'])
        if label=='publication' and isinstance(v,dict) and v.get('platform')=='allset':
            signature=digest(v)
            for key in ('items','categories','declared_menus'):v.pop(key)
            v.update(kind='allset_publication_manifest',capture_signature=signature)
        if isinstance(v,dict) and isinstance(v.get('body'),str):v['source_body']=self.body(v.pop('body'))
        return atomic_json(self.root/self.run_id/(label+'-'+uuid.uuid4().hex[:8]+'.json'),v)

def read(ref):
    try:
        v=json.loads(read_artifact(ref))
        if isinstance(v,dict) and 'source_body' in v:v['body']=read_artifact(v['source_body']).decode()
        if isinstance(v,dict) and v.get('kind')=='allset_publication_manifest':
            v.pop('kind');signature=v.pop('capture_signature');c=v['context']
            packet=read(v['evidence']['initial']);cat=parse_catalog(response_body(packet,'GetMenusByRestaurantId',c['restaurant_id']),c['restaurant_id'],c['menu_id']);items={p['id']:p for p in cat['items']};details={}
            for pid,reference in v['receipts'].items():
                r=read(reference);packet=read(r['response']);details[pid]=parse_detail(response_body(packet,'GetProductById',pid),items[pid])
            v.update(raw_menu(cat,details))
            if digest(v)!=signature:raise AllsetError('changed_publication_projection')
        return v
    except (ValueError,OSError):raise AllsetError('damaged_evidence') from None

def receipt(ref,catalog,context,age=24,clock=None):
    r=read(ref)
    if r.get('kind')!='allset_detail' or r.get('context')!=validate_context(context):raise AllsetError('incompatible_receipt_context')
    p=next((i for i in catalog['items'] if i['id']==r.get('product_id')),None)
    if p is None or binding(p)!=r.get('binding'):raise AllsetError('incompatible_product_binding')
    initial=read(r['inventory']);old=parse_catalog(response_body(initial,'GetMenusByRestaurantId',context['restaurant_id']),context['restaurant_id'],context['menu_id'])
    oldp=next((i for i in old['items'] if i['id']==p['id']),None)
    if not oldp or binding(oldp)!=r['binding']:raise AllsetError('original_product_binding_mismatch')
    if r.get('acquisition',{}).get('egress',{}).get('verified') is not True:raise AllsetError('runtime_unverified')
    packet=read(r['response']);d=parse_detail(response_body(packet,'GetProductById',p['id']),p)
    verify_fulfillment(context,read(r['before']),read(r['after']),started_at=packet['started_at'],finished_at=packet['finished_at'])
    verify_fulfillment(context,read(r['inventory_before']),read(r['after']),started_at=initial['started_at'],finished_at=packet['finished_at'])
    for proof in (r['inventory_before'],r['before'],r['after']):
        if not AllsetBrowser.cards_match(read(proof)['native'],old) or not AllsetBrowser.menu_available(read(proof)['native'],old):raise AllsetError('native_catalog_evidence_mismatch')
    cap=min(age,r['max_age_hours'])
    if not fresh(packet['started_at'],cap,clock) or not fresh(initial['started_at'],cap,clock):raise AllsetError('expired_receipt')
    same=(d==r['normalized']) if 'normalized' in r else digest(d)==r.get('normalized_signature')
    if not same or not d['supported']:raise AllsetError('unsupported_or_changed_detail')
    return {'reference':ref,'normalized':d,'acquired_at':packet['started_at']}

def scan(work,catalog,context,age=24,clock=None):
    out={};rejections=[]
    for pid,entry in work.get('entries',{}).items():
        refs=([entry['receipt']] if entry.get('receipt') else [])+list(reversed(entry.get('history',[])))
        for ref in refs:
            try:out[pid]=receipt(ref,catalog,context,age,clock);break
            except (AllsetError,KeyError,TypeError) as e:rejections.append({'id':pid,'reason':getattr(e,'code','invalid_receipt')})
    return out,rejections

def select(work,catalog,context,results,*,requested=(),count=None,mean=None,seed=None):
    old=work.get('selection',{});ids={p['id'] for p in catalog['items']}
    if old and old.get('context')!=context:
        work.setdefault('selection_history',[]).append(deepcopy(old));old={}
    historical=set(old.get('selected_keys',[]))|{k for b in work.get('selection_history',[]) for k in b.get('selected_keys',[])}
    if set(requested)-ids-historical:raise AllsetError('requested_product_missing')
    categories={c['id']:c['item_ids'] for c in catalog['categories']}
    def sample():
        if requested:return [i for i in dict.fromkeys(requested) if i in ids]
        return sample_categories(categories,results,count=count,mean=mean,rng=random.Random(seed))[0]
    plan=plan_batch(ids,results,sample,selected_keys=old.get('selected_keys',[]),deferred_keys=old.get('deferred_keys',[]))
    if not plan['resumed']:
        if old:work.setdefault('selection_history',[]).append(deepcopy(old))
        work['selection']={'batch_id':uuid.uuid4().hex,'committed_at':now(),'context':deepcopy(context),**plan}
    else:work['selection']={**old,**plan}
    return plan

def progress(catalog,selection,results):
    ids={i['id'] for i in catalog['items']};successful=ids&set(results);b=resume_batch(selection.get('selected_keys',[]),ids,successful,selection.get('deferred_keys',[]));active=set(b['selected_keys'])-set(b['deferred_keys']);batch=capture_progress(active,successful)
    return {'successful':len(successful),'inventory_products':len(ids),'pending_products':len(ids-successful),'batch_complete':batch['complete'],'selected_batch':batch,'deferred_product_ids':b['deferred_keys'],'served_menu_complete':bool(ids) and ids==successful,'restaurant_complete':False}

def validate_publication(capture,age=None,clock=None):
    try:validate_object(capture,schema_version=1,fields={'context':dict,'run':dict,'evidence':dict,'receipts':dict,'selection':dict,'completion':dict,'items':list,'categories':list,'complete':bool})
    except ValueError:raise AllsetError('invalid_publication') from None
    if capture.get('platform')!='allset':raise AllsetError('invalid_publication')
    c=validate_context(capture['context']);run=capture['run'];ev=capture['evidence'];age=min(age or capture['max_age_hours'],capture['max_age_hours'])
    if run.get('backend')!='official-camoufox' or run.get('proxy_verified') is not True or run.get('cleanup_verified') is not True:raise AllsetError('runtime_unverified')
    runtime=read(ev['runtime'])
    if runtime.get('backend')!='official-camoufox' or runtime.get('egress',{}).get('verified') is not True:raise AllsetError('runtime_unverified')
    if 'restaurant' in capture and capture['restaurant']!=read(ev['before'])['native']['restaurant']:raise AllsetError('restaurant_projection_mismatch')
    first=read(ev['initial']);last=read(ev['final']);catalog=parse_catalog(response_body(first,'GetMenusByRestaurantId',c['restaurant_id']),c['restaurant_id'],c['menu_id']);final=parse_catalog(response_body(last,'GetMenusByRestaurantId',c['restaurant_id']),c['restaurant_id'],c['menu_id'])
    if catalog['inventory_signature']!=final['inventory_signature']:raise AllsetError('inventory_drift')
    if not fresh(first['started_at'],age,clock) or not fresh(last['started_at'],age,clock):raise AllsetError('expired_inventory')
    verify_fulfillment(c,read(ev['before']),read(ev['after']),started_at=first['started_at'],finished_at=last['finished_at'])
    for proof in (ev['before'],ev['after']):
        if not AllsetBrowser.cards_match(read(proof)['native'],catalog) or not AllsetBrowser.menu_available(read(proof)['native'],catalog):raise AllsetError('native_catalog_evidence_mismatch')
    results={pid:receipt(ref,catalog,c,age,clock) for pid,ref in capture['receipts'].items()}
    if any(v['normalized']['id']!=pid for pid,v in results.items()):raise AllsetError('wrong_receipt_key')
    p=progress(catalog,capture['selection'],results)
    if p!=capture['completion'] or capture['complete']!=p['served_menu_complete']:raise AllsetError('invalid_completion')
    if any(capture.get(k)!=v for k,v in raw_menu(catalog,{k:v['normalized'] for k,v in results.items()}).items()):raise AllsetError('normalized_publication_mismatch')
    return results
