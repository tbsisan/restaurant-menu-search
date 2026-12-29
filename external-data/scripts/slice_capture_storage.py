"""Slice receipts over shared atomic/hash-verified storage; no browser calls."""
import copy
from datetime import datetime, timezone
import hashlib
import json
import re
from pathlib import Path
import uuid
import math
from zoneinfo import ZoneInfo

from menu_capture_storage import atomic_json, atomic_write, read_artifact, load_checkpoint, CheckpointError
from menu_options_storage import REF_PREFIX, STORAGE_VERSION, TABLE_KEY, VERSION_KEY
from slice_contract import (require_supported, validate_identity, validate_context, detail_task, canonical_url, stable_id,
                            context_key, completion_summary, SliceContractError)
from slice_browser import (observation, validate_packet, validate_native_item, options_url, native_initial_selections)
from slice_data import parse_catalog, parse_options, rendered_snapshot, validate_rendered, strict_json

_GROUP_REF_RE = re.compile('^' + re.escape(REF_PREFIX) + r'[0-9a-f]{10}$')


def _group_ref_id(group):
    encoded = json.dumps(group, sort_keys=True, separators=(',', ':'),
                         ensure_ascii=False, allow_nan=False).encode('utf-8')
    return REF_PREFIX + hashlib.sha256(encoded).hexdigest()[:10]


def compact_slice_capture(doc):
    """Losslessly deduplicate Slice variant option_groups into option_groups_table.

    Elides only the derivable ``group_key == f"variant:{variant_id}/group:{platform_group_id}"``
    so shared addon groups across products intern cleanly and expand back bit-for-bit.
    """
    if not isinstance(doc, dict) or not isinstance(doc.get('result'), list):
        return copy.deepcopy(doc)
    working = expand_slice_capture(doc) if (TABLE_KEY in doc or VERSION_KEY in doc) else doc
    table = {}
    out = {k: copy.deepcopy(v) for k, v in working.items() if k not in (TABLE_KEY, VERSION_KEY)}
    for row in out['result']:
        if not isinstance(row, dict) or not isinstance(row.get('variants'), list):
            continue
        for variant in row['variants']:
            if not isinstance(variant, dict):
                continue
            groups = variant.get('option_groups')
            if not isinstance(groups, list) or not groups:
                continue
            vid = variant.get('variant_id')
            refs = []
            for group in groups:
                if not isinstance(group, dict):
                    refs.append(group)
                    continue
                gc = copy.deepcopy(group)
                pid = gc.get('platform_group_id')
                if isinstance(vid, str) and isinstance(pid, str) and gc.get('group_key') == f'variant:{vid}/group:{pid}':
                    gc.pop('group_key')
                gid = _group_ref_id(gc)
                if gid in table and table[gid] != gc:
                    raise SliceContractError('option_groups_hash_collision')
                table[gid] = gc
                refs.append(gid)
            variant['option_groups'] = refs
    if table:
        out[VERSION_KEY] = STORAGE_VERSION
        out[TABLE_KEY] = table
    return out


def expand_slice_capture(doc):
    """Transparently expand option_groups_table refs back to inline option_groups.

    Legacy documents without ``option_groups_table`` are returned unchanged.
    Malformed tables, wrong versions, mismatched content hashes, dangling refs,
    and unreferenced table entries are rejected explicitly.
    """
    if not isinstance(doc, dict) or (TABLE_KEY not in doc and VERSION_KEY not in doc):
        return doc
    if type(doc.get(VERSION_KEY)) is not int or doc.get(VERSION_KEY) != STORAGE_VERSION:
        raise SliceContractError('invalid_option_groups_table')
    table = doc.get(TABLE_KEY)
    if not isinstance(table, dict) or not table:
        raise SliceContractError('invalid_option_groups_table')
    for gid, entry in table.items():
        if not isinstance(gid, str) or not _GROUP_REF_RE.fullmatch(gid) or not isinstance(entry, dict):
            raise SliceContractError('invalid_option_groups_table')
        if _group_ref_id(entry) != gid:
            raise SliceContractError('invalid_option_groups_table')
    out = {k: copy.deepcopy(v) for k, v in doc.items() if k not in (TABLE_KEY, VERSION_KEY)}
    used = set()
    rows = out.get('result')
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('variants'), list):
                continue
            for variant in row['variants']:
                if not isinstance(variant, dict):
                    continue
                groups = variant.get('option_groups')
                if not isinstance(groups, list):
                    continue
                vid = variant.get('variant_id')
                expanded = []
                for item in groups:
                    if isinstance(item, str):
                        if item not in table:
                            raise SliceContractError('invalid_option_groups_table')
                        used.add(item)
                        gc = copy.deepcopy(table[item])
                        if 'group_key' not in gc and isinstance(vid, str) and isinstance(gc.get('platform_group_id'), str):
                            gc['group_key'] = f'variant:{vid}/group:{gc["platform_group_id"]}'
                        expanded.append(gc)
                    elif isinstance(item, dict):
                        expanded.append(item)
                    else:
                        raise SliceContractError('invalid_option_groups_table')
                variant['option_groups'] = expanded
    if used != set(table):
        raise SliceContractError('invalid_option_groups_table')
    return out


def read_slice_capture(path):
    """Read a Slice capture JSON file and transparently expand option_groups_table."""
    raw = strict_json(Path(path).read_text(encoding='utf-8'))
    return expand_slice_capture(raw)


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def artifact(output, label, value, run_id):
    path = Path(output); directory = path.parent / (path.stem + '-raw')
    fields = {}
    if label in ('catalog-response', 'native-inventory') and isinstance(value, dict):
        for key in ('body', 'html'):
            if not isinstance(value.get(key), str): continue
            content = value[key].encode(); checksum = hashlib.sha256(content).hexdigest()
            blob = directory / ('source-body-' + checksum + '.txt')
            if blob.exists() and blob.read_bytes() != content:
                damaged = blob.read_bytes()
                atomic_write(blob.with_name(blob.name + '.damaged-' + hashlib.sha256(damaged).hexdigest()), damaged)
            if not blob.exists() or blob.read_bytes() != content: atomic_write(blob, content)
            fields[key] = {'path': str(blob.resolve()), 'sha256': checksum}
        if fields: value = {k: v for k, v in value.items() if k not in fields}
    return atomic_json(directory / (label + '-' + uuid.uuid4().hex + '.json'), {
        'schema_version': 1, 'platform': 'slice', 'run_id': run_id, 'label': label,
        'captured_at': now(), 'data': value,
        **({'storage_format': 'slice-body-reference-v1', 'body_artifacts': fields} if fields else {})})


def read(reference, run_id):
    saved = envelope(reference)
    if (not isinstance(saved, dict) or type(saved.get('schema_version')) is not int or saved['schema_version'] != 1
            or saved.get('platform') != 'slice' or saved.get('run_id') != run_id or 'data' not in saved):
        raise SliceContractError('invalid_artifact_run_binding')
    return saved['data']


def load_work(output, source_url):
    path = Path(str(output) + '.checkpoint.json')
    work = load_checkpoint(path, schema_version=1, fields={
        'platform': str, 'source_url': str, 'order_mode': str, 'entries': dict,
        'stages': list, 'captures': list, 'status': str})
    published = load_checkpoint(output)
    if published is not None:
        try:
            published = expand_slice_capture(published)
            require_supported(order_mode=published.get('order_mode'), source_schema=published.get('source_schema'),
                              schema_version=published.get('schema_version'))
        except SliceContractError:
            raise CheckpointError(output, 'slice_output_identity_or_schema') from None
        if (published.get('platform') != 'slice' or published.get('source_url') != source_url
                or published.get('order_mode') != 'pickup'):
            raise CheckpointError(output, 'slice_output_identity_or_schema')
        if work is None:
            raise CheckpointError(path, 'slice_missing_checkpoint_for_existing_output')
    if work is None:
        return {'schema_version': 1, 'platform': 'slice', 'source_url': source_url,
                'order_mode': 'pickup', 'entries': {}, 'stages': [], 'captures': [], 'status': 'new',
                'workflow_version': 2, 'selection': {}, 'batch_history': []}
    if (work.get('platform') != 'slice' or work.get('source_url') != source_url or work.get('order_mode') != 'pickup'
            or not isinstance(work.get('entries'), dict) or not isinstance(work.get('stages'), list)
            or not isinstance(work.get('captures'), list)):
        raise CheckpointError(path, 'slice_checkpoint_identity_or_schema')
    if any(not isinstance(entry, dict) or not isinstance(entry.get('history'), list) for entry in work['entries'].values()):
        raise CheckpointError(path, 'slice_checkpoint_entry_schema')
    from slice_detail_queue import validate_selection
    try:
        if work.get('workflow_version') is not None and (type(work['workflow_version']) is not int or work['workflow_version'] != 2):
            raise ValueError('unsupported workflow')
        if work.get('workflow_version') == 2:
            if not isinstance(work.get('selection'), dict) or not isinstance(work.get('batch_history'), list):
                raise ValueError('missing queue state')
            if work['selection']: validate_selection(work['selection'])
            for selection in work['batch_history']: validate_selection(selection)
        else:
            # Step 3/4 receipts need their immutable originating publication.
            # Attaching that witness does not change hashes or renew timestamps.
            main_ref = None
            for reference in work['captures']:
                try:
                    saved = envelope(reference)['data']
                    if saved.get('workflow_version') is not None: continue
                    if saved == published: main_ref = reference
                    key = detail_task(next(p for p in saved['result'] if p['item_id'] == saved['selected_product_id']), saved['context'])['key']
                    entry = work['entries'].get(key)
                    if entry and entry.get('receipt') == saved['detail_receipt']: entry['origin'] = reference
                except (OSError, ValueError, KeyError, TypeError, StopIteration):
                    continue  # Bad individual witnesses become pending, never invented successes.
            previous = work.get('selection')
            if previous:
                if main_ref is None: raise ValueError('legacy selection has no immutable origin')
                inventory = read_inventory(main_ref)
                work['inventory'] = main_ref
                previous.update(inventory_reference=main_ref, selection_mode='legacy_one_product',
                    created_at=inventory['finished_at'], max_age_hours=24., eligible_keys=previous['selected_keys'][:],
                    requested_item_ids=[published['selected_product_id']], successful_at_selection={},
                    eligible_categories=1, mean_per_category=None, per_category=None, sample_seed=None)
                validate_selection(previous)
            work.setdefault('selection', {})
            work['batch_history'] = []
            work['workflow_version'] = 2
        for key, entry in work['entries'].items():
            if (not isinstance(key, str) or not key or entry.get('status') not in
                    ('capturing', 'success', 'failed', 'interrupted', 'invalidated') or
                    not isinstance(entry.get('product_id'), str) or entry.get('status') == 'success' and not isinstance(entry.get('receipt'), dict)):
                raise ValueError('invalid detail entry')
            stable_id(entry['product_id'])
        if 'run_id' in work and (not isinstance(work['run_id'], str) or not work['run_id']): raise ValueError('invalid run identity')
        if work.get('context') is not None: validate_context(work['context'])
        for field in ('attempt_started_at',):
            if field in work: instant(work[field])
    except (ValueError, KeyError, TypeError) as error:
        raise CheckpointError(path, 'slice_checkpoint_queue_schema', type(error).__name__) from error
    return work


def validate_catalog_context(catalog):
    """An initial SSR default is unbound; a contradictory commitment is not."""
    state = catalog.get('source_fulfillment', {})
    for key in ('current', 'fulfilment', 'options', 'confirmed'):
        if not isinstance(state, dict):
            raise SliceContractError('invalid_catalog_order_state')
        state = state.get(key)
    if not isinstance(state, dict) or any(type(state.get(k)) is not bool for k in ('initialState', 'forDelivery', 'forLater')):
        raise SliceContractError('invalid_catalog_order_state')
    if state['initialState'] is False and (state['forDelivery'] is not False or state['forLater'] is not False):
        raise SliceContractError('catalog_mode_conflict')


def validate_legacy_capture(capture, *, run_id=None):
    """Replay the fixed step-3/4 one-product format for backwards compatibility.

    Current age/reuse eligibility is derived separately by the fleet reader.
    """
    require_supported(order_mode=capture.get('order_mode'), source_schema=capture.get('source_schema'),
                      schema_version=capture.get('schema_version'))
    context = validate_context(capture['context'])
    run = capture['capture_run']
    ident = validate_identity(capture['restaurant'], capture['source_url'], expected_shop_id=context['shop_id'])
    if (capture.get('platform') != 'slice' or capture.get('order_mode_verified') is not True
            or capture.get('complete') is not False or capture.get('status') != 'partial'
            or run.get('backend') != 'official-camoufox' or run.get('proxy_verified') is not True
            or run.get('status') != 'success' or not isinstance(run.get('run_id'), str)
            or not run['run_id'] or run_id is not None and run['run_id'] != run_id
            or context['web_slug'] != ident['web_slug']):
        raise SliceContractError('invalid_partial_capture_header')
    run_id = run['run_id']
    evidence = capture['evidence']
    health = read(evidence['backend'], run_id)
    egress = read(evidence['egress'], run_id)
    if not isinstance(health, dict) or health.get('backend') != 'official-camoufox' or health.get('verified') is not True:
        raise SliceContractError('invalid_backend_evidence')
    if (not isinstance(egress, dict) or egress.get('verified') is not True or egress.get('method') != 'browser_ip_echo_vs_direct'
            or egress.get('browser_sha256') == egress.get('direct_sha256')
            or any(not isinstance(egress.get(k), str) or not re.fullmatch(r'[0-9a-f]{64}', egress[k]) for k in ('browser_sha256', 'direct_sha256'))):
        raise SliceContractError('invalid_egress_evidence')
    source = read(evidence['catalog'], run_id)
    validate_packet(source, context, capture['source_url'], api=False)
    catalog = parse_catalog(source['body'], source['url'], requested_url=capture['source_url'],
                            expected_shop_id=ident['shop_id'], include_ratings=False)
    # SSR's initial default is unbound metadata. A committed contradictory mode
    # is different and cannot be accepted as pickup.
    validate_catalog_context(catalog)
    prepared = read(evidence['fulfillment'], run_id)
    observation(context, prepared)
    selected_id = capture['selected_product_id']
    candidates = [p for p in catalog['result'] if p['item_id'] == selected_id]
    if len(candidates) != 1:
        raise SliceContractError('selected_product_missing')
    product = candidates[0]
    task = detail_task(product, context)
    receipt_ref = capture['detail_receipt']
    receipt = read(receipt_ref, run_id)
    if receipt.get('context') != context or receipt.get('task') != task:
        raise SliceContractError('invalid_detail_binding')
    response = read(receipt['response'], run_id)
    validate_packet(response, context, options_url(context, product), api=True)
    detailed = parse_options(response['body'], product, ident['shop_id'])
    if receipt.get('normalized') != detailed:
        raise SliceContractError('detail_normalization_mismatch')
    native = read(receipt['native'], run_id)
    native_check = validate_native_item(native, detailed, context)
    if capture.get('native_check') != native_check:
        raise SliceContractError('invalid_native_check')
    inventory = read(evidence['inventory'], run_id)
    from slice_contract import verify_fulfillment
    verify_fulfillment(context, observation(context, inventory['context_before']), observation(context, inventory['context_after']))
    validate_rendered(catalog, rendered_snapshot(inventory['html'], inventory['url']))
    expected = copy.deepcopy(catalog['result'])
    for row in expected:
        if row['item_id'] == selected_id:
            row.update(copy.deepcopy(detailed), option_receipt=receipt_ref)
        row.update(order_mode='pickup', order_mode_verified=True)
    changed_fields = {'result', 'order_mode', 'order_mode_verified', 'complete', 'validation'}
    expected_validation = {**catalog['validation'], 'fulfillment_verified': True,
                           'fulfillment_method': 'native_committed_order_controls'}
    if (capture.get('result') != expected or capture.get('validation') != expected_validation
            or any(capture.get(k) != catalog[k] for k in catalog.keys() - changed_fields)):
        raise SliceContractError('capture_normalization_mismatch')
    keys = [detail_task(p, context)['key'] for p in catalog['result']]
    completion = completion_summary(keys, [task['key']], [task['key']], inventory_validated=True)
    completion.update(menu_complete=False, complete=False, restaurant_complete=False, worker_scope='one_product')
    if capture.get('completion') != completion:
        raise SliceContractError('invalid_partial_completion')
    batch = capture.get('detail_batch', {})
    if (batch.get('selected_keys') != [task['key']] or batch.get('context_key') != context_key(context)
            or batch.get('deferred_keys') != [] or batch.get('batch_id') != run_id
            or batch.get('inventory_reference') != evidence['catalog']):
        raise SliceContractError('invalid_one_product_batch')
    try:
        instants = [datetime.fromisoformat(x) for x in (
            run['started_at'], egress['verified_at'], prepared['observed_at'], source['context_before']['observed_at'],
            source['context_after']['observed_at'], response['context_before']['observed_at'],
            response['context_after']['observed_at'], native['context_before']['observed_at'],
            native['context_after']['observed_at'], inventory['context_before']['observed_at'],
            inventory['context_after']['observed_at'], run['finished_at'])]
        if any(i.utcoffset() is None for i in instants) or instants != sorted(instants):
            raise ValueError('unordered evidence')
    except (ValueError, TypeError, KeyError):
        raise SliceContractError('invalid_evidence_timeline') from None
    return {'status': 'partial', 'selected_product_id': selected_id,
            'captured_products': 1, 'inventory_products': len(keys), 'native_check': native_check, 'complete': False}


DEFAULT_MAX_AGE_HOURS = 24.
ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError)


def instant(value):
    value = datetime.fromisoformat(value)
    if value.utcoffset() is None: raise SliceContractError('invalid_evidence_timeline')
    return value


def validate_age(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError('Receipt age must be positive and finite')


def envelope(reference):
    value = strict_json(read_artifact(reference))
    if (not isinstance(value, dict) or type(value.get('schema_version')) is not int or value['schema_version'] != 1 or
            value.get('platform') != 'slice' or not isinstance(value.get('run_id'), str) or not value['run_id'] or
            not isinstance(value.get('data'), dict)):
        raise SliceContractError('invalid_artifact_run_binding')
    instant(value['captured_at'])
    if 'storage_format' in value:
        fields = value.get('body_artifacts')
        if (value['storage_format'] != 'slice-body-reference-v1' or not isinstance(fields, dict) or not fields or
                set(fields)-{'body', 'html'} or set(fields) & set(value['data'])):
            raise SliceContractError('invalid_artifact_body_binding')
        for key, reference in fields.items(): value['data'][key] = read_artifact(reference).decode()
    if TABLE_KEY in value['data'] or VERSION_KEY in value['data']:
        value['data'] = expand_slice_capture(value['data'])
    return value


def fresh(stamp, context, *, max_age_hours=DEFAULT_MAX_AGE_HOURS, clock=None):
    validate_age(max_age_hours)
    clock = clock or datetime.now(timezone.utc)
    if clock.utcoffset() is None: raise ValueError('Aware clock required')
    return (0 <= (clock-instant(stamp)).total_seconds() <= max_age_hours*3600 and
        clock.astimezone(ZoneInfo(context['timezone'])).date().isoformat() == context['capture_date'])


def read_inventory(reference, *, cache=None, clock=None):
    """Replay native-committed catalog/runtime proofs, without trusting counters."""
    clock = clock or datetime.now(timezone.utc)
    key = digest(reference)
    if cache is not None and key in cache: return cache[key]
    saved = envelope(reference); value = saved['data']; run_id = saved['run_id']
    legacy = value.get('platform') == 'slice' and value.get('workflow_version') is None
    if legacy:
        run = value['capture_run']
        if run.get('run_id') != run_id or run.get('backend') != 'official-camoufox' or run.get('proxy_verified') is not True:
            raise SliceContractError('invalid_inventory_runtime')
        start = run['started_at']
    else:
        if value.get('kind') != 'verified_inventory' or type(value.get('schema_version')) is not int or value['schema_version'] != 1:
            raise SliceContractError('invalid_inventory_proof')
        start = value['started_at']
    context = validate_context(value['context']); evidence = value['evidence']
    source_url = canonical_url(value['source_url'])
    health, egress = read(evidence['backend'], run_id), read(evidence['egress'], run_id)
    if health.get('backend') != 'official-camoufox' or health.get('verified') is not True:
        raise SliceContractError('invalid_backend_evidence')
    if (egress.get('verified') is not True or egress.get('method') != 'browser_ip_echo_vs_direct' or
            egress.get('browser_sha256') == egress.get('direct_sha256') or
            any(not isinstance(egress.get(k), str) or not re.fullmatch('[0-9a-f]{64}', egress[k]) for k in ('browser_sha256', 'direct_sha256'))):
        raise SliceContractError('invalid_egress_evidence')
    prepared = read(evidence['fulfillment'], run_id); observation(context, prepared)
    packet = read(evidence['catalog'], run_id); validate_packet(packet, context, source_url, api=False)
    # Historical proofs predate ratings, even when the raw page contained a score.
    catalog = parse_catalog(packet['body'], packet['url'], requested_url=source_url, expected_shop_id=context['shop_id'],
                            observed_at=packet['context_before']['observed_at'], include_ratings=value.get('include_ratings') is True)
    validate_catalog_context(catalog)
    if catalog['restaurant']['web_slug'] != context['web_slug'] or catalog['timezone'] != context['timezone']:
        raise SliceContractError('inventory_context_changed')
    stamps = [start, egress['verified_at'], prepared['observed_at'],
              packet['context_before']['observed_at'], packet['context_after']['observed_at'], saved['captured_at']]
    times = [instant(s) for s in stamps]
    if times != sorted(times) or times[-1] > clock: raise SliceContractError('invalid_evidence_timeline')
    pointer = value.get('observation')
    if pointer is not None:
        from slice_observation_history import binding
        binding(pointer, catalog, context, evidence['catalog'], run_id)
    elif value.get('observation_system'):
        raise SliceContractError('missing_inventory_observation')
    result = {'catalog': catalog, 'context': context, 'run_id': run_id, 'started_at': start,
        'finished_at': packet['context_after']['observed_at'], 'catalog_at': packet['context_before']['observed_at'],
        'evidence': evidence, 'reference': reference}
    if cache is not None: cache[key] = result
    return result


def read_detail(reference, product, context, *, origin=None, max_age_hours=DEFAULT_MAX_AGE_HOURS, clock=None, cache=None):
    """A receipt proves every size, its source inventory, native UI and age."""
    clock = clock or datetime.now(timezone.utc)
    validate_age(max_age_hours)
    saved = envelope(reference); receipt = saved['data']; run_id = saved['run_id']
    if receipt.get('schema_version') == 2 and type(receipt['schema_version']) is int:
        inventory = read_inventory(receipt['inventory'], cache=cache, clock=clock)
    elif receipt.get('schema_version') == 1 and type(receipt['schema_version']) is int and origin is not None:
        parent = envelope(origin)['data']
        if parent.get('workflow_version') is not None or parent.get('detail_receipt') != reference:
            raise SliceContractError('invalid_legacy_receipt_origin')
        inventory = read_inventory(origin, cache=cache, clock=clock)
    else: raise SliceContractError('missing_detail_inventory_proof')
    if inventory['context'] != context or inventory['run_id'] != run_id or receipt.get('context') != context:
        raise SliceContractError('detail_context_changed')
    original = next((p for p in inventory['catalog']['result'] if p['item_id'] == product['item_id']), None)
    task = detail_task(product, context)
    if original is None or detail_task(original, context) != task or receipt.get('task') != task:
        raise SliceContractError('invalid_detail_binding')
    if set(original['section_ids']) != set(product['section_ids']): raise SliceContractError('detail_inventory_changed')
    packet = read(receipt['response'], run_id)
    validate_packet(packet, context, options_url(context, original), api=True)
    rebuilt = parse_options(packet['body'], original, context['shop_id'])
    if rebuilt != receipt.get('normalized'): raise SliceContractError('detail_normalization_mismatch')
    native = read(receipt['native'], run_id)
    check = validate_native_item(native, rebuilt, context)
    initial = {}
    if 'native_initial_selections' in receipt:
        initial['native_initial_selections'] = native_initial_selections(native, rebuilt)
        if receipt['native_initial_selections'] != initial['native_initial_selections']:
            raise SliceContractError('native_initial_selections_mismatch')
    stamps = [inventory['finished_at'], packet['context_before']['observed_at'], packet['context_after']['observed_at'],
              native['context_before']['observed_at'], native['context_after']['observed_at'], saved['captured_at']]
    times = [instant(s) for s in stamps]
    if times != sorted(times) or times[-1] > clock: raise SliceContractError('invalid_evidence_timeline')
    captured_at = packet['context_before']['observed_at']
    if not fresh(captured_at, context, clock=clock, max_age_hours=max_age_hours):
        raise SliceContractError('detail_receipt_stale')
    return {'normalized': parse_options(packet['body'], product, context['shop_id']), 'receipt': reference,
        'captured_at': captured_at, 'run_id': run_id, 'native_check': check, **initial, **({'origin': origin} if origin else {})}


def scan_details(work, catalog, context, *, max_age_hours=DEFAULT_MAX_AGE_HOURS, clock=None, cache=None):
    cache = {} if cache is None else cache
    successful, rejected = {}, []
    for product in catalog['result']:
        key = detail_task(product, context)['key']; entry = work['entries'].get(key, {})
        if entry.get('status') != 'success': continue
        try:
            successful[key] = read_detail(entry['receipt'], product, context, origin=entry.get('origin'),
                max_age_hours=max_age_hours, clock=clock, cache=cache)
        except ERRORS as error:
            rejected.append({'key': key, 'product_id': product['item_id'], 'reason': getattr(error, 'code', type(error).__name__)})
    return successful, rejected


def validate_selection_proof(selection, *, cache=None, clock=None, strict_exclusions=False):
    from slice_detail_queue import validate_selection
    from menu_detail_queue import sample_categories
    import random
    validate_selection(selection)
    clock = clock or datetime.now(timezone.utc)
    inventory = read_inventory(selection['inventory_reference'], cache=cache, clock=clock)
    context, catalog = inventory['context'], inventory['catalog']
    if selection['context_key'] != context_key(context): raise SliceContractError('batch_context_changed')
    created = instant(selection['created_at'])
    if not instant(inventory['finished_at']) <= created <= clock: raise SliceContractError('invalid_batch_chronology')
    tasks = {detail_task(p, context)['key']: p for p in catalog['result']}
    if not set(selection['selected_keys']) <= set(tasks): raise SliceContractError('batch_inventory_changed')
    if selection['selection_mode'] == 'legacy_one_product':
        if len(selection['selected_keys']) != 1: raise SliceContractError('invalid_legacy_batch')
        return []
    issues = []
    for key, witness in selection['successful_at_selection'].items():
        if key not in tasks: raise SliceContractError('invalid_batch_exclusion')
        try:
            read_detail(witness['receipt'], tasks[key], context, origin=witness.get('origin'),
                max_age_hours=selection['max_age_hours'], clock=created, cache=cache)
        except ERRORS as error:
            if strict_exclusions: raise
            # A later damaged historical witness must not prevent recapturing
            # that item. Preserve the committed draw; current receipt scans
            # independently put the item back in the menu's pending inventory.
            issues.append({'area': 'historical_batch_exclusion', 'key': key,
                'reason': getattr(error, 'code', type(error).__name__), 'blocking': False})
    wanted = set(selection['requested_item_ids'])
    if not wanted <= {p['item_id'] for p in tasks.values()}: raise SliceContractError('requested_product_missing')
    eligible = [k for k, p in tasks.items() if k not in selection['successful_at_selection'] and (not wanted or p['item_id'] in wanted)]
    if eligible != selection['eligible_keys']: raise SliceContractError('batch_eligibility_changed')
    by_id = {p['item_id']: k for k, p in tasks.items()}
    groups = {s['section_id']: [by_id[i] for i in s['item_ids'] if i in by_id and (not wanted or i in wanted)] for s in catalog['sections']}
    if selection['selection_mode'].endswith('_per_category'):
        chosen, categories = sample_categories(
            groups,
            selection['successful_at_selection'],
            mean=selection.get('mean_per_category'),
            count=selection.get('per_category'),
            fraction=selection.get('target_fraction'),
            max_per_section=selection.get('max_per_section'),
            finish_tail=selection.get('finish_tail'),
            rng=random.Random(selection['sample_seed']),
        )
    else:
        chosen = eligible
        categories = sum(any(k not in selection['successful_at_selection'] for k in g) for g in groups.values())
    if selection['selected_keys'] != [k for k in tasks if k in chosen] or categories != selection['eligible_categories']:
        raise SliceContractError('batch_draw_changed')
    return issues


def seal(capture, output):
    canonical = expand_slice_capture(capture)
    payload = {k: v for k, v in canonical.items() if k != 'runtime_receipt'}
    capture['runtime_receipt'] = artifact(output, 'runtime', {'capture_sha256': digest(payload), 'run': canonical['capture_run']},
                                          canonical['capture_run']['run_id'])


def publication_catalog(capture, *, run_id=None, clock=None, cache=None):
    """Validate a publication's catalog/runtime independently of detail expiry."""
    clock = clock or datetime.now(timezone.utc)
    capture = expand_slice_capture(capture)
    if capture.get('workflow_version') is None:
        validate_legacy_capture(capture, run_id=run_id)
        return None  # Legacy import is handled through its immutable checkpoint reference.
    require_supported(order_mode=capture.get('order_mode'), source_schema=capture.get('source_schema'), schema_version=capture.get('schema_version'))
    run = capture['capture_run']; current_run = run['run_id']
    if (capture.get('workflow_version') != 2 or type(capture['workflow_version']) is not int or
            capture.get('platform') != 'slice' or run_id is not None and current_run != run_id or
            run.get('status') != 'success' or run.get('backend') != 'official-camoufox' or run.get('proxy_verified') is not True or
            capture.get('order_mode_verified') is not True): raise SliceContractError('invalid_capture_header')
    payload = {k: v for k, v in capture.items() if k != 'runtime_receipt'}
    if read(capture['runtime_receipt'], current_run) != {'capture_sha256': digest(payload), 'run': run}:
        raise SliceContractError('invalid_runtime_seal')
    inventory = read_inventory(capture['inventory_proof'], cache=cache, clock=clock)
    context, catalog = inventory['context'], inventory['catalog']
    if (capture['context'] != context or inventory['run_id'] != current_run or run['started_at'] != inventory['started_at'] or
            capture['source_url'] != catalog['source_url'] or run['finished_at'] != capture['evaluated_at']):
        raise SliceContractError('capture_inventory_changed')
    expected_evidence = {k: inventory['evidence'][k] for k in ('backend', 'egress', 'fulfillment', 'catalog')}
    if any(capture['evidence'].get(k) != v for k, v in expected_evidence.items()): raise SliceContractError('capture_inventory_changed')
    final = read(capture['evidence']['inventory'], current_run)
    observation(context, final['context_before']); observation(context, final['context_after'])
    validate_rendered(catalog, rendered_snapshot(final['html'], final['url']))
    initial_pointer = envelope(capture['inventory_proof'])['data'].get('observation')
    pointers = capture.get('discovery_observations')
    if initial_pointer is not None or pointers is not None:
        from slice_observation_history import binding, same_inventory
        if not isinstance(pointers, dict) or pointers.get('initial') != initial_pointer or initial_pointer is None:
            raise SliceContractError('capture_observation_changed')
        final_catalog = parse_catalog(final['html'], final['url'], requested_url=catalog['source_url'], expected_shop_id=context['shop_id'])
        validate_catalog_context(final_catalog)
        binding(pointers['final'], final_catalog, context, capture['evidence']['inventory'], current_run)
        if not same_inventory(catalog, final_catalog): raise SliceContractError('final_catalog_changed')
    if not instant(inventory['finished_at']) <= instant(final['context_before']['observed_at']) <= instant(final['context_after']['observed_at']) <= instant(run['finished_at']) <= clock:
        raise SliceContractError('invalid_evidence_timeline')
    if capture.get('validation') != {**catalog['validation'], 'fulfillment_verified': True, 'fulfillment_method': 'native_committed_order_controls'}:
        raise SliceContractError('capture_normalization_mismatch')
    changed = {'result', 'order_mode', 'order_mode_verified', 'complete', 'validation'}
    if any(capture.get(k) != catalog[k] for k in catalog.keys()-changed): raise SliceContractError('capture_normalization_mismatch')
    rows = capture['result']
    if not isinstance(rows, list) or len(rows) != len(catalog['result']): raise SliceContractError('capture_normalization_mismatch')
    for expected, row in zip(catalog['result'], rows):
        for key in expected.keys()-{'variants', 'options_captured', 'option_capture_status'}:
            if row.get(key) != expected[key]: raise SliceContractError('capture_normalization_mismatch')
        if row.get('order_mode') != 'pickup' or row.get('order_mode_verified') is not True: raise SliceContractError('capture_normalization_mismatch')
    validate_selection_proof(capture['detail_batch'], cache=cache, clock=clock)
    return inventory


def validate_capture(capture, *, run_id=None, clock=None):
    capture = expand_slice_capture(capture)
    if capture.get('workflow_version') is None: return validate_legacy_capture(capture, run_id=run_id)
    from slice_detail_queue import progress
    cache = {}; inventory = publication_catalog(capture, run_id=run_id, clock=clock, cache=cache)
    catalog, context = inventory['catalog'], inventory['context']
    evaluated = instant(capture['evaluated_at']); age = capture['max_age_hours']; validate_age(age)
    if not fresh(inventory['catalog_at'], context, max_age_hours=age, clock=evaluated): raise SliceContractError('inventory_stale_at_publication')
    successful = {}
    tasks = {detail_task(p, context)['key']: p for p in catalog['result']}
    for product, row in zip(catalog['result'], capture['result']):
        expected = copy.deepcopy(product)
        if row.get('options_captured') is True:
            value = read_detail(row['option_receipt'], product, context, origin=row.get('option_origin'),
                                max_age_hours=age, clock=evaluated, cache=cache)
            expected.update(value['normalized'], option_receipt=value['receipt'])
            if value.get('origin'): expected['option_origin'] = value['origin']
            if 'native_initial_selections' in value: expected['native_initial_selections'] = value['native_initial_selections']
            successful[detail_task(product, context)['key']] = value
        expected.update(order_mode='pickup', order_mode_verified=True)
        if row != expected: raise SliceContractError('capture_normalization_mismatch')
    baseline = capture['baseline_keys']
    if not isinstance(baseline, list) or len(baseline) != len(set(baseline)) or not set(baseline) <= set(tasks):
        raise SliceContractError('invalid_run_baseline')
    value = progress({'selection': capture['detail_batch']}, tasks, successful, inventory_validated=True, initial_successful=baseline)
    if capture['completion'] != value or capture['complete'] is not value['menu_complete'] or capture['status'] != ('complete' if value['menu_complete'] else 'partial'):
        raise SliceContractError('invalid_completion')
    if len(successful) == 1:
        product_id = next(p['item_id'] for k, p in tasks.items() if k in successful); detail = next(iter(successful.values()))
        if (capture.get('selected_product_id'), capture.get('detail_receipt'), capture.get('native_check')) != (product_id, detail['receipt'], detail['native_check']):
            raise SliceContractError('invalid_single_product_alias')
    return {'status': capture['status'], 'captured_products': len(successful), 'inventory_products': len(tasks),
        'complete': value['menu_complete'], 'batch_complete': value['batch_complete'], 'restaurant_complete': False,
        **({'selected_product_id': capture['selected_product_id'], 'native_check': capture['native_check']} if len(successful) == 1 else {})}
