"""Saved Grubhub detail batches, independent of browser sessions and proxy routes."""
import copy
import random
import uuid
from collections import defaultdict
from datetime import datetime, timezone

from grubhub_options import capture_key, complete_capture
from menu_capture_storage import atomic_json, load_checkpoint, validate_object, CheckpointError
from menu_detail_queue import plan_batch, sample_categories, sample_overlap_keys, capture_progress, resume_batch
from grubhub_observation_history import record_discovery as save_discovery


def now():
    return datetime.now(timezone.utc).isoformat()


def read_batch(path,url,mode):
    data=load_checkpoint(path,schema_version=1,fields={
        'source_url':str,'order_mode':str,'active_batch':(dict,type(None)),'history':list,'complete':bool})
    if data is None:
        return {'schema_version':1,'source_url':url,'order_mode':mode,'active_batch':None,'history':[],'complete':False}
    if data['source_url']!=url or data['order_mode']!=mode:
        raise CheckpointError(path,'checkpoint_source_or_mode_mismatch')
    active=data['active_batch']
    if active is not None:
        try:
            validate_object(active,fields={'batch_id':str,'selected':list,'deferred_keys':list})
            for selected in active['selected']:
                validate_object(selected,fields={'key':str,'item':dict})
                if not selected['item'].get('id'):raise ValueError('selected item has no ID')
            if not all(isinstance(key,str) for key in active['deferred_keys']):
                raise ValueError('invalid deferred keys')
        except ValueError as exc:
            raise CheckpointError(path,'checkpoint_invalid_schema',str(exc)) from exc
    return data


def canonical_items(url,items):
    result={}
    for item in items:
        key=capture_key(url,item)
        featured=item.get('category_id')=='popularItems' or 'best seller' in item.get('category_name','').casefold()
        previous=result.get(key)
        previous_featured=previous and (previous.get('category_id')=='popularItems' or 'best seller' in previous.get('category_name','').casefold())
        if previous is None or (previous_featured and not featured):result[key]=dict(item)
    return result


def select_batch(state,url,items,entries,mean,rng=None,*,target_fraction=None,max_per_section=None,overlap_rate=0.0):
    """Adapt the shared key planner to Grubhub's saved selected-item records."""
    rng = rng if rng is not None else random.Random()
    visible = canonical_items(url,items)
    successful = {key for key in visible if complete_capture(entries.get(key,{}))}
    active = state.get('active_batch')
    groups = defaultdict(list)
    for key,item in visible.items():
        groups[item.get('category_id') or item.get('category_name') or 'unknown'].append(key)
    def sample():
        if target_fraction is not None:
            selected,_ = sample_categories(groups,successful,fraction=target_fraction,max_per_section=max_per_section,rng=rng)
        else:
            selected,_ = sample_categories(groups,successful,mean=mean,max_per_section=max_per_section,rng=rng)
        rng.shuffle(selected)
        return selected
    plan = plan_batch(visible,successful,sample,
                      selected_keys=[x['key'] for x in active['selected']] if active else (),
                      deferred_keys=active.get('deferred_keys',()) if active else ())
    if active is not None:
        active['deferred_keys'] = plan['previous_deferred_keys']
        if plan['resumed']:
            active.pop('revisit_selected', None)
            return active
        active['finished_at'] = active.get('finished_at') or now()
        state['history'] = (state.get('history',[])+[copy.deepcopy(active)])[-100:]
    revisit_keys = []
    if overlap_rate and overlap_rate > 0 and plan['pending_keys'] and successful:
        revisit_keys = sample_overlap_keys(groups, successful, len(plan['pending_keys']), overlap_rate=overlap_rate, rng=rng)
    active = {'batch_id':uuid.uuid4().hex,'created_at':now(),'mean_per_section':mean,
              'selected':[{'key':key,'item':visible[key]} for key in plan['selected_keys']],
              'deferred_keys':[]}
    if target_fraction is not None:
        active['target_fraction'] = target_fraction
    if max_per_section is not None:
        active['max_per_section'] = max_per_section
    if revisit_keys:
        active['revisit_selected'] = [{'key':key,'item':visible[key]} for key in revisit_keys if key in visible]
    state['active_batch'] = active
    return active


def progress(state,url,items,entries):
    visible = canonical_items(url,items)
    active = state.get('active_batch') or {'selected':[],'deferred_keys':[]}
    selected = [x['key'] for x in active['selected']]
    successful = {key for key in set(visible)|set(selected) if complete_capture(entries.get(key,{}))}
    menu = capture_progress(visible,successful)
    # Reporting a partial discovery must not infer new disappearances. Only
    # select_batch, after complete discovery, commits deferral decisions.
    batch = resume_batch(selected,selected,successful,active['deferred_keys'])
    return {'successful':menu['successful'],'visible_unique_items':menu['selected_items'],
            'active_batch_items':batch['active_batch_items'],'active_batch_pending':batch['active_batch_pending'],
            'active_batch_item_ids':[str(x['item']['id']) for x in active['selected']],
            'deferred_items':batch['deferred_items'],'options_complete':menu['complete']}


def record_discovery(state,raw_dir,items,tabs,complete,*,traversal=None,**context):
    evidence=save_discovery(raw_dir,state['source_url'],state['order_mode'],items,tabs,complete,
                           traversal=traversal,**context)
    state['latest_discovery']=evidence
    if complete:state['accepted_discovery']=evidence
    return evidence
