"""Session-independent Uber Eats detail receipts, queues and completion proofs."""
import copy
import hashlib
import json
import random
import signal
import uuid
from collections import defaultdict
from datetime import datetime, timezone

from ubereats_capture import save_json, store_id_from_url, validate_item_response, inventory, signature
from menu_capture_storage import (
    capture_lock, load_checkpoint, read_artifact as read_artifact_bytes,
    validate_object, CheckpointError,
)
from menu_options_storage import expand_ubereats_menu
from menu_detail_queue import plan_batch, sample_categories, sample_overlap_keys, capture_progress, resume_batch
from ubereats_observation_history import read_discovery

VERSION=1


def now():return datetime.now(timezone.utc).isoformat()


def install_interrupt_handler():
    def stop(_signum,_frame):raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM,stop)


def _load_state(path):
    state = load_checkpoint(path, schema_version=VERSION, fields={
        'source_url': str, 'scope': dict, 'entries': dict, 'history': list,
        'active_batch': (dict, type(None)), 'complete': bool,
    })
    if state is None:
        return None
    try:
        validate_object(state['scope'], fields={'store_uuid': str, 'order_mode': str})
        active = state['active_batch']
        if active is not None:
            validate_object(active, fields={'batch_id': str, 'selected_keys': list, 'deferred_keys': list})
            if not all(isinstance(key, str) for key in active['selected_keys'] + active['deferred_keys']):
                raise ValueError('invalid batch keys')
        for field in ('last_run', 'selection'):
            if field in state:
                validate_object(state, fields={field: dict})
    except ValueError as exc:
        raise CheckpointError(path, 'checkpoint_invalid_schema', str(exc)) from exc
    return state


def read_state(path,url,mode):
    scope = {'store_uuid':store_id_from_url(url), 'order_mode':mode}
    state = _load_state(path)
    if state is None:
        return {'schema_version':VERSION,'scope':scope,'source_url':url,'entries':{},'active_batch':None,'history':[],'complete':False}
    if state['scope'] != scope:
        raise CheckpointError(path, 'checkpoint_scope_mismatch', 'Uber Eats source/mode/schema mismatch')
    return state


def item_key(context,item):
    fields=('platform_item_id','section_uuid','subsection_uuid','name','description','price_minor_units','currency','has_customizations','is_available','is_sold_out')
    payload={'version':VERSION,'store_uuid':context['store_uuid'],'mode':context['order_mode'],
             'request_context':context['request_body'],
             'page_context':context.get('query_key',[None,None,None])[2],
             'item':{k:item.get(k) for k in fields}}
    return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def canonical_items(context,sections):
    if not isinstance(sections,list):
        raise ValueError('Invalid menu sections')
    result = {}
    for section in sections:
        validate_object(section, fields={'items':list})
        for item in section['items']:
            validate_object(item)
            result[item_key(context,item)] = item
    return result


def read_artifact(artifact):
    # Shared storage verifies bytes; Uber Eats expects a structured response.
    return validate_object(json.loads(read_artifact_bytes(artifact)))


def metadata(result,groups,artifact):
    data=result['response']['body']['data']
    fields = {'options':groups,'options_capture_status':'captured','option_tree_complete':True,
              'options_scope':'all_returned_configurations','options_raw_artifact':artifact,
              'options_resolved_subsection_uuid':data['subsectionUuid'],'options_base_price_minor_units':data['price']}
    if any(group.get('selection_bounds_valid') is False for group in groups):
        fields['review_flags'] = ['inconsistent_modifier_selection_bounds']
    return fields


def reusable_entry(entry,context,item,allowed):
    try:
        if not isinstance(entry,dict):return None
        if entry.get('status')!='captured' or entry.get('key')!=item_key(context,item):return None
        result=read_artifact(entry['raw_artifact'])
        groups=validate_item_response(result,context,item,allowed)
        return metadata(result,groups,entry['raw_artifact'])
    except (OSError,ValueError,KeyError,TypeError,RuntimeError):return None


def valid_entries(state,context,sections):
    allowed=defaultdict(set)
    for s in sections:
        for i in s['items']:allowed[i['platform_item_id']].add((i['section_uuid'],i['subsection_uuid']))
    result={}
    for key,item in canonical_items(context,sections).items():
        value=reusable_entry(state['entries'].get(key,{}),context,item,allowed[item['platform_item_id']])
        if value is not None:result[key]=value
    return result


def price_refresh_plan(state, context, sections, updated, captured_now):
    """Only remap a price-only change confirmed by fresh, matching detail receipts.

    An earlier batch's modifiers must never follow an item across a price change.
    Validate the actual receipts again and leave the checkpoint untouched until
    a second store read independently confirms the updated prices.
    """
    def category_labels(rows):
        return {(s['menu_uuid'], s['platform_section_id']): s['name'] for s in rows}

    if not captured_now or category_labels(sections) != category_labels(updated):
        return None
    original = canonical_items(context, sections)
    current = canonical_items(context, updated)
    if len(original) != len(current):
        return None
    updated_items = {(i['section_uuid'], i['subsection_uuid'], i['platform_item_id']): i
                     for i in current.values()}
    changed = {}
    for key, item in original.items():
        latest = updated_items.get((item['section_uuid'], item['subsection_uuid'], item['platform_item_id']))
        if latest is None:
            return None
        new_key = item_key(context, latest)
        if new_key != key:
            if new_key != item_key(context, {**item, 'price_minor_units': latest['price_minor_units']}):
                return None
            changed[key] = new_key
    valid = valid_entries(state, context, sections)
    if not captured_now.intersection(changed) or not captured_now.issubset(valid):
        return None
    for key, detail in valid.items():
        if key in changed and key not in captured_now:
            return None
        if detail['options_base_price_minor_units'] != current[changed.get(key, key)]['price_minor_units']:
            return None
    return changed


def apply_price_refresh(state, changed, captured_now):
    """Move just this run's verified receipts and current queue to the new keys."""
    for key in captured_now.intersection(changed):
        entry = state['entries'].pop(key)
        state['entries'][changed[key]] = {**entry, 'key': changed[key], 'original_key': key}
    batch = state.get('active_batch')
    if batch:
        for field in ('selected_keys', 'deferred_keys', 'revisit_keys'):
            if field in batch:
                batch[field] = [changed.get(key, key) for key in batch[field]]


def seed_from_menu(state,path,context,sections):
    """Import validated old standalone receipts, never its asserted options."""
    try:
        menu=load_checkpoint(path,fields={'restaurant':dict,'request_context':dict,'menu':dict})
        if menu is None:return
        menu=expand_ubereats_menu(menu)
        if (menu.get('source')!='ubereats' or menu.get('order_mode')!=context['order_mode']
                or menu.get('restaurant',{}).get('platform_restaurant_id')!=context['store_uuid']):return
        old_context=menu.get('request_context') or {}
        if (old_context.get('request_body')!=context['request_body']
                or old_context.get('query_key')!=context.get('query_key')):return
        old=canonical_items(context,menu['menu']['sections'])
        for key,item in canonical_items(context,sections).items():
            if key in state['entries'] or key not in old:continue
            artifact=old[key].get('options_raw_artifact')
            if artifact:
                state['entries'][key]={'key':key,'status':'captured','raw_artifact':artifact,
                                        'item_id':item['platform_item_id'],'imported_at':now()}
    except (OSError,ValueError,KeyError,TypeError):return


def select_batch(state,visible,valid_keys,mean,rng=None,*,target_fraction=None,max_per_section=None,overlap_rate=0.0):
    """Adapt the shared key planner to Uber Eats' versioned item receipts."""
    rng=rng if rng is not None else random.Random()
    valid_keys=set(valid_keys)
    active=state.get('active_batch')
    groups=defaultdict(list)
    for key,item in visible.items():
        groups[(item['section_uuid'],item['subsection_uuid'])].append(key)
    def sample():
        if target_fraction is not None:
            selected,_=sample_categories(groups,valid_keys,fraction=target_fraction,max_per_section=max_per_section,rng=rng)
        else:
            selected,_=sample_categories(groups,valid_keys,mean=mean,max_per_section=max_per_section,rng=rng)
        rng.shuffle(selected)
        return selected
    plan=plan_batch(visible,valid_keys,sample,
                    selected_keys=active['selected_keys'] if active else (),
                    deferred_keys=active.get('deferred_keys',()) if active else ())
    if active is not None:
        active['deferred_keys']=plan['previous_deferred_keys']
        if plan['resumed']:
            active.pop('revisit_keys', None)
            return active
        active['finished_at']=active.get('finished_at') or now()
        state['history']=(state.get('history',[])+[copy.deepcopy(active)])[-100:]
    revisit_keys=[]
    if overlap_rate and overlap_rate>0 and plan['pending_keys'] and valid_keys:
        named_groups=defaultdict(list)
        for key,item in visible.items():
            named_groups[item.get('section_name') or item.get('section_uuid') or 'unknown'].append(key)
        revisit_keys=sample_overlap_keys(named_groups,valid_keys,len(plan['pending_keys']),overlap_rate=overlap_rate,rng=rng)
    active={'batch_id':uuid.uuid4().hex,'created_at':now(),'mean_per_section':mean,
            'selected_keys':plan['selected_keys'],'deferred_keys':[]}
    if target_fraction is not None:active['target_fraction']=target_fraction
    if max_per_section is not None:active['max_per_section']=max_per_section
    if revisit_keys:active['revisit_keys']=revisit_keys
    state['active_batch']=active
    return active


def progress(state,visible,valid_keys):
    active=state.get('active_batch') or {'selected_keys':[],'deferred_keys':[]}
    valid_keys=set(valid_keys)
    menu=capture_progress(visible,valid_keys)
    # Reporting cannot infer disappearances from a partial observation. Only
    # planning after complete discovery commits new deferrals.
    batch=resume_batch(active['selected_keys'],active['selected_keys'],valid_keys,active.get('deferred_keys',()))
    return {'successful':menu['successful'],'visible_unique_items':menu['selected_items'],
            'active_batch_items':batch['active_batch_items'],'active_batch_pending':batch['active_batch_pending'],
            'deferred_items':batch['deferred_items'],'options_complete':menu['complete']}


def harvest_metrics(path,target=None,mode='delivery'):
    result={'successful':0,'active_batch_items':0,'active_batch_pending':0,'artifact_complete':False,'source_valid':False,'last_run':{}}
    try:
        state=_load_state(path)
        if state is None:return result
        scope=state['scope']
        if state.get('schema_version')!=VERSION or scope['order_mode']!=mode:return result
        if target and scope['store_uuid']!=store_id_from_url(target.ordering_url):return result
        if not isinstance(state.get('entries'),dict):return result
        result.update(source_valid=True,last_run=state.get('last_run') if isinstance(state.get('last_run'),dict) else {})
        evidence=read_discovery(state.get('latest_discovery') or state['accepted_discovery'],
                               directory=path.parent,url=state['source_url'],mode=mode)
        validate_object(evidence,fields={'context':dict,'sections':list,'complete':bool})
        if evidence['context']['store_uuid']!=scope['store_uuid'] or evidence['context']['order_mode']!=mode:return result
        context=validate_object(evidence['context'],fields={'request_body':dict,'query_key':list})
        if len(context['query_key'])<3:raise ValueError('Incomplete page request context')
        sections=evidence['sections'];visible=canonical_items(context,sections)
        valid=valid_entries(state,context,sections);result.update(progress(state,visible,valid))
        if state.get('complete') and result['options_complete'] and evidence.get('complete'):
            accepted=read_discovery(state['accepted_discovery'],directory=path.parent,
                                    url=state['source_url'],mode=mode,require_latest=True)
            if signature(accepted['sections'])!=signature(sections) or accepted['context']!=context:return result
            evidence=accepted
            for name in ('store_start','store_end'):
                receipt=read_artifact(evidence[name])
                if receipt['request_body']!=context['request_body'] or receipt['response']['body']['status']!='success':return result
                store=validate_object(receipt['response']['body']['data'])
                if store.get('uuid')!=scope['store_uuid']:return result
                observed,checks=inventory(store,mode)
                if not checks['complete']:
                    corroborated_cats = evidence.get('inventory_checks',{}).get('declaration_only_category_ids')
                    corroborated_menus = evidence.get('inventory_checks',{}).get('declaration_only_menu_ids')
                    if (not (corroborated_cats or corroborated_menus)
                            or checks.get('declaration_only_candidates') != corroborated_cats
                            or checks.get('declaration_only_menu_candidates') != corroborated_menus
                            or not evidence.get('dom_coverage',{}).get('complete')):return result
                if signature(observed)!=signature(sections):return result
            menu=read_artifact(state['accepted_menu'])
            validate_object(menu,fields={'restaurant':dict,'menu':dict,'extraction_notes':dict,'request_context':dict})
            published=canonical_items(context,menu['menu']['sections'])
            coverage = menu.get('daypart_coverage')
            is_merged = isinstance(coverage, dict) and coverage.get('merged') is True
            if is_merged:
                if not set(visible).issubset(set(published)):return result
                if not coverage.get('all_slices_complete') or not isinstance(coverage.get('slices'), list) or not coverage['slices']:return result
                for sl in coverage['slices']:
                    if not sl.get('complete') or not isinstance(sl.get('receipt'), dict):return result
                    read_artifact(sl['receipt'])
                if any(not published[k].get('option_tree_complete') or published[k].get('options_raw_artifact')!=state['entries'][k].get('raw_artifact') for k in visible):return result
            else:
                if set(published)!=set(visible):return result
                if any(not i.get('option_tree_complete') or i.get('options_raw_artifact')!=state['entries'][k].get('raw_artifact') for k,i in published.items()):return result
            if evidence.get('schema_version')==2 and menu.get('extraction_notes',{}).get('observation')!=evidence['observation']:return result
            result['artifact_complete']=(menu.get('source')=='ubereats' and menu.get('order_mode')==mode
                and menu.get('order_mode_verified') is True and menu.get('extraction_notes',{}).get('complete') is True
                and menu.get('request_context')==context
                and menu.get('restaurant',{}).get('platform_restaurant_id')==scope['store_uuid'])
    except (OSError,ValueError,KeyError,TypeError,RuntimeError):pass
    return result
