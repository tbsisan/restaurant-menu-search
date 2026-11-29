"""SkyTab batch metadata and progress over the shared pure detail queue."""
import copy
from datetime import datetime,timezone
import math
import random
import secrets
import uuid

from menu_capture_storage import validate_object
from menu_detail_queue import plan_batch,resume_batch,capture_progress,sample_categories
from skytab_data import SkyTabError


def now():return datetime.now(timezone.utc).isoformat()


def validate_sampling(mean=None,count=None,seed=None):
    if mean is not None and (isinstance(mean,bool) or not isinstance(mean,(int,float)) or not math.isfinite(mean) or mean<=0):raise ValueError('Category mean must be positive and finite')
    if count is not None and (type(count) is not int or count<=0):raise ValueError('Category count must be a positive integer')
    if mean is not None and count is not None:raise ValueError('Choose a category mean or count')
    if seed is not None and type(seed) is not int:raise ValueError('Sample seed must be an integer')
    if seed is not None and mean is None and count is None:raise ValueError('Sample seed requires category sampling')


def validate_selection(value,*,context_key=None):
    validate_object(value,fields={'batch_id':str,'selected_keys':list,'deferred_keys':list})
    if not value['batch_id']:raise ValueError('Empty batch ID')
    for field in ('selected_keys','deferred_keys'):
        keys=value[field]
        if any(not isinstance(k,str) or not k for k in keys) or len(set(keys))!=len(keys):raise ValueError('Invalid selection keys')
    if not set(value['deferred_keys'])<=set(value['selected_keys']):raise ValueError('Foreign deferred key')
    if 'context_key' in value and (not isinstance(value['context_key'],str) or context_key is not None and value['context_key']!=context_key):raise ValueError('Selection context differs')
    if 'inventory_reference' in value:validate_object(value['inventory_reference'],fields={'path':str,'sha256':str})
    if 'eligible_keys' in value:
        keys=value['eligible_keys']
        if not isinstance(keys,list) or any(not isinstance(k,str) for k in keys) or len(set(keys))!=len(keys) or not set(value['selected_keys'])<=set(keys):raise ValueError('Invalid sampling eligibility')
    if 'created_at' in value and datetime.fromisoformat(value['created_at']).utcoffset() is None:raise ValueError('Missing selection timezone')
    mode=value.get('selection_mode')
    if mode is not None:
        if mode not in ('all_pending','explicit_items','poisson_per_category','fixed_per_category'):raise ValueError('Unknown sampling policy')
        validate_sampling(value.get('mean_per_category'),value.get('per_category'),value.get('sample_seed'))
        if (mode=='poisson_per_category')!=(value.get('mean_per_category') is not None):raise ValueError('Sampling policy differs')
        if (mode=='fixed_per_category')!=(value.get('per_category') is not None):raise ValueError('Sampling policy differs')
        if mode.endswith('_per_category') and type(value.get('sample_seed')) is not int:raise ValueError('Missing committed seed')
        validate_object(value,fields={'requested_item_ids':list,'eligible_categories':int})
        if type(value['eligible_categories']) is not int or value['eligible_categories']<0 or any(not isinstance(i,str) for i in value['requested_item_ids']):raise ValueError('Invalid sampling metadata')


def select_batch(work,tasks,sections,successful,*,requested=(),mean=None,count=None,seed=None,context_key,inventory_reference,select=True):
    """Draw only after the previous batch retires, persisting actual seed/policy."""
    validate_sampling(mean,count,seed)
    previous=work['selection'];policy={};wanted=set(requested)
    if not select:
        observed=resume_batch(previous.get('selected_keys',()),tasks,successful,previous.get('deferred_keys',()))
        if previous:previous['deferred_keys']=observed['deferred_keys']
        return {**observed,'resumed':bool(previous),'previous_deferred_keys':observed['deferred_keys']}
    def sample():
        if wanted and not wanted<={item['item_id'] for item in tasks.values()}:raise SkyTabError('requested_item_not_in_inventory')
        eligible={key for key,item in tasks.items() if key not in successful and (not wanted or item['item_id'] in wanted)}
        by_id={item['item_id']:key for key,item in tasks.items()}
        categories={s['section_id']:[by_id[i] for i in s['item_ids'] if by_id[i] in eligible] for s in sections}
        if mean is None and count is None:
            chosen=eligible;mode='explicit_items' if wanted else 'all_pending';actual_seed=None
            category_count=sum(bool(keys) for keys in categories.values())
        else:
            actual_seed=seed if seed is not None else secrets.randbits(64)
            chosen,category_count=sample_categories(categories,successful,mean=mean,count=count,rng=random.Random(actual_seed))
            chosen=set(chosen);mode='poisson_per_category' if mean is not None else 'fixed_per_category'
        policy.update(selection_mode=mode,sample_seed=actual_seed,mean_per_category=mean,per_category=count,
            requested_item_ids=sorted(wanted),eligible_categories=category_count)
        if mean is not None or count is not None:policy['eligible_keys']=[k for k in tasks if k in eligible]
        # Preserve native inventory order; overlapping category memberships can
        # select an item once, not change its request identity or charge twice.
        return [key for key in tasks if key in chosen]
    plan=plan_batch(tasks,successful,sample,selected_keys=previous.get('selected_keys',()),deferred_keys=previous.get('deferred_keys',()))
    if plan['resumed']:
        previous['deferred_keys']=plan['deferred_keys']
    else:
        if previous:
            retired=copy.deepcopy(previous);retired.update(deferred_keys=plan['previous_deferred_keys'],retired_at=now())
            work['batch_history'].append(retired)
        work['selection']={'batch_id':uuid.uuid4().hex,'selected_keys':plan['selected_keys'],'deferred_keys':plan['deferred_keys'],
            'context_key':context_key,'inventory_reference':inventory_reference,'created_at':now(),**policy}
    return plan


def progress(work,tasks,successful,*,run_id,initial_successful=(),run_selected=(),current_key=None):
    failed={key for key in tasks if work['entries'].get(key,{}).get('status') in ('failed','interrupted')}-set(successful)
    menu=capture_progress(tasks,successful,failed)
    selection=work['selection'] or {'selected_keys':[],'deferred_keys':[]}
    batch=resume_batch(selection['selected_keys'],tasks,successful,selection['deferred_keys'])
    active=set(batch['selected_keys'])-set(batch['deferred_keys'])
    historical={k for b in work['batch_history'] for k in b.get('deferred_keys',())}
    zero=selection.get('selection_mode')=='poisson_per_category' and selection.get('eligible_categories',0)>0 and not selection['selected_keys']
    return {**menu,**{k:v for k,v in batch.items() if k!='pending_keys'},'run_id':run_id,
        'inventory_items':len(tasks),'incomplete_items':len(tasks)-menu['successful'],
        'scope':'active_menu_returned_recursive_modifier_trees','menu_complete':menu['complete'],
        'new_successful':len(set(successful)-set(initial_successful)),
        'reused_successful':len(set(successful)&set(initial_successful)),
        'batch_id':selection.get('batch_id'),'selection_mode':selection.get('selection_mode','legacy_saved' if work['selection'] else 'not_selected'),
        'sample_seed':selection.get('sample_seed'),'sampling_zero_draw':zero,
        'active_batch_selected':len(selection['selected_keys']),'active_batch_successful':len(active&set(successful)),
        'batch_complete':bool(active) and not batch['pending_keys'],'batch_exhausted':not batch['pending_keys'],
        'batch_pending_keys':batch['pending_keys'],'run_pending_keys':[k for k in run_selected if k not in successful],
        'current_key':current_key,'current_item_id':tasks[current_key]['item_id'] if current_key in tasks else None,
        'historical_deferred_items':len(historical)}


def stop_reason(value,*,complete,menu_complete,no_options):
    if complete:return 'coverage_complete'
    if menu_complete:return 'menu_complete'
    if no_options:return 'catalog_only'
    if value['sampling_zero_draw']:return 'sample_empty'
    if not value['active_batch_selected']:return 'selection_empty'
    if value['batch_exhausted']:return 'batch_complete'
    return 'detail_limit'
