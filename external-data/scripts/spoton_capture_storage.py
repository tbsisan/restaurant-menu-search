"""Run-bound SpotOn source receipts and replay over shared atomic/hash storage."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import uuid

from menu_capture_storage import atomic_json, atomic_write, read_artifact, load_checkpoint, CheckpointError
from spoton_contract import (SOURCE_SCHEMA, SpotOnContractError, canonical_url, context_key, validate_identity,
                             validate_request, verify_fulfillment, catalog_task, detail_task,
                             validate_receipt_descriptor, completion_summary)
from spoton_data import decode_source, parse_catalog, parse_item_detail, attach_details
from spoton_browser import derive_setup, observation_from_state
import spoton_observation_history as observations


def now():
    return datetime.now(timezone.utc).isoformat()


def artifact(output, label, value, run_id):
    directory = Path(output).parent / (Path(output).stem + '-raw')
    directory.mkdir(parents=True, exist_ok=True); directory.chmod(0o700)
    value = deepcopy(value); bodies = {}
    if isinstance(value, dict) and isinstance(value.get('body'), str):
        raw = value.pop('body').encode(); checksum = hashlib.sha256(raw).hexdigest()
        path = directory / ('source-' + checksum + '.txt')
        if path.exists():
            if path.read_bytes() != raw:
                raise SpotOnContractError('damaged_source_blob')
        else:
            atomic_write(path, raw)
        bodies['body'] = {'path': str(path.resolve()), 'sha256': checksum}
    token = uuid.uuid4().hex
    return atomic_json(directory / (label + '-' + token + '.json'), {'schema_version': 1, 'platform': 'spoton',
        'run_id': run_id, 'artifact_id': token, 'captured_at': now(), 'label': label, 'data': value, 'body_artifacts': bodies})


def read(reference, run_id):
    saved = decode_source(read_artifact(reference))
    if (not isinstance(saved, dict) or type(saved.get('schema_version')) is not int or saved['schema_version'] != 1
            or saved.get('platform') != 'spoton' or saved.get('run_id') != run_id
            or 'data' not in saved or not isinstance(saved.get('body_artifacts'), dict)):
        raise SpotOnContractError('invalid_artifact_run_binding')
    value = saved['data']
    for key, ref in saved['body_artifacts'].items():
        if key != 'body' or not isinstance(value, dict) or key in value:
            raise SpotOnContractError('invalid_artifact_body')
        value[key] = read_artifact(ref).decode('utf-8')
    return value


def instant(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise SpotOnContractError('invalid_capture_window')
    return result


def response(packet):
    if (not isinstance(packet, dict) or packet.get('method') != 'GET' or type(packet.get('status')) is not int or packet['status'] != 200
            or packet.get('requested_url') != packet.get('response_url') or packet.get('credentials_mode') != 'same-origin'
            or (packet.get('content_type') or '').split(';')[0].strip().lower() != 'application/json'
            or not isinstance(packet.get('body'), str)):
        raise SpotOnContractError('invalid_response_evidence')
    if instant(packet['started_at']) > instant(packet['finished_at']):
        raise SpotOnContractError('invalid_capture_window')


def load_work(output, requested_url):
    path = Path(str(output) + '.checkpoint.json'); work = load_checkpoint(path, schema_version=1)
    published = load_checkpoint(output, schema_version=1)
    if work is None:
        if published is not None:
            raise CheckpointError(output, 'spoton_output_without_checkpoint')
        return {'schema_version': 1, 'platform': 'spoton', 'source_url': canonical_url(requested_url),
                'order_mode': 'pickup', 'stages': [], 'units': {}, 'captures': [], 'status': 'new'}
    if (work.get('platform') != 'spoton' or work.get('order_mode') != 'pickup'
            or not isinstance(work.get('stages'), list) or not isinstance(work.get('units'), dict)
            or not isinstance(work.get('captures'), list) or any(not isinstance(v, dict) for v in work['units'].values())
            or any(not isinstance(s, dict) for s in work['stages'])):
        raise CheckpointError(path, 'spoton_checkpoint_schema')
    if (work.get('workflow_version') is not None and (type(work['workflow_version']) is not int or work['workflow_version'] != 2)
            or work.get('selection') is not None and not isinstance(work['selection'], dict)
            or not isinstance(work.get('batch_history', []), list)):
        raise CheckpointError(path, 'spoton_checkpoint_schema')
    if work.get('identity'):
        validate_identity(work['identity'], requested_url)
        if work['source_url'] != work['identity']['source_url']:
            raise CheckpointError(path, 'spoton_checkpoint_identity')
    elif work.get('source_url') != canonical_url(requested_url):
        raise CheckpointError(path, 'spoton_checkpoint_identity')
    if published and (published.get('platform') != 'spoton' or published.get('source_url') != work['source_url'] or published.get('order_mode') != 'pickup'):
        raise CheckpointError(output, 'spoton_output_identity')
    if work.get('observations') and not observations.history_path(output).exists():
        raise CheckpointError(observations.history_path(output), 'spoton_observation_history_missing')
    return work


def validate_setup(reference, run_id):
    proof = read(reference, run_id); boot = read(proof['bootstrap'], run_id); packet = read(proof['pickup_type'], run_id)
    response(packet)
    location, context = derive_setup(boot, packet, proof['native'], requested=proof['requested'], selection=proof['selection'], expected_identity=proof['identity'])
    expected = f"https://order.spoton.com/api/merchants/{proof['identity']['merchant_id']}/ordertypes/{location['pickup_order_type_id']}"
    if packet['requested_url'] != expected:
        raise SpotOnContractError('pickup_type_request_mismatch')
    validate_identity(location['restaurant'], proof['requested_url'])
    if context != proof['context'] or location != proof['location'] or location['restaurant'] != proof['identity']:
        raise SpotOnContractError('fulfillment_proof_mismatch')
    return proof


def validate_packet(reference, task, proof, run_id):
    packet = read(reference, run_id); response(packet)
    validate_request(task, proof['context'], packet['requested_url'])
    before = observation_from_state(packet['native_before'], proof['identity'], proof['context'])
    after = observation_from_state(packet['native_after'], proof['identity'], proof['context'])
    verify_fulfillment(proof['context'], before, after, request_started_at=packet['started_at'], request_finished_at=packet['finished_at'])
    return packet


def descriptor(task, context, packet, reference, coverage, run_id):
    envelope = decode_source(read_artifact(reference))
    receipt = {'schema_version': 1, 'source_schema': SOURCE_SCHEMA, 'task_key': task['key'], 'context_key': context_key(context),
               'run_id': run_id, 'attempt_id': envelope['artifact_id'], 'method': packet['method'], 'status': packet['status'],
               'request_url': packet['requested_url'], 'response_url': packet['response_url'], 'content_type': packet['content_type'],
               'request_started_at': packet['started_at'], 'request_finished_at': packet['finished_at'],
               'body': envelope['body_artifacts']['body'], 'coverage': coverage}
    try:
        validate_receipt_descriptor(receipt, task, context); supported = True
    except SpotOnContractError as error:
        if error.code != 'incomplete_detail_coverage':
            raise
        supported = False
    return receipt, supported


def replay(evidence, run_id, item_location_id):
    proof = validate_setup(evidence['setup'], run_id)
    context = proof['context']; ct = catalog_task(context); boot = read(proof['bootstrap'], run_id)
    initial = validate_packet(evidence['initial_catalog'], ct, proof, run_id)
    final = validate_packet(evidence['final_catalog'], ct, proof, run_id)
    catalogs = [parse_catalog(p['body'], proof['location'], context, request_url=p['requested_url'], recommendations=boot['recommendations']) for p in (initial, final)]
    if observations.signature(catalogs[0]) != observations.signature(catalogs[1]):
        raise SpotOnContractError('inventory_changed_during_capture')
    found = next((r for r in catalogs[0]['result'] if r['item_location_id'] == item_location_id), None)
    if found is None:
        raise SpotOnContractError('detail_item_not_in_catalog')
    task = detail_task(found, context)
    packet = validate_packet(evidence['detail'], task, proof, run_id)
    if not instant(initial['finished_at']) <= instant(packet['started_at']) <= instant(packet['finished_at']) <= instant(final['started_at']):
        raise SpotOnContractError('invalid_capture_window')
    detail = parse_item_detail(packet['body'], catalogs[0], item_location_id, request_url=packet['requested_url'])
    cr, _ = descriptor(ct, context, initial, evidence['initial_catalog'], catalogs[0]['coverage'], run_id)
    dr, supported = descriptor(task, context, packet, evidence['detail'], detail['coverage'], run_id)
    value = attach_details(catalogs[0], [detail])
    keys = [detail_task(r, context)['key'] for r in catalogs[0]['result']]
    summary = completion_summary(keys, [task['key']], [task['key']] if supported else [],
        inventory_validated=True, context_verified=True, latest_attempt_valid=True)
    summary.update(menu_complete=False, restaurant_complete=False, complete=False, full_menu_completion_evaluated=False)
    value.update(order_mode_verified=True, status='partial', worker_scope='single_item_probe', selected_item_location_id=item_location_id,
                 catalog_receipt=cr, detail_receipts=[{'task': task, 'receipt': dr, 'supported': supported}], completion=summary, complete=False)
    return value, proof, catalogs


def publication(evidence, run, selected, pointers):
    value, _, _ = replay(evidence, run['run_id'], selected)
    value.update(evidence=deepcopy(evidence), capture_run=deepcopy(run), discovery_observations=deepcopy(pointers))
    return value


def validate_runtime(evidence, run_id):
    backend, egress = read(evidence['backend'], run_id), read(evidence['egress'], run_id)
    if (backend.get('backend') != 'official-camoufox' or backend.get('verified') is not True or egress.get('verified') is not True
            or any(not isinstance(egress.get(k), str) or not re.fullmatch(r'[a-f0-9]{64}', egress[k]) for k in ('browser_sha256', 'direct_sha256'))
            or egress['browser_sha256'] == egress['direct_sha256']):
        raise SpotOnContractError('invalid_capture_runtime')
    return backend, egress


def validate_capture(value, *, run_id=None, output=None):
    if not isinstance(value, dict) or value.get('schema_version') != 1 or type(value.get('schema_version')) is not int:
        raise SpotOnContractError('invalid_capture_schema')
    if 'workflow_version' in value:
        if type(value['workflow_version']) is not int or value['workflow_version'] != 2:
            raise SpotOnContractError('unsupported_capture_workflow')
        from spoton_lifecycle import validate_publication
        validate_publication(value, run_id=run_id)
        if output is not None: validate_current(value, output)
        return value
    run = value['capture_run']; ident = run['run_id']
    if (run_id is not None and ident != run_id or run.get('status') != 'partial' or run.get('backend') != 'official-camoufox'
            or run.get('proxy_verified') is not True or run.get('cleanup_verified') is not True):
        raise SpotOnContractError('invalid_capture_runtime')
    evidence = value['evidence']; expected, proof, catalogs = replay(evidence, ident, value['selected_item_location_id'])
    backend, egress = validate_runtime(evidence, ident)
    first = read(evidence['initial_catalog'], ident); last = read(evidence['final_catalog'], ident)
    if not instant(run['started_at']) <= instant(backend['verified_at']) <= instant(egress['verified_at']) <= instant(first['started_at']) <= instant(last['finished_at']) <= instant(run['finished_at']):
        raise SpotOnContractError('invalid_capture_window')
    for label, catalog in zip(('initial', 'final'), catalogs):
        row = observations.validate_pointer(value['discovery_observations'][label], catalog, [evidence[label + '_catalog']], ident, label)
        packet = first if label == 'initial' else last
        if instant(row['started_at']) != instant(packet['started_at']) or instant(row['finished_at']) != instant(packet['finished_at']):
            raise SpotOnContractError('observation_window_changed')
    expected.update(evidence=evidence, capture_run=run, discovery_observations=value['discovery_observations'])
    if observations.digest(value) != observations.digest(expected):
        raise SpotOnContractError('capture_projection_changed')
    if output is not None: validate_current(value, output)
    return value


def validate_current(value, output):
    ident = value['capture_run']['run_id']
    work = load_work(output, value['source_url']); report = load_checkpoint(str(output) + '.attempts.json', schema_version=1)
    for candidate in (work.get('last_attempt'), report):
        if (not candidate or candidate.get('run_id') != ident or candidate.get('status') != value['status']
                or candidate.get('started_at') != value['capture_run']['started_at']
                or instant(candidate['finished_at']) < instant(value['capture_run']['finished_at'])
                or observations.digest(read(candidate['capture'], ident)) != observations.digest(value)):
            raise SpotOnContractError('newer_attempt_invalidates_output')
