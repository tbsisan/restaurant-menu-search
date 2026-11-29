"""SkyTab active-menu observations over the provider-neutral history contract."""
import copy
from datetime import datetime,timezone as utc_timezone
import json
from pathlib import Path
import uuid
from zoneinfo import ZoneInfo

from menu_capture_storage import atomic_json,capture_lock,load_checkpoint,CheckpointError
from menu_observation_history import (new_history,read_history,record_observation,
    normalize_inventory,inventory_for,digest)
from skytab_data import store_id,verify_context,signature_from_context,SkyTabError
from skytab_capture_storage import document


def scope(url):
    ident=store_id(url)
    # Both supported hosts identify the same native store. Keep actual request
    # and resolved browser URLs on events rather than splitting alias history.
    return {'provider':'skytab','restaurant_id':ident,
        'source_url':'https://online.skytab.com/'+ident,'order_mode':'pickup'}


def history_path(output):
    output=Path(output).resolve()
    return output.with_name(output.stem+'.discovery-history.json')


def prepare_history(output,url,work,coverage,previous_report=None):
    path=history_path(output);expected=scope(url)
    coverage['observation_history']=str(path)
    with capture_lock(str(path)+'.lock'):
        if path.exists():return read_history(path,scope=expected)
        main=load_checkpoint(output)
        if any((value or {}).get('observation') for value in (work,previous_report)) or (
                main and main.get('completion',{}).get('final_observation')):
            raise CheckpointError(path,'skytab_observation_history_missing')
        history=new_history(expected);references=[]
        if work.get('current_inventory'):references.append(work['current_inventory'])
        references.extend(row['capture'] for row in coverage['captures'])
        if references:
            history['undated_legacy_artifacts']=list({digest(ref):ref for ref in references}.values())
        atomic_json(path,history)
        return history


def project_inventory(catalog):
    menu=catalog['active_menu']['menu_id']
    category=lambda key:json.dumps([menu,key],separators=(',',':'))
    categories={category(s['section_id']):s['section'] for s in catalog['sections']}
    items={}
    for item in catalog['result']:
        fields={key:item.get(key) for key in ('name','description','price','price_cents','price_amount','currency','availability_verified')}
        fields['stock_status_json']=json.dumps(item.get('stock_status'),sort_keys=True,separators=(',',':'),ensure_ascii=False)
        row=items.setdefault(item['item_id'],{'item_id':item['item_id'],'category_ids':[],'fields':fields})
        if row['fields']!=fields:raise ValueError('Conflicting SkyTab item occurrences')
        row['category_ids'].append(category(item['section_id']))
    return list(items.values()),categories


def observer(output,url,timezone,*,run_id,label):
    started=datetime.now(utc_timezone.utc).isoformat();observation_id=uuid.uuid4().hex
    def record(catalog,evidence,state,progress,complete,menu_id,expected_signature):
        if not isinstance(state,dict):state={}
        warnings=[];verified=False
        try:
            verify_context(state,store_id(url),menu_id,expected_signature)
            verified=state.get('timezone')==timezone
        except (SkyTabError,ValueError,TypeError,KeyError,AttributeError):pass
        if not verified:warnings.append('fulfillment_or_menu_unverified')
        if not complete:warnings.append('discovery_incomplete')
        if catalog is None:warnings.append('catalog_unavailable')
        items,categories=project_inventory(catalog) if catalog is not None and verified else ([],{})
        context={'surface':'active_menu_api_catalog','menu_id':menu_id,
            'fulfillment_verified':verified,'requested_signature':copy.deepcopy(expected_signature),
            'capture_date':datetime.now(ZoneInfo(timezone)).date().isoformat(),
            'timezone':timezone,'timezone_evidence':'configured',
            'observed_menu_id':(state or {}).get('active_menu_id'),
            'observed_order_time':(state or {}).get('committed_time'),
            'requested_source_url':url,'resolved_source_url':(state or {}).get('url'),
            'known_menus':[{'menu_id':m['menu_id'],'name':m['name']} for m in (catalog or {}).get('known_menus',[])],
            'advertised_schedule_sha256':digest(catalog['known_menus']) if catalog is not None else None}
        history=record_observation(history_path(output),scope=scope(url),items=items,categories=categories,
            started_at=started,finished_at=datetime.now(utc_timezone.utc).isoformat(),timezone=timezone,
            context=context,complete=bool(complete and verified),stop_reason=progress.get('stop_reason') or 'unknown',
            warnings=warnings,observation_id=observation_id,
            diagnostics={'run_id':run_id,'phase':label,'sources':copy.deepcopy(evidence)})
        row=next(r for r in history['snapshots'] if r['observation_id']==observation_id)
        return {'history_path':str(history_path(output)),'observation_id':observation_id,'inventory_id':row['inventory_id']}
    return record


def compatible(row,context):
    saved=row['context']
    return (saved.get('menu_id')==context['menu_id'] and
        saved.get('requested_signature')==signature_from_context(context) and
        saved.get('capture_date')==context['capture_date'] and saved.get('timezone')==context['timezone'])


def validate_binding(reference,catalog,context=None):
    """Validate a historical pointer without imposing current/freshness claims."""
    proof=document(reference);pointer=proof.get('observation')
    if pointer is None:
        if proof.get('observation_system'):raise ValueError('Missing SkyTab observation pointer')
        return None
    history=read_history(pointer['history_path'],scope=scope('https://online.skytab.com/'+proof['store_id']))
    row=next((r for r in history['snapshots'] if r['observation_id']==pointer['observation_id']),None)
    if row is None:raise ValueError('Unresolved SkyTab observation')
    if context is None:
        context={**(row['context']['requested_signature'] or {}),'store_id':proof['store_id'],'menu_id':proof['menu_id'],
            'timezone':row['context']['timezone'],'capture_date':row['context']['capture_date']}
    items,categories=project_inventory(catalog)
    if (not compatible(row,context) or not row['complete'] or not row['context']['fulfillment_verified'] or
            row['inventory_id']!=pointer['inventory_id'] or normalize_inventory(items,categories)!=inventory_for(history,row) or
            row['context']['advertised_schedule_sha256']!=digest(catalog['known_menus']) or
            row['diagnostics']['sources']!={k:proof[k] for k in ('store','categories','items','snapshots')}):
        raise ValueError('SkyTab observation does not match source inventory')
    return history,row


def current_inventory(reference,catalog,context,*,require_pointer=False,run_id=None):
    try:
        bound=validate_binding(reference,catalog,context)
        if bound is None:return not require_pointer
        history,row=bound
        latest=next(r for r in reversed(history['snapshots']) if compatible(r,context))
        return (latest['complete'] and latest['context']['fulfillment_verified'] and
            latest['inventory_id']==row['inventory_id'] and
            latest['context']['advertised_schedule_sha256']==row['context']['advertised_schedule_sha256'] and
            (run_id is None or latest['diagnostics']['run_id']==run_id))
    except (OSError,ValueError,KeyError,TypeError,AttributeError,StopIteration):return False


def current_capture(main,*,history=None):
    try:
        reference=main['completion']['final_inventory'];catalog={k:main[k] for k in ('active_menu','sections','result','known_menus')}
        bound=validate_binding(reference,catalog,main['context'])
        if bound is None:
            if history is None:return True
            old=read_history(history,scope=scope(main['source_url']))
            return not any(compatible(r,main['context']) for r in old['snapshots'])
        history,row=bound;latest=next(r for r in reversed(history['snapshots']) if compatible(r,main['context']))
        return row==latest and row['diagnostics']['run_id']==main['capture_run']['run_id']
    except (OSError,ValueError,KeyError,TypeError,AttributeError,StopIteration):return False
