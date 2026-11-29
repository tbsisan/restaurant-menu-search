"""SkyTab receipt validation and checkpoint identity over shared atomic storage."""
import hashlib
import copy
import json
import math
from datetime import datetime,timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import quote

from menu_capture_storage import CheckpointError,load_checkpoint,read_artifact,validate_object,atomic_json
from skytab_api import PUBLIC,STORE,artifact,decode_response
from skytab_data import SkyTabError,parse_catalog,parse_options,store_id,validate_rendered,signature_from_context,verify_context,instant
from skytab_detail_queue import validate_selection


def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
def document(reference):
    value=json.loads(read_artifact(reference))
    if isinstance(value,dict) and value.get('storage_format')=='skytab-response-body-v1':
        if 'body' in value:raise SkyTabError('ambiguous_response_body')
        value['body']=read_artifact(value.pop('body_artifact')).decode()
        value.pop('storage_format')
    return value
def checkpoint_path(output):return Path(str(output)+'.checkpoint.json')


def capture_context(ident,menu_id,timezone_id,signature=None):
    context={'store_id':ident,'menu_id':menu_id,'order_mode':'pickup','schedule_kind':'asap',
            'capture_date':datetime.now(ZoneInfo(timezone_id)).date().isoformat(),'timezone':timezone_id}
    if signature:context.update(signature)
    return context


def task_key(item,context):
    fields={k:item[k] for k in ('item_id','name','description','price_cents','stock_status')}
    return item['item_id']+':'+digest({'item':fields,'context':context})


def validate_runtime(main):
    run=main['capture_run']
    if run.get('backend')!='official-camoufox' or run.get('proxy_verified') is not True or not run.get('run_id'):
        raise SkyTabError('invalid_capture_runtime')
    bound=document(main['runtime_receipt'])
    if bound!={'schema_version':1,'capture_sha256':digest({k:v for k,v in main.items() if k!='runtime_receipt'}),'run':run}:
        raise SkyTabError('invalid_runtime_digest')
    return run


def read_work(output,ident,*,archives=(),max_age_hours=24):
    main=load_checkpoint(output)
    if main is not None:
        try:
            validate_object(main,fields={'platform':str,'source_url':str,'order_mode':str,'result':list,'context':dict})
            if type(main.get('schema_version')) is not int or main['schema_version'] not in (1,2):raise ValueError('unsupported capture schema')
            if main['platform']!='skytab' or main['order_mode']!='pickup' or store_id(main['source_url'])!=ident or not main['result']:
                raise ValueError('capture identity differs')
            if 'detail_batch' in main:
                validate_runtime(main)
                validate_selection(main['detail_batch'],context_key=digest(main['context']))
        except (OSError,ValueError,KeyError,TypeError,SkyTabError) as error:raise CheckpointError(output,'skytab_capture_invalid',str(error)) from error
    path=checkpoint_path(output)
    work=load_checkpoint(path,schema_version=1)
    if work is None:
        work={'schema_version':1,'platform':'skytab','store_id':ident,'order_mode':'pickup',
              'entries':{},'selection':{},'batch_history':[],'stages':[],'status':'new'}
        sources=list(archives)
        if main:
            sources += [{'capture':row['capture']} for row in main.get('menu_coverage',{}).get('menus',[]) if row.get('capture')]
        seen=set()
        def restore(saved,reference=None):
            validate_object(saved,fields={'platform':str,'source_url':str,'context':dict,'result':list})
            if type(saved.get('schema_version')) is not int or saved['schema_version'] not in (1,2):raise ValueError('unsupported archived schema')
            if saved['platform']!='skytab' or store_id(saved['source_url'])!=ident or saved['context']['store_id']!=ident or saved['context']['order_mode']!='pickup':raise ValueError('archive context differs')
            validate_runtime(saved)
            context=saved['context'];selection=saved.get('detail_batch')
            if selection is not None:
                validate_selection(selection,context_key=digest(context))
            restored={}
            for item in saved['result']:
                if item.get('options_captured') is not True:continue
                validate_object(item,fields={'option_receipt':dict})
                key=task_key(item,context)
                entry={'item_id':item['item_id'],'status':'success','attempts':[],
                    'receipt':item['option_receipt'],'imported_from_capture':reference or 'published_main'}
                valid=reusable(entry,item,context,max_age_hours=max_age_hours) is not None
                if valid or key not in work['entries']:
                    if not valid:entry.update(status='invalidated',reuse_rejected='restored_receipt_invalid_or_stale')
                    restored[key]=entry
            work['entries'].update(restored)
            if selection is not None:work.setdefault('context_selections',{})[digest(context)]=copy.deepcopy(selection)
        for record in sources:
            reference=record['capture'];fingerprint=reference.get('sha256') or digest(reference)
            if fingerprint in seen:continue
            seen.add(fingerprint)
            try:restore(document(reference),reference)
            except (OSError,ValueError,KeyError,TypeError,SkyTabError) as error:
                work.setdefault('recovery_issues',[]).append({'capture':reference,'error_type':type(error).__name__})
        if main:
            try:
                restore(main)
                work['context']=copy.deepcopy(main['context'])
                work['selection']=copy.deepcopy(work.get('context_selections',{}).get(digest(main['context']),{}))
                work['current_inventory']=main['completion']['final_inventory'];work['inventory_run_id']=main['capture_run']['run_id']
            except (OSError,ValueError,KeyError,TypeError,SkyTabError) as error:raise CheckpointError(output,'skytab_main_receipts_invalid',str(error)) from error
    try:
        validate_object(work,fields={'platform':str,'store_id':str,'order_mode':str,'entries':dict,'selection':dict,'batch_history':list,'stages':list})
        if (work['platform'],work['store_id'],work['order_mode'])!=('skytab',ident,'pickup'):raise ValueError('checkpoint identity differs')
        if 'context' in work:
            context=work['context']
            validate_object(context,fields={'store_id':str,'menu_id':str,'order_mode':str,'schedule_kind':str,'capture_date':str,'timezone':str})
            if context['store_id']!=ident or context['order_mode']!='pickup' or context['schedule_kind'] not in ('asap','scheduled'):raise ValueError('checkpoint context differs')
            datetime.fromisoformat(context['capture_date']);ZoneInfo(context['timezone'])
            if context['schedule_kind']=='scheduled':instant(context.get('scheduled_for'))
        for key,entry in work['entries'].items():
            validate_object(entry,fields={'item_id':str,'status':str,'attempts':list})
            if not isinstance(key,str) or entry['status'] not in ('capturing','success','failed','interrupted','invalidated'):raise ValueError('invalid detail entry')
            if entry['status']=='success':validate_object(entry,fields={'receipt':dict})
            if any(not isinstance(a,dict) for a in entry['attempts']):raise ValueError('invalid attempts')
        for field in ('run_id','inventory_run_id'):
            if field in work and (not isinstance(work[field],str) or not work[field]):raise ValueError('Invalid runtime identity')
        for field in ('attempt_started_at','inventory_started_at'):
            if field in work and datetime.fromisoformat(work[field]).utcoffset() is None:raise ValueError('Missing runtime timezone')
        if 'run_baseline_receipts' in work:
            baseline=work['run_baseline_receipts']
            if not isinstance(baseline,dict) or any(not isinstance(k,str) or not isinstance(v,str) or len(v)!=64 or any(c not in '0123456789abcdef' for c in v) for k,v in baseline.items()):raise ValueError('Invalid runtime baseline')
        selections=work.get('context_selections',{})
        if not isinstance(selections,dict):raise ValueError('invalid context selections')
        if any(not isinstance(s,dict) or not s for s in selections.values()):raise ValueError('invalid context selection')
        if work['selection']:validate_selection(work['selection'],context_key=digest(work['context']) if 'context' in work else None)
        for key,selection in selections.items():validate_selection(selection,context_key=key)
        for selection in work['batch_history']:validate_selection(selection)
    except (ValueError,KeyError,TypeError,SkyTabError) as error:raise CheckpointError(path,'skytab_checkpoint_invalid',str(error)) from error
    return work


def save_work(output,work):return atomic_json(checkpoint_path(output),work)


def read_option(reference,item,context,*,max_age_hours=24,now=None):
    """Rebuild normalized semantics from immutable raw response; flags are insufficient."""
    now=now or datetime.now(timezone.utc)
    saved=document(reference)
    validate_object(saved,schema_version=1,fields={'context':dict,'response':dict,'normalized':dict,'captured_at':(int,float)})
    if saved['context']!=context:raise SkyTabError('detail_context_changed')
    raw=document(saved['response']);stamp=raw.get('captured_at')
    if (type(stamp) not in (int,float) or not math.isfinite(stamp) or stamp!=saved['captured_at'] or
            not 0<=now.timestamp()-stamp<=max_age_hours*3600 or
            datetime.fromtimestamp(stamp,ZoneInfo(context['timezone'])).date().isoformat()!=context['capture_date']):
        raise SkyTabError('detail_receipt_stale')
    url=PUBLIC+context['store_id']+'/menu/item/'+quote(item['item_id'],safe='')
    payload=decode_response(raw,url,context['store_id'],context['menu_id'],signature_from_context(context),context['timezone'])
    rebuilt=parse_options(payload,item)
    if rebuilt!=saved['normalized']:raise SkyTabError('detail_receipt_semantics_changed')
    return {**rebuilt,'captured_at':stamp,'option_receipt':reference}


def reusable(entry,item,context,*,max_age_hours):
    if not entry or entry['status']!='success':return None
    try:return read_option(entry['receipt'],item,context,max_age_hours=max_age_hours)
    except (OSError,ValueError,KeyError,TypeError,SkyTabError):return None


def read_inventory(reference,ident,*,window=None,context=None):
    proof=document(reference);validate_object(proof,schema_version=1,fields={'store_id':str,'menu_id':str,'snapshots':list,'traversal':dict})
    if proof['store_id']!=ident:raise SkyTabError('inventory_store_changed')
    if context is not None and (context['store_id']!=ident or proof['menu_id']!=context['menu_id']):raise SkyTabError('inventory_context_changed')
    expected=signature_from_context(context) if context else None
    if expected is not None and proof.get('fulfillment_context')!=expected:raise SkyTabError('inventory_context_changed')
    menu=proof['menu_id'];base=PUBLIC+ident+'/menu/'+quote(menu,safe='')
    payloads=[]
    for key,url in (('store',STORE+ident),('categories',base+'/categories'),('items',base+'/items')):
        raw=document(proof[key]);stamp=raw.get('captured_at')
        if window is not None and (type(stamp) not in (int,float) or not math.isfinite(stamp) or not window[0]<=stamp<=window[1]):
            raise SkyTabError('inventory_timestamp_outside_run')
        payloads.append(decode_response(raw,url,ident,menu,expected,context['timezone'] if context else None))
    catalog=parse_catalog(*payloads,ident,menu)
    trace=proof['traversal']
    if (trace.get('stop_reason')!='inventory_stable' or trace.get('ready') is not True or
            trace.get('frames')!=len(proof['snapshots']) or len(proof['snapshots'])<3 or trace.get('stable_frames',0)<2):
        raise SkyTabError('invalid_inventory_stability_proof')
    for snapshot in proof['snapshots'][-3:]:
        value=document(snapshot)
        verify_context(value.get('context'),ident,menu,expected)
        validate_rendered(catalog,value,ident,menu)
    if proof.get('observation') or proof.get('observation_system'):
        from skytab_observation_history import validate_binding
        validate_binding(reference,catalog,context)
    return catalog


def seal(main,output):
    main['runtime_receipt']=artifact(output,'runtime',{'schema_version':1,'capture_sha256':digest({k:v for k,v in main.items() if k!='runtime_receipt'}),'run':main['capture_run']})


def validate_catalog_capture(main,*,now=None):
    """Replay publication identity, chronology and inventory without aging details.

    Readers use this separately so one expired/damaged option becomes pending
    without hiding the other valid receipts. It never endorses aggregate flags.
    """
    now=now or datetime.now(timezone.utc)
    ident=store_id(main['source_url'])
    version=main.get('schema_version')
    if type(version) is not int or version not in (1,2) or main.get('platform')!='skytab' or main.get('order_mode')!='pickup' or main.get('order_mode_verified') is not True:
        raise SkyTabError('invalid_capture_identity')
    run=validate_runtime(main)
    if 'detail_batch' in main:validate_selection(main['detail_batch'],context_key=digest(main['context']))
    try:
        started=datetime.fromisoformat(run['started_at']);finished=datetime.fromisoformat(run['finished_at'])
        if started.utcoffset().total_seconds()!=0 or finished.utcoffset().total_seconds()!=0:raise ValueError()
        window=(started.timestamp(),finished.timestamp())
        if not window[0]<=window[1]<=now.timestamp():raise ValueError()
        context=main['context'];menu_id=main['active_menu']['menu_id']
        if (context['store_id'],context['menu_id'],context['order_mode'],context['capture_date'])!=(
                ident,menu_id,'pickup',finished.astimezone(ZoneInfo(context['timezone'])).date().isoformat()):raise ValueError()
        if context['schedule_kind'] not in ('asap','scheduled'):raise ValueError()
        if version==1 and context['schedule_kind']!='asap':raise ValueError()
        if context['schedule_kind']=='scheduled' and instant(context['scheduled_for']).timestamp()<window[1]:raise ValueError()
    except (ValueError,KeyError,TypeError,AttributeError):raise SkyTabError('invalid_capture_chronology_or_context') from None
    fulfillment=main.get('fulfillment',{})
    if fulfillment.get('mode')!='pickup' or fulfillment.get('ui_verified') is not True or fulfillment.get('catalog_context_verified') is not True:
        raise SkyTabError('invalid_capture_fulfillment')
    if version==2:
        expected=signature_from_context(context)
        if (fulfillment.get('signature')!=expected or fulfillment.get('timezone')!=context['timezone'] or
                fulfillment.get('state',{}).get('timezone')!=context['timezone']):raise SkyTabError('invalid_capture_fulfillment')
        verify_context(fulfillment.get('state'),ident,expected=expected)
        if fulfillment.get('draft_signature') is not None and fulfillment['draft_signature']!=expected:raise SkyTabError('invalid_capture_fulfillment')
    bound_context=context if version==2 else None
    initial=read_inventory(main['completion']['initial_inventory'],ident,window=window,context=bound_context)
    final=read_inventory(main['completion']['final_inventory'],ident,window=window,context=bound_context)
    for phase in ('initial','final'):
        proof=document(main['completion'][phase+'_inventory'])
        pointer=proof.get('observation')
        if pointer is not None or phase+'_observation' in main['completion']:
            if pointer is None or main['completion'].get(phase+'_observation')!=pointer:
                raise SkyTabError('capture_observation_binding_changed')
            from skytab_observation_history import validate_binding
            _,row=validate_binding(main['completion'][phase+'_inventory'],initial if phase=='initial' else final,bound_context)
            if row['diagnostics']['run_id']!=run['run_id']:raise SkyTabError('capture_observation_run_changed')
    if initial!=final:raise SkyTabError('inventory_changed_during_capture')
    for key in ('restaurant','active_menu','sections','inventory'):
        if main[key]!=final[key]:raise SkyTabError('capture_inventory_differs')
    if version==2 and main.get('known_menus')!=final['known_menus']:raise SkyTabError('capture_inventory_differs')
    if len(main['result'])!=len(final['result']):raise SkyTabError('capture_inventory_differs')
    for item,base in zip(main['result'],final['result']):
        if any(item.get(k)!=v for k,v in base.items()):raise SkyTabError('capture_item_differs')
    claimed=sum(i.get('options_captured') is True for i in main['result'])==len(final['result'])
    if main.get('catalog_complete') is not True or main.get('options_complete') is not claimed or main.get('options_scope')!='returned_recursive_modifier_tree':
        raise SkyTabError('invalid_completion_flags')
    if version==1:
        if main.get('complete') is not claimed or main['completion'].get('scope')!='active_menu_returned_recursive_modifier_trees':raise SkyTabError('invalid_completion_flags')
    else:
        coverage=main.get('menu_coverage',{})
        rows=coverage.get('menus',[])
        if (main.get('menu_complete') is not claimed or main['completion'].get('scope')!='advertised_menus_in_selected_pickup_context' or
                main['completion'].get('menu_scope')!='active_menu_returned_recursive_modifier_trees' or
                coverage.get('scope')!=main['completion']['scope'] or
                coverage.get('context')!={k:v for k,v in context.items() if k!='menu_id'} or
                [(r['menu_id'],r['name']) for r in rows]!=[(r['menu_id'],r['name']) for r in final['known_menus']] or
                coverage.get('complete') is not (bool(rows) and all(r['status']=='complete' for r in rows))):raise SkyTabError('invalid_menu_coverage')
        if main.get('complete') is not coverage.get('complete'):raise SkyTabError('invalid_completion_flags')
        for row in rows:
            if row['menu_id']==menu_id:
                if row['status']!=('complete' if claimed else 'partial') or row.get('capture_run_id')!=run['run_id'] or row.get('capture') is not None:
                    raise SkyTabError('invalid_menu_coverage')
            elif row['status']=='complete' and not row.get('capture'):raise SkyTabError('invalid_menu_coverage')
    return final,window


def validate_capture(main,*,max_age_hours=24,_menu_only=False):
    final,window=validate_catalog_capture(main)
    if datetime.now(timezone.utc).timestamp()-window[0]>max_age_hours*3600:raise SkyTabError('invalid_capture_chronology_or_context')
    version=main['schema_version']
    successes=set()
    for item in main['result']:
        if item.get('options_captured') is True:
            result=read_option(item['option_receipt'],item,main['context'],max_age_hours=max_age_hours)
            if result['captured_at']>window[1]:raise SkyTabError('detail_timestamp_after_publication')
            if any(item.get(k)!=v for k,v in result.items()):raise SkyTabError('capture_option_differs')
            successes.add(item['item_id'])
    menu_complete=len(successes)==final['inventory']['item_count']
    if (main.get('options_complete') is not menu_complete or main.get('catalog_complete') is not True or main.get('options_scope')!='returned_recursive_modifier_tree'):
        raise SkyTabError('invalid_completion_flags')
    if version==1:
        complete=menu_complete
        if main.get('complete') is not complete or main['completion'].get('scope')!='active_menu_returned_recursive_modifier_trees':raise SkyTabError('invalid_completion_flags')
    else:
        if (main.get('menu_complete') is not menu_complete or main['completion'].get('scope')!='advertised_menus_in_selected_pickup_context' or
                main['completion'].get('menu_scope')!='active_menu_returned_recursive_modifier_trees'):raise SkyTabError('invalid_completion_flags')
        # Internal active-menu replay never endorses an unchecked aggregate flag.
        complete=False if _menu_only else main.get('complete')
        if not _menu_only:
            from skytab_coverage import validate_coverage
            coverage=validate_coverage(main,menu_complete,max_age_hours=max_age_hours)
            if complete is not coverage['complete']:raise SkyTabError('invalid_completion_flags')
    return {'complete':complete,'menu_complete':menu_complete,'successful_items':len(successes),'inventory_items':final['inventory']['item_count']}
