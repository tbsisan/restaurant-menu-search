"""SpotOn persistent batches and replayable, age-bounded detail reuse.

Profiles and routes are acquisition details, never receipt identity. Raw evidence
keeps its original timestamps and inventory binding when a later run reuses it.
"""
from copy import deepcopy
from datetime import datetime, timezone
import math
import random
import secrets
import uuid
from zoneinfo import ZoneInfo

from menu_capture_storage import read_artifact
from menu_detail_queue import plan_batch, sample_categories
from spoton_contract import (SpotOnContractError, catalog_task, detail_task, context_key,
                             completion_summary, validate_context)
from spoton_data import decode_source, parse_catalog, parse_item_detail, attach_details
import spoton_observation_history as observations

DEFAULT_MAX_AGE_HOURS = 24.
ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration)


def instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None: raise SpotOnContractError('invalid_capture_window')
    return stamp


def validate_age(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError('Receipt age must be finite and positive')


def fresh(stamp, context, *, max_age_hours=DEFAULT_MAX_AGE_HOURS, clock=None):
    validate_age(max_age_hours); clock = clock or datetime.now(timezone.utc)
    return (0 <= (clock - instant(stamp)).total_seconds() <= max_age_hours * 3600
        and clock.astimezone(ZoneInfo(context['timezone'])).date().isoformat() == context['capture_date']
        and clock < instant(context['order_at']))


def envelope(reference):
    value = decode_source(read_artifact(reference))
    if (value.get('platform') != 'spoton' or type(value.get('schema_version')) is not int or value['schema_version'] != 1
            or not isinstance(value.get('run_id'), str) or not value['run_id']):
        raise SpotOnContractError('invalid_artifact_run_binding')
    return value


def tasks(catalog):
    return {detail_task(r, catalog['context'])['key']: (r, detail_task(r, catalog['context'])) for r in catalog['result']}


def inventory(reference, *, cache=None):
    from spoton_capture_storage import read, validate_setup, validate_runtime, validate_packet
    token = reference['sha256']
    if cache is not None and token in cache: return cache[token]
    saved = envelope(reference); run_id = saved['run_id']; value = read(reference, run_id)
    if saved.get('label') != 'inventory-binding': raise SpotOnContractError('invalid_inventory_proof')
    modern = value.get('kind') == 'verified_inventory' and type(value.get('workflow_version')) is int and value['workflow_version'] == 2
    if not modern and set(value) != {'evidence'}: raise SpotOnContractError('unsupported_inventory_proof')
    evidence = value['evidence']; proof = validate_setup(evidence['setup'], run_id)
    backend, egress = validate_runtime(evidence, run_id)
    packet = validate_packet(evidence['initial_catalog'], catalog_task(proof['context']), proof, run_id)
    bootstrap = read(proof['bootstrap'], run_id)
    catalog = parse_catalog(packet['body'], proof['location'], proof['context'], request_url=packet['requested_url'], recommendations=bootstrap['recommendations'],
                            interpretation_version=value.get('interpretation_version', 1))
    pickup = read(proof['pickup_type'], run_id)
    stamps = [value['started_at'] if modern else backend['verified_at'], backend['verified_at'], egress['verified_at'],
        pickup['native_before']['observed_at'], pickup['started_at'], pickup['finished_at'], pickup['native_after']['observed_at'],
        packet['native_before']['observed_at'], packet['started_at'], packet['finished_at'], packet['native_after']['observed_at']]
    if list(map(instant, stamps)) != sorted(map(instant, stamps)): raise SpotOnContractError('invalid_capture_window')
    if modern:
        validate_age(value['max_age_hours'])
        row = observations.validate_pointer(value['observation'], catalog, [evidence['initial_catalog']], run_id, 'initial')
        if (instant(row['started_at']) != instant(packet['started_at']) or instant(row['finished_at']) != instant(packet['finished_at'])):
            raise SpotOnContractError('observation_window_changed')
    result = {'reference': reference, 'value': value, 'run_id': run_id, 'catalog': catalog, 'context': proof['context'],
              'proof': proof, 'packet': packet, 'finished_at': stamps[-1], 'modern': modern, 'tasks': tasks(catalog)}
    if cache is not None: cache[token] = result
    return result


def item_binding(catalog, row):
    metadata = {k: v for k, v in row['source_metadata'].items() if k != 'position'}
    categories = [{k: s[k] for k in ('section_id', 'name', 'description', 'declared_hours')}
        for s in catalog['sections'] + catalog['hidden_sections'] if s['section_id'] in row['section_ids']]
    return observations.digest({'task': detail_task(row, catalog['context']), 'metadata': metadata,
        'relations': row['source_catalog_relations'], 'categories': sorted(categories, key=lambda s: s['section_id']),
        'declared_hours': catalog['location_settings']['declared_hours']})


def reusable(entry, current, *, max_age_hours=DEFAULT_MAX_AGE_HOURS, clock=None, cache=None):
    from spoton_capture_storage import validate_packet, descriptor
    clock = clock or datetime.now(timezone.utc); old = inventory(entry['inventory'], cache=cache)
    run_id = entry['run_id']
    if old['run_id'] != run_id or old['context'] != current['context'] or old['proof']['identity'] != current['proof']['identity']:
        raise SpotOnContractError('detail_context_changed')
    receipt = entry['receipt']; key = receipt['task_key']; previous = old['tasks']; present = current['tasks']
    if key not in previous or key not in present: raise SpotOnContractError('detail_binding_changed')
    row, task = previous[key]
    if task != present[key][1] or item_binding(old['catalog'], row) != item_binding(current['catalog'], present[key][0]):
        raise SpotOnContractError('detail_binding_changed')
    packet = validate_packet(entry['packet'], task, old['proof'], run_id)
    if instant(packet['native_before']['observed_at']) < instant(old['finished_at']) or instant(packet['native_after']['observed_at']) > clock:
        raise SpotOnContractError('invalid_capture_window')
    parsed = parse_item_detail(packet['body'], current['catalog'], row['item_location_id'], request_url=packet['requested_url'])
    original = parse_item_detail(packet['body'], old['catalog'], row['item_location_id'], request_url=packet['requested_url'])
    checked, supported = descriptor(task, old['context'], packet, entry['packet'], original['coverage'], run_id)
    if receipt != checked or entry['status'] != ('success' if supported else 'partial'):
        raise SpotOnContractError('detail_receipt_changed')
    if original['coverage'] != parsed['coverage']:
        raise SpotOnContractError('parser_evidence_stale')
    original_age = old['value']['max_age_hours'] if old['modern'] else DEFAULT_MAX_AGE_HOURS
    if entry.get('max_age_hours', original_age) != original_age: raise SpotOnContractError('detail_receipt_changed')
    if not fresh(packet['started_at'], old['context'], max_age_hours=min(original_age, max_age_hours), clock=clock):
        raise SpotOnContractError('detail_receipt_stale')
    return {'entry': deepcopy(entry), 'task': task, 'normalized': parsed, 'supported': supported,
            'run_id': run_id, 'captured_at': packet['started_at'], 'finished_at': packet['native_after']['observed_at']}


def scan(work, current, *, max_age_hours=DEFAULT_MAX_AGE_HOURS, clock=None, cache=None):
    results = {}; rejected = []; cache = {} if cache is None else cache
    for key, entry in work['units'].items():
        if key not in current['tasks']: continue
        try:
            value = reusable(entry, current, max_age_hours=max_age_hours, clock=clock, cache=cache)
            if value['task']['key'] != key: raise SpotOnContractError('detail_binding_changed')
            results[key] = value
        except ERRORS as error: rejected.append({'key': key, 'reason': getattr(error, 'code', type(error).__name__)})
    return results, rejected


def validate_policy(mean=None, count=None, seed=None):
    if mean is not None and (isinstance(mean, bool) or not math.isfinite(mean) or mean <= 0): raise ValueError('Invalid category mean')
    if count is not None and (type(count) is not int or count <= 0): raise ValueError('Invalid category count')
    if mean is not None and count is not None: raise ValueError('Choose category count or mean')
    if seed is not None and type(seed) is not int: raise ValueError('Invalid sampling seed')


def successful(results): return {k for k, v in results.items() if v['supported']}


def select(work, current, results, *, requested=None, mean=None, count=None, seed=None, clock=None):
    validate_policy(mean, count, seed); rows = current['tasks']; context = current['context']
    previous = work.get('selection') or {}; scope = context_key(context)
    if previous and 'selected_keys' in previous:
        original = inventory(previous['inventory_reference'])
        validate_selection(previous, original, clock or datetime.now(timezone.utc), allow_new_missing=True)
    # Step-3/4 selections did not commit a batch; their receipts can still migrate.
    if previous and (previous.get('context_key') != scope or 'selected_keys' not in previous):
        work.setdefault('batch_history', []).append({**previous, 'retired_reason': 'context_changed_or_legacy_selection'}); previous = {}
    if requested and requested not in {r['item_location_id'] for r, _ in rows.values()}: raise SpotOnContractError('detail_item_not_in_catalog')
    good = successful(results); eligible = [k for k, (r, _) in rows.items() if k not in good and (not requested or r['item_location_id'] == requested)]
    if seed is None and (mean is not None or count is not None): seed = secrets.randbits(64)
    def sample():
        if requested or mean is None and count is None: return eligible
        categories = {s['section_id']: [] for s in current['catalog']['sections'] + current['catalog']['hidden_sections']}
        for key in eligible:
            for category in rows[key][0]['section_ids']: categories[category].append(key)
        chosen = set(sample_categories(categories, mean=mean, count=count, rng=random.Random(seed))[0])
        return [k for k in eligible if k in chosen]
    plan = plan_batch(rows, good, sample, selected_keys=previous.get('selected_keys', ()), deferred_keys=previous.get('deferred_keys', ()))
    if plan['resumed']:
        if requested and previous.get('requested_item_location_id') != requested:
            raise SpotOnContractError('committed_batch_request_conflict')
        previous['deferred_keys'] = plan['deferred_keys']; work['selection'] = previous
    else:
        if previous: work.setdefault('batch_history', []).append({**previous, 'deferred_keys': plan['previous_deferred_keys'], 'retired_reason': 'exhausted'})
        work['selection'] = {'batch_id': uuid.uuid4().hex, 'context_key': scope, 'selected_keys': plan['selected_keys'],
            'deferred_keys': plan['deferred_keys'], 'inventory_reference': current['reference'],
            'created_at': (clock or datetime.now(timezone.utc)).isoformat(), 'mean_per_category': mean, 'per_category': count,
            'sample_seed': seed, 'requested_item_location_id': requested}
    return plan


def validate_selection(selection, current, finish, *, cache=None, allow_new_missing=False):
    fields = {'batch_id', 'context_key', 'selected_keys', 'deferred_keys', 'inventory_reference', 'created_at',
              'mean_per_category', 'per_category', 'sample_seed', 'requested_item_location_id'}
    if set(selection) != fields or not isinstance(selection['batch_id'], str) or not selection['batch_id']:
        raise SpotOnContractError('invalid_batch_keys')
    validate_policy(selection['mean_per_category'], selection['per_category'], selection['sample_seed'])
    rows = current['tasks']; original = inventory(selection['inventory_reference'], cache=cache)
    for field in ('selected_keys', 'deferred_keys'):
        keys = selection[field]
        if not isinstance(keys, list) or len(set(keys)) != len(keys) or any(not isinstance(k, str) for k in keys):
            raise SpotOnContractError('invalid_batch_keys')
    if (original['context'] != current['context'] or selection['context_key'] != context_key(current['context'])
            or not set(selection['selected_keys']) <= set(original['tasks'])
            or not set(selection['deferred_keys']) <= set(selection['selected_keys'])
            or not allow_new_missing and not set(selection['selected_keys']) - set(rows) <= set(selection['deferred_keys'])):
        raise SpotOnContractError('invalid_batch_keys')
    requested = selection['requested_item_location_id']
    if requested and (requested not in {r['item_location_id'] for r, _ in original['tasks'].values()}
            or any(original['tasks'][k][0]['item_location_id'] != requested for k in selection['selected_keys'])):
        raise SpotOnContractError('invalid_batch_keys')
    if not instant(original['finished_at']) <= instant(selection['created_at']) <= finish:
        raise SpotOnContractError('invalid_batch_chronology')


def progress(current, selection, results, *, baseline=(), usable=True):
    good = successful(results)
    summary = completion_summary(list(current['tasks']), selection['selected_keys'], sorted(good), selection['deferred_keys'],
        inventory_validated=True, context_verified=True, latest_attempt_valid=usable)
    summary.update(new_successful=len(good - set(baseline)), reused_successful=len(good & set(baseline)),
        partial_details=sum(not v['supported'] for v in results.values()), batch_id=selection['batch_id'], worker_scope='persistent_batch')
    return summary


def publication(current, run, evidence, pointers, selection, results, max_age_hours):
    result = attach_details(current['catalog'], [v['normalized'] for v in results.values()])
    baseline = sorted(k for k, v in results.items() if v['run_id'] != run['run_id'] and v['supported'])
    summary = progress(current, selection, results, baseline=baseline)
    result['inventory']['inventory_validated'] = True
    result.update(workflow_version=2, worker_scope='persistent_batch', order_mode_verified=True,
        status='complete' if summary['menu_complete'] else 'partial', complete=summary['menu_complete'], capture_run=deepcopy(run),
        evidence=deepcopy(evidence), discovery_observations=deepcopy(pointers), inventory_proof=current['reference'],
        detail_batch=deepcopy(selection), detail_receipts={k: v['entry'] for k, v in results.items()},
        baseline_keys=baseline, max_age_hours=max_age_hours, completion=summary)
    return result


def validate_publication(value, *, run_id=None, clock=None, max_age_hours=None):
    from spoton_capture_storage import validate_packet
    run = value['capture_run']; ident = run['run_id']; finish = instant(run['finished_at']); cache = {}
    current = inventory(value['inventory_proof'], cache=cache); context = validate_context(value['context']); age = value['max_age_hours']; validate_age(age)
    if (run_id is not None and ident != run_id or not current['modern'] or current['run_id'] != ident or current['context'] != context
            or run['status'] != 'success' or run['started_at'] != current['value']['started_at']
            or run.get('backend') != 'official-camoufox' or run.get('proxy_verified') is not True or run.get('cleanup_verified') is not True
            or age != current['value'].get('max_age_hours')
            or clock is not None and finish > clock): raise SpotOnContractError('invalid_capture_runtime')
    if not fresh(current['packet']['started_at'], context, max_age_hours=age, clock=finish): raise SpotOnContractError('inventory_evidence_stale')
    selection = value['detail_batch']; validate_selection(selection, current, finish, cache=cache)
    evidence = value['evidence']
    if (any(evidence[k] != current['value']['evidence'][k] for k in ('backend', 'egress', 'setup', 'initial_catalog'))
            or value['discovery_observations']['initial'] != current['value']['observation']):
        raise SpotOnContractError('inventory_proof_changed')
    final = validate_packet(evidence['final_catalog'], catalog_task(context), current['proof'], ident)
    from spoton_capture_storage import read
    bootstrap = read(current['proof']['bootstrap'], ident)
    final_catalog = parse_catalog(final['body'], current['proof']['location'], context, request_url=final['requested_url'], recommendations=bootstrap['recommendations'],
                                  interpretation_version=current['catalog'].get('interpretation_version', 1))
    if observations.signature(current['catalog']) != observations.signature(final_catalog): raise SpotOnContractError('inventory_changed_during_capture')
    row = observations.validate_pointer(value['discovery_observations']['final'], final_catalog, [evidence['final_catalog']], ident, 'final')
    if (instant(row['started_at']) != instant(final['started_at']) or instant(row['finished_at']) != instant(final['finished_at'])
            or not instant(current['finished_at']) <= instant(final['native_before']['observed_at']) <= instant(final['native_after']['observed_at']) <= finish):
        raise SpotOnContractError('invalid_capture_window')
    results = {}
    for key, entry in value['detail_receipts'].items():
        detail = reusable(entry, current, max_age_hours=age, clock=finish, cache=cache)
        if detail['task']['key'] != key: raise SpotOnContractError('detail_binding_changed')
        if detail['run_id'] == ident and instant(detail['finished_at']) > instant(final['native_before']['observed_at']):
            raise SpotOnContractError('invalid_capture_window')
        results[key] = detail
    expected = publication(current, run, evidence, value['discovery_observations'], selection, results, age)
    if observations.digest(expected) != observations.digest(value): raise SpotOnContractError('capture_projection_changed')
    if clock is not None:
        limit = age if max_age_hours is None else min(age, max_age_hours); validate_age(limit)
        if not fresh(current['packet']['started_at'], context, max_age_hours=limit, clock=clock): raise SpotOnContractError('inventory_evidence_stale')
        for detail in results.values():
            origin = inventory(detail['entry']['inventory'], cache=cache)
            original_age = origin['value']['max_age_hours'] if origin['modern'] else DEFAULT_MAX_AGE_HOURS
            if not fresh(detail['captured_at'], context, max_age_hours=min(limit, original_age), clock=clock): raise SpotOnContractError('detail_receipt_stale')
    return current, results
