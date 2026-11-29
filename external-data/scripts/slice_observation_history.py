"""Slice product/size sightings over shared history; no browser or database I/O."""
import copy
import json
from pathlib import Path

from menu_capture_storage import atomic_json,capture_lock,load_checkpoint,CheckpointError
from menu_observation_history import new_history,read_history,record_observation,normalize_inventory,inventory_for,digest
from slice_contract import canonical_url,web_slug,validate_context,SliceContractError
from slice_browser import observation
from slice_capture_storage import now,read,envelope,validate_catalog_context


def scope(url):
    url=canonical_url(url)
    # A fresh run can fail before native shop identity is known. The route is
    # validated independently; native shop ID is retained in observation context.
    return {'provider':'slice','restaurant_id':web_slug(url),'source_url':url,'order_mode':'pickup'}


def history_path(output):
    output=Path(output).resolve()
    return output.with_name(output.stem+'.discovery-history.json')


def prepare_history(output,url,work):
    path=history_path(output)
    with capture_lock(str(path)+'.lock'):
        if path.exists():return read_history(path,scope=scope(url))
        main=load_checkpoint(output);report=load_checkpoint(str(output)+'.attempts.json')
        if any((v or {}).get('observation') for v in (work,report)) or (main and main.get('discovery_observations')):
            raise CheckpointError(path,'slice_observation_history_missing')
        history=new_history(scope(url));references=[]
        if work.get('inventory'):references.append(work['inventory'])
        references.extend(work['captures'])
        if references:history['undated_legacy_artifacts']=list({digest(r):r for r in references}.values())
        atomic_json(path,history)
        return history


VARIANT_FIELDS=('variant_id','name','price_cents','price_amount','price_basis','stock_status','out_of_stock_until','availability_verified')
PRODUCT_FIELDS=('name','description','price','price_cents','price_amount','price_basis','currency','stock_status','out_of_stock_until','availability_verified')


def project_inventory(catalog):
    sections=catalog['sections']+catalog['hidden_sections']
    categories={s['section_id']:s['section'] for s in sections};visibility={s['section_id']:s['is_displayed'] for s in sections}
    rows=[]
    for product in catalog['result']+catalog['hidden_result']:
        fields={key:product.get(key) for key in PRODUCT_FIELDS}
        variants=[{key:v.get(key) for key in VARIANT_FIELDS} for v in product['variants']]
        # Small size/price records, never modifier groups or choices. JSON text
        # keeps the shared scalar-field contract while preserving native IDs.
        fields['variants_json']=json.dumps(sorted(variants,key=lambda v:v['variant_id']),sort_keys=True,separators=(',',':'),ensure_ascii=False)
        fields.update({'displayed_in:'+key:visibility[key] for key in product['section_ids']})
        rows.append({'item_id':product['item_id'],'category_ids':product['section_ids'][:],'fields':fields})
    return rows,categories


def category_rules(catalog):
    return sorted(({key:s.get(key) for key in ('section_id','description','availabilities','shipping_type')}
        for s in catalog['sections']+catalog['hidden_sections']),key=lambda s:s['section_id'])


def same_inventory(a,b):
    return normalize_inventory(*project_inventory(a))==normalize_inventory(*project_inventory(b)) and category_rules(a)==category_rules(b)


def observer(output,url,context,*,run_id,label):
    import uuid
    started=now();observation_id=uuid.uuid4().hex
    def record(catalog,packet,reference,*,complete,stop_reason):
        warnings=[];verified=False
        try:
            validate_context(context)
            for key in ('context_before','context_after'):observation(context,packet[key])
            if catalog is not None:
                validate_catalog_context(catalog)
                if catalog['restaurant']['shop_id']!=context['shop_id'] or catalog['timezone']!=context['timezone']:
                    raise SliceContractError('observation_identity_changed')
            verified=True
        except (ValueError,KeyError,TypeError,AttributeError):pass
        if not verified:warnings.append('fulfillment_unverified')
        if not complete:warnings.append('discovery_incomplete')
        if catalog is None:warnings.append('catalog_unavailable')
        items,categories=project_inventory(catalog) if catalog is not None and verified else ([],{})
        order=(catalog or {}).get('source_fulfillment')
        for key in ('current','fulfilment','options','confirmed'):
            order=order.get(key) if isinstance(order,dict) else None
        history=record_observation(history_path(output),scope=scope(url),items=items,categories=categories,
            started_at=started,finished_at=now(),timezone=context['timezone'],
            context={'surface':'served_document_including_hidden','shop_id':context['shop_id'],'menu_key':context['menu_key'],
                'fulfillment_verified':verified,'pickup_context':copy.deepcopy(context),
                'timezone_evidence':'native_browser_and_shop','resolved_source_url':(packet or {}).get('url'),
                'source_order_state':copy.deepcopy(order),
                'category_visibility':{s['section_id']:s['is_displayed'] for s in (catalog or {}).get('sections',[])+(catalog or {}).get('hidden_sections',[])},
                'category_rules_sha256':digest(category_rules(catalog)) if catalog is not None else None},
            complete=bool(complete and verified),stop_reason=stop_reason,warnings=warnings,observation_id=observation_id,
            diagnostics={'run_id':run_id,'phase':label,'source_artifact':reference})
        row=next(r for r in history['snapshots'] if r['observation_id']==observation_id)
        return {'history_path':str(history_path(output)),'observation_id':observation_id,'inventory_id':row['inventory_id']}
    return record


def binding(pointer,catalog,context,source,run_id):
    history=read_history(pointer['history_path'],scope=scope(catalog['source_url']))
    row=next((r for r in history['snapshots'] if r['observation_id']==pointer['observation_id']),None)
    if (row is None or not row['complete'] or not row['context']['fulfillment_verified'] or
            row['context']['pickup_context']!=context or row['inventory_id']!=pointer['inventory_id'] or
            row['context']['category_rules_sha256']!=digest(category_rules(catalog)) or
            row['diagnostics']['source_artifact']!=source or row['diagnostics']['run_id']!=run_id or
            normalize_inventory(*project_inventory(catalog))!=inventory_for(history,row)):
        raise SliceContractError('observation_binding_changed')
    return history,row


def current(publication):
    """Historical detail receipts remain valid; latest publication is separate."""
    try:
        pointer=publication.get('discovery_observations',{}).get('final')
        if pointer is None:return True
        history,row=binding(pointer,publication,publication['context'],publication['evidence']['inventory'],publication['capture_run']['run_id'])
        latest=next(r for r in reversed(history['snapshots']) if r['context']['pickup_context']==publication['context'])
        return row==latest
    except (OSError,ValueError,KeyError,TypeError,AttributeError,StopIteration):return False
