"""Toast receipt and checkpoint adapters for the shared persistent detail queue."""
from __future__ import annotations

import copy
import random
import secrets

from menu_detail_queue import capture_progress, plan_batch, resume_batch, sample_categories, sample_overlap_keys
from toast_options_api import reusable_capture
from toast_discovery import verified_discovery

FEATURED_ITEMS = 'Featured Items'
MODAL_CAPTURED = 'captured'
MODAL_CONFIRMED_OPTIONLESS = 'confirmed_optionless'
MODAL_FAILED = 'failed'
MAX_MODAL_ATTEMPTS = 2
MAX_BATCH_HISTORY = 100
MODAL_OUTCOME_FIELDS = (
    'option_groups', 'modal_capture_status', 'modal_error', 'modal_attempts',
    'option_capture_method', 'options_schema_version', 'option_tree_complete',
    'options_scope', 'option_raw_artifact', 'toast_modifier_references',
    'api_item_metadata', 'request_context',
    'capture_diagnostic', 'capture_attempts',
)


def modal_outcome(entry):
    status = entry.get('modal_capture_status')
    if status in (MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS, MODAL_FAILED):
        return status
    if entry.get('modal_error'):
        return MODAL_FAILED
    if entry.get('option_groups'):
        return MODAL_CAPTURED
    return None


def modal_attempts(entry):
    attempts = entry.get('modal_attempts')
    if type(attempts) is int and attempts > 0:
        return attempts
    return 1 if modal_outcome(entry) == MODAL_FAILED else 0


def compact_modal_outcome(entry):
    return {key: entry[key] for key in MODAL_OUTCOME_FIELDS if key in entry}


def canonical_menu_entries(entries):
    """Deduplicate by item ID, preferring the ordinary section over Featured."""
    by_id = {}
    for entry in entries:
        item_id = entry.get('item_id')
        if item_id is None or item_id == '':
            continue
        key = str(item_id)
        old = by_id.get(key)
        if old is None or (old.get('section') == FEATURED_ITEMS and entry.get('section') != FEATURED_ITEMS):
            by_id[key] = entry
    return list(by_id.values())


def stored_entries(document):
    harvest = document.get('harvest') or {}
    return canonical_menu_entries(document['result']) + harvest.get('historical_entries', [])


def valid_outcomes(document):
    """Validate each unique receipt once; legacy DOM eligibility is unchanged."""
    if document.get('options_captured', True) is False:
        return {}
    result = {}
    variant_canonicals = {}
    for entry in stored_entries(document):
        key = str(entry.get('item_id') or '')
        if not key or key in result:
            continue
        status = modal_outcome(entry)
        if status in (MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS) and reusable_capture(entry):
            outcome = compact_modal_outcome(entry)
            outcome.setdefault('modal_capture_status', status)
            result[key] = outcome
            canonical = str(entry.get('canonical_source_item_id') or '')
            if canonical and canonical != key and canonical not in variant_canonicals:
                variant_canonicals[canonical] = outcome
    for canonical, outcome in variant_canonicals.items():
        if canonical not in result:
            result[canonical] = outcome
    return result


def failed_outcomes(document, successful_keys=()):
    if document.get('options_captured', True) is False:
        return {}
    successful = set(successful_keys)
    result = {}
    for entry in stored_entries(document):
        key = str(entry.get('item_id') or '')
        if key and key not in result and key not in successful and modal_outcome(entry) == MODAL_FAILED:
            result[key] = {**compact_modal_outcome(entry), 'modal_capture_status': MODAL_FAILED,
                           'modal_attempts': modal_attempts(entry)}
    return result


def preserve_history(harvest, document, visible_keys):
    """Keep disappeared cards/receipts outside the current, parseable inventory."""
    visible = set(visible_keys)
    historical = {}
    for entry in stored_entries(document):
        if entry.get('daypart_variant'):
            continue
        raw_id = entry.get('item_id')
        if raw_id is not None and str(raw_id) not in visible:
            historical[str(raw_id)] = entry
    if historical:
        harvest['historical_entries'] = copy.deepcopy(list(historical.values()))
    else:
        harvest.pop('historical_entries', None)


def sample_incremental_items(
    entries,
    *,
    seed,
    per_section,
    mean_per_section,
    excluded_item_ids,
    target_fraction=None,
    max_per_section=None,
):
    """Use the common capped sampler; return cards in Toast menu order."""
    entries = canonical_menu_entries(entries)
    grouped = {}
    for entry in entries:
        section = str(entry.get('section') or 'Uncategorized')
        grouped.setdefault(section, []).append(str(entry['item_id']))
    selected, section_count = sample_categories(
        {section: grouped[section] for section in sorted(grouped)}, excluded_item_ids,
        mean=mean_per_section, count=per_section, fraction=target_fraction,
        max_per_section=max_per_section, jitter=3, rng=random.Random(seed),
    )
    selected = set(selected)
    return [entry for entry in entries if str(entry['item_id']) in selected], section_count


def select_batch(
    harvest,
    entries,
    successful_keys,
    terminal_keys=(),
    *,
    per_section=None,
    mean_per_section=None,
    target_fraction=None,
    max_per_section=None,
    overlap_rate=0.0,
):
    """Resume the committed queue before drawing under the requested policy."""
    visible = {str(entry['item_id']) for entry in entries}
    resolved = set(successful_keys) | set(terminal_keys)
    old = harvest.get('selection') or {}
    if old.get('kind') not in ('incremental_per_section', 'all_items'):
        old = {}
    fresh = {}

    def sample():
        incremental = per_section is not None or mean_per_section is not None or target_fraction is not None
        fresh.update(kind='incremental_per_section' if incremental else 'all_items',
                     per_section=per_section, mean_per_section=mean_per_section,
                     active_batch_seed=secrets.randbits(63))
        if target_fraction is not None:
            fresh['target_fraction'] = target_fraction
        if max_per_section is not None:
            fresh['max_per_section'] = max_per_section
        if overlap_rate and overlap_rate > 0:
            fresh['overlap_rate'] = overlap_rate
        if incremental:
            selected, _ = sample_incremental_items(
                entries, seed=fresh['active_batch_seed'], per_section=per_section,
                mean_per_section=mean_per_section, target_fraction=target_fraction,
                max_per_section=max_per_section, excluded_item_ids=resolved,
            )
        else:
            selected = entries
        return [str(entry['item_id']) for entry in selected]

    plan = plan_batch(visible, resolved, sample,
                      selected_keys=old.get('active_batch_item_ids', ()),
                      deferred_keys=old.get('active_batch_deferred_item_ids', ()))
    if plan['resumed']:
        selection = copy.deepcopy(old)
    else:
        if old:
            retired = {**copy.deepcopy(old), 'active_batch_deferred_item_ids': plan['previous_deferred_keys']}
            harvest['batch_history'] = (harvest.get('batch_history', []) + [retired])[-MAX_BATCH_HISTORY:]
        selection = fresh
    selection.update(active_batch_item_ids=plan['selected_keys'],
                     active_batch_deferred_item_ids=plan['deferred_keys'],
                     live_unique_item_count=len(visible))
    harvest['selection'] = selection
    revisit_keys = []
    if not plan['resumed'] and overlap_rate and overlap_rate > 0 and plan['pending_keys'] and successful_keys:
        grouped = {}
        for entry in canonical_menu_entries(entries):
            section = str(entry.get('section') or 'Uncategorized')
            grouped.setdefault(section, []).append(str(entry['item_id']))
        seed = (selection.get('active_batch_seed') or 0) ^ 0x5A5A5A
        revisit_keys = sample_overlap_keys(
            grouped, successful_keys, len(plan['pending_keys']),
            overlap_rate=overlap_rate, rng=random.Random(seed),
        )
    return {**plan, 'revisit_keys': revisit_keys}


def progress(harvest, visible_keys, successful_keys, failures):
    """Count current receipts and committed work; reporting never defers keys."""
    visible = set(visible_keys)
    successful = set(successful_keys)
    menu = capture_progress(visible, successful, failures)
    terminal = {key for key, entry in failures.items() if modal_attempts(entry) >= MAX_MODAL_ATTEMPTS}
    terminal = (terminal & visible) - successful
    retryable = (set(failures) & visible) - successful - terminal
    selection = harvest.get('selection') or {}
    active = selection.get('active_batch_item_ids', [])
    batch = resume_batch(active, active, successful | terminal,
                         selection.get('active_batch_deferred_item_ids', ()))
    return {
        'successful': menu['successful'], 'failed': menu['failed'], 'pending': menu['pending'],
        'successful_item_ids': menu['successful_keys'],
        'live_unique_items': menu['selected_items'], 'options_complete': menu['complete'],
        'active_batch_items': batch['active_batch_items'],
        'active_batch_pending': batch['active_batch_pending'], 'deferred_items': batch['deferred_items'],
        'terminal_modal_failure_ids': sorted(terminal), 'retryable_modal_failure_ids': sorted(retryable),
    }


def checkpoint_progress(document,*,output=None):
    """Read-only scheduler view uses exactly the worker's receipt eligibility."""
    valid = valid_outcomes(document)
    failures = failed_outcomes(document, valid)
    visible = [str(entry['item_id']) for entry in canonical_menu_entries(document['result'])]
    result = progress(document.get('harvest') or {}, visible, valid, failures)
    result['inventory_complete'] = verified_discovery(document)
    result['inventory_rechecked'] = verified_discovery(document, require_final=True)
    from toast_observation_history import current_observation
    result['inventory_complete'] = result['inventory_complete'] and current_observation(document,output=output)
    result['inventory_rechecked'] = result['inventory_rechecked'] and current_observation(document,output=output,require_final=True)
    result['artifact_complete'] = document.get('complete') is True and result['options_complete'] and result['inventory_rechecked']
    return result
