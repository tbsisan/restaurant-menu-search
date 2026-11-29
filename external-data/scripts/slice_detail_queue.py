"""Slice batch policy over the shared pure queue. No browser or file writes."""
import copy
from datetime import datetime, timezone
import math
import random
import secrets
import uuid

from menu_detail_queue import plan_batch, resume_batch, sample_categories
from slice_contract import context_key, completion_summary, SliceContractError, stable_id


def validate_sampling(mean=None, count=None, seed=None):
    if mean is not None and (isinstance(mean, bool) or not isinstance(mean, (int, float)) or not math.isfinite(mean) or mean <= 0):
        raise ValueError('Category mean must be positive and finite')
    if count is not None and (type(count) is not int or count <= 0): raise ValueError('Category count must be positive')
    if mean is not None and count is not None: raise ValueError('Choose a category mean or count')
    if seed is not None and type(seed) is not int: raise ValueError('Sample seed must be an integer')
    if seed is not None and mean is None and count is None: raise ValueError('Sample seed requires category sampling')


def validate_selection(value):
    if not isinstance(value, dict) or not isinstance(value.get('batch_id'), str) or not value['batch_id']:
        raise SliceContractError('invalid_batch')
    for field in ('selected_keys', 'deferred_keys', 'eligible_keys', 'requested_item_ids'):
        keys = value.get(field)
        if not isinstance(keys, list) or any(not isinstance(k, str) or not k for k in keys) or len(keys) != len(set(keys)):
            raise SliceContractError('invalid_batch_keys')
    if not set(value['deferred_keys']) <= set(value['selected_keys']) <= set(value['eligible_keys']):
        raise SliceContractError('invalid_batch_keys')
    for key in value['requested_item_ids']: stable_id(key)
    if (not isinstance(value.get('context_key'), str) or not isinstance(value.get('inventory_reference'), dict) or
            not isinstance(value.get('successful_at_selection'), dict) or
            type(value.get('eligible_categories')) is not int or value['eligible_categories'] < 0):
        raise SliceContractError('invalid_batch_policy')
    mode = value.get('selection_mode')
    if mode not in ('all_pending', 'explicit_items', 'poisson_per_category', 'fixed_per_category', 'legacy_one_product'):
        raise SliceContractError('unsupported_batch_policy')
    validate_sampling(value.get('mean_per_category'), value.get('per_category'), value.get('sample_seed'))
    if ((mode == 'poisson_per_category') != (value.get('mean_per_category') is not None) or
            (mode == 'fixed_per_category') != (value.get('per_category') is not None) or
            mode.endswith('_per_category') and type(value.get('sample_seed')) is not int):
        raise SliceContractError('invalid_batch_policy')
    instant = datetime.fromisoformat(value['created_at'])
    if instant.utcoffset() is None: raise SliceContractError('invalid_batch_chronology')
    age = value.get('max_age_hours')
    if isinstance(age, bool) or not isinstance(age, (int, float)) or not math.isfinite(age) or age <= 0:
        raise SliceContractError('invalid_receipt_age')


def select_batch(work, tasks, sections, successful, *, requested=(), mean=None, count=None, seed=None,
                 context, inventory_reference, max_age_hours):
    validate_sampling(mean, count, seed)
    previous = work['selection']
    scope = context_key(context)
    if previous and previous['context_key'] != scope:
        work['batch_history'].append({**copy.deepcopy(previous), 'retired_reason': 'context_changed'})
        previous = work['selection'] = {}
    policy = {}
    def sample():
        wanted = set(requested)
        if not wanted <= {p['item_id'] for p in tasks.values()}:
            raise SliceContractError('requested_product_missing')
        eligible = [k for k, p in tasks.items() if k not in successful and (not wanted or p['item_id'] in wanted)]
        by_id = {p['item_id']: k for k, p in tasks.items()}
        groups = {s['section_id']: [by_id[i] for i in s['item_ids'] if by_id[i] in eligible] for s in sections}
        actual_seed = (seed if seed is not None else secrets.randbits(64)) if mean is not None or count is not None else None
        if actual_seed is None:
            chosen, categories = eligible, sum(bool(g) for g in groups.values())
            mode = 'explicit_items' if wanted else 'all_pending'
        else:
            chosen, categories = sample_categories(groups, mean=mean, count=count, rng=random.Random(actual_seed))
            mode = 'poisson_per_category' if mean is not None else 'fixed_per_category'
        policy.update(selection_mode=mode, sample_seed=actual_seed, mean_per_category=mean, per_category=count,
            requested_item_ids=sorted(wanted), eligible_keys=eligible, eligible_categories=categories,
            successful_at_selection={k: {'receipt': v['receipt'], **({'origin': v['origin']} if v.get('origin') else {})}
                for k, v in successful.items()}, max_age_hours=max_age_hours)
        return [k for k in tasks if k in chosen]
    plan = plan_batch(tasks, successful, sample, selected_keys=previous.get('selected_keys', ()),
                      deferred_keys=previous.get('deferred_keys', ()))
    if plan['resumed']:
        previous['deferred_keys'] = plan['deferred_keys']
    else:
        if previous:
            work['batch_history'].append({**copy.deepcopy(previous), 'deferred_keys': plan['previous_deferred_keys'],
                                          'retired_reason': 'exhausted'})
        work['selection'] = {'batch_id': uuid.uuid4().hex, 'context_key': scope, 'inventory_reference': inventory_reference,
            'selected_keys': plan['selected_keys'], 'deferred_keys': plan['deferred_keys'],
            'created_at': datetime.now(timezone.utc).isoformat(), **policy}
    return plan


def progress(work, tasks, successful, *, inventory_validated, initial_successful=(), publication_validated=True):
    selection = work.get('selection') or {'selected_keys': [], 'deferred_keys': []}
    value = completion_summary(list(tasks), selection['selected_keys'], list(successful), selection['deferred_keys'],
                               inventory_validated=inventory_validated)
    batch = resume_batch(selection['selected_keys'], tasks, successful, selection['deferred_keys'])
    if not publication_validated: value.update(menu_complete=False, complete=False)
    value.update(batch_id=selection.get('batch_id'), batch_pending_keys=batch['pending_keys'],
        batch_exhausted=not batch['pending_keys'], new_successful=len(set(successful)-set(initial_successful)),
        reused_successful=len(set(successful)&set(initial_successful)), worker_scope='persistent_batch',
        sampling_zero_draw=selection.get('selection_mode') == 'poisson_per_category' and
            selection.get('eligible_categories', 0) > 0 and not selection['selected_keys'])
    return value
