"""BeyondMenu source/display observations and compact indexes over shared history."""
import copy
from datetime import datetime, timezone as utc_timezone
import json
from pathlib import Path
import uuid

from beyondmenu_catalog import restaurant_id, restaurant_identity, parse_catalog, validate_rendered
from beyondmenu_fulfillment import verify_context, FulfillmentError
from beyondmenu_capture_storage import archive, json_artifact
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint, CheckpointError, read_artifact
from menu_observation_history import new_history, read_history, record_observation, normalize_inventory, inventory_for, digest


def scope(url, mode):
    if mode not in ('pickup', 'delivery'):raise ValueError('BeyondMenu observations require an explicit mode')
    return {'provider':'beyondmenu', 'restaurant_id':restaurant_id(url), 'source_url':url, 'order_mode':mode}


def history_path(output):
    output=Path(output).resolve()
    return output.with_name(output.stem+'.discovery-history.json')


def prepare_history(output, url, mode, work):
    path=history_path(output);expected=scope(url,mode)
    with capture_lock(str(path)+'.lock'):
        if path.exists():return read_history(path,scope=expected)
        main=load_checkpoint(output)
        report=load_checkpoint(str(output)+'.attempts.json')
        if any((value or {}).get('observation') for value in (main,work,report)):
            raise CheckpointError(path,'beyondmenu_observation_history_missing')
        history=new_history(expected);legacy=[]
        # Existing immutable checkpoints/captures retain their own source and
        # option receipts. Archive references, not another copy of their trees.
        for key in ('current_inventory','last_capture'):
            if work.get(key):legacy.append(work[key])
        if main:
            # Modern runtime documents reconstruct exactly. Older unsealed
            # results may contain fields with no immutable source equivalent.
            reference=None
            if main.get('runtime_receipt'):
                try:
                    candidate=archive_capture(output,main,'legacy-capture')
                    if read_capture(candidate)==main:reference=candidate
                except (OSError,ValueError,KeyError,TypeError):
                    # Missing old detail blobs must remain refetchable, rather
                    # than making adoption depend on repairing them first.
                    pass
            if reference is None:
                from menu_capture_storage import atomic_write
                import hashlib
                content=Path(output).read_bytes();checksum=hashlib.sha256(content).hexdigest()
                path_legacy=Path(output).resolve().parent/(Path(output).stem+'-raw')/'beyondmenu-runtime'/('legacy-'+checksum+'.json')
                if path_legacy.exists() and path_legacy.read_bytes()!=content:
                    raise CheckpointError(path_legacy,'legacy_archive_mismatch')
                reference=atomic_write(path_legacy,content)
            legacy.append(reference)
        if legacy:history['undated_legacy_artifacts']=legacy
        atomic_json(path,history)
        return history


def project_inventory(capture):
    """Native listing presence includes hidden entries; display is a separate fact."""
    categories={section['section_id']:section['name'] for section in capture['sections']}
    result={};warnings=set()
    for item in sorted(capture['result'],key=lambda i:(i['section_id'],i['item_id'])):
        fields={key:item.get(key) for key in ('name','description','price','price_amount','price_is_starting','is_spicy')}
        row=result.setdefault(item['item_id'],{'item_id':item['item_id'],'category_ids':[], 'fields':fields.copy()})
        if any(row['fields'].get(key)!=value for key,value in fields.items()):warnings.add('conflicting_item_fields')
        row['category_ids'].append(item['section_id'])
        # Scalar boolean per native membership preserves mixed visibility when
        # the same item appears in both a hidden and a displayed category.
        row['fields']['displayed_in:'+item['section_id']]=item.get('is_displayed')
    return list(result.values()),categories,sorted(warnings)


def source_capture(catalog):
    return {'restaurant':catalog['restaurant'],'sections':catalog['sections'],'result':catalog['items']}


def source_matches(catalog, capture):
    def sections(groups):
        return sorted((g['section_id'],g['name'],sorted(g['item_ids'])) for g in groups)
    fields=tuple(catalog['items'][0])
    def items(rows):
        return sorted(({key:item.get(key) for key in fields} for item in rows),
            key=lambda i:(i['section_id'],i['item_id']))
    return (restaurant_identity(capture['restaurant'])==restaurant_identity(catalog['restaurant'])
            and sections(capture['sections'])==sections(catalog['sections'])
            and items(capture['result'])==items(catalog['items']))


def observer(output, url, mode, timezone, *, run_id, label):
    started=datetime.now(utc_timezone.utc).isoformat();observation_id=uuid.uuid4().hex
    def record(capture, catalog, evidence, progress, complete, fulfillment):
        warnings=[];verified=False;observed_mode=None
        try:
            if catalog is None:raise ValueError('No bound source catalog')
            state=catalog['fulfillment_state']
            modes=state.get('selected_modes')
            observed_mode=modes[0] if isinstance(modes,list) and len(modes)==1 else None
            verify_context(state,fulfillment,source=True)
            verified=fulfillment['mode']==mode
        except (ValueError,KeyError,TypeError,FulfillmentError):
            warnings.append('fulfillment_unverified')
        if not complete:warnings.append('discovery_incomplete')
        if capture is None and catalog is not None:
            capture=source_capture(catalog);warnings.append('display_visibility_unverified')
        # Do not attribute prices for another known service to this namespace.
        if observed_mode is not None and observed_mode!=mode:
            capture=None;warnings.append('fulfillment_changed')
        if capture is not None:
            items,categories,conflicts=project_inventory(capture);warnings.extend(conflicts)
        else:items,categories=[],{}
        schedule=copy.deepcopy((fulfillment or {}).get('schedule')) if verified else None
        address=(fulfillment or {}).get('signature',{}).get('delivery_address') if verified else None
        context={'surface':'served_document_including_hidden_entries','fulfillment_verified':verified,
            'observed_mode':observed_mode,'schedule':schedule,
            'observed_order_time':(catalog or {}).get('fulfillment_state',{}).get('time',{}).get('value'),
            'order_time':(fulfillment or {}).get('signature',{}).get('order_time') if verified else None,
            'delivery_address_sha256':digest(address) if address else None,
            'category_visibility':{s['section_id']:s.get('is_displayed') for s in (capture or {}).get('sections',[])},
            'timezone_evidence':'configured'}
        history=record_observation(history_path(output),scope=scope(url,mode),items=items,categories=categories,
            started_at=started,finished_at=datetime.now(utc_timezone.utc).isoformat(),timezone=timezone,
            context=context,complete=bool(complete and verified),stop_reason=progress.get('stop_reason') or 'unknown',
            warnings=warnings,observation_id=observation_id,
            diagnostics={'run_id':run_id,'phase':label,**evidence})
        row=next(row for row in history['snapshots'] if row['observation_id']==observation_id)
        return {'history_path':str(history_path(output)),'observation_id':observation_id,'inventory_id':row['inventory_id']}
    return record


def current_observation(document, *, output=None, mode=None, latest=True):
    try:
        mode=mode or document['fulfillment']['mode']
        if output is not None:
            report=load_checkpoint(str(output)+'.attempts.json')
            if report is not None and (report.get('status')!='success' or report.get('order_mode')!=mode or
                    report.get('source_url')!=document['source_url'] or
                    report.get('run_id')!=document.get('capture_run',{}).get('run_id')):return False
        pointer=document.get('observation')
        if pointer is None:
            if output is None:return True
            return not read_history(history_path(output),scope=scope(document['source_url'],mode))['snapshots']
        history=read_history(pointer['history_path'],scope=scope(document['source_url'],mode))
        row=next(row for row in history['snapshots'] if row['observation_id']==pointer['observation_id'])
        if (latest and row!=history['snapshots'][-1] or not row['complete'] or
                row['inventory_id']!=pointer['inventory_id'] or not row['context']['fulfillment_verified']):return False
        if row['diagnostics']['source_artifact']!=document['raw_artifact']:return False
        if document.get('capture_run') and row['diagnostics']['run_id']!=document['capture_run']['run_id']:return False
        context=row['context'];fulfillment=document['fulfillment']
        address=fulfillment['signature'].get('delivery_address')
        if (context['observed_mode']!=mode or context['schedule']!=fulfillment['schedule'] or
                context['order_time']!=fulfillment['signature']['order_time'] or
                context['delivery_address_sha256']!=(digest(address) if address else None) or
                context['category_visibility']!={s['section_id']:s.get('is_displayed') for s in document['sections']}):return False
        items,categories,_=project_inventory(document)
        return normalize_inventory(items,categories)==inventory_for(history,row)
    except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError,StopIteration):return False


INDEX_METHOD='beyondmenu_capture_source_index_v1'


def archive_capture(output, document, label='inventory'):
    """Reconstruct from existing source/proof/detail blobs, not repeated trees."""
    if not document.get('completion',{}).get('artifact'):
        return archive(output,'runtime',label,document)  # Older DOM-only evidence.
    omitted={'result','restaurant','sections','inventory'}
    index={'method':INDEX_METHOD,'metadata':{k:v for k,v in document.items() if k not in omitted},
        'option_receipts':{i['item_id']:i['option_receipt'] for i in document['result'] if i.get('options_captured')}}
    return archive(output,'runtime',label,index)


def read_capture(reference):
    document=json_artifact(reference)
    if document.get('method')!=INDEX_METHOD:return document
    metadata=document['metadata'];proof=json_artifact(metadata['completion']['artifact'])
    source=proof['source_url'];response=json_artifact(proof['document_artifact'])
    catalog=parse_catalog(read_artifact(proof['source_artifact']).decode(),response['response_url'],source,
                          observed_at=response.get('rating_observed_at'), include_ratings='rating_observed_at' in response)
    capture=validate_rendered(catalog,json_artifact(proof['observations'][-1]['artifact']),source)
    capture.update(metadata)
    for item in capture['result']:
        receipt=document['option_receipts'].get(item['item_id'])
        if receipt:
            item.update(json_artifact(receipt));item['option_receipt']=receipt
        elif metadata.get('options_capture_method'):
            item.update(options_captured=False,option_capture_status='pending')
    return capture
