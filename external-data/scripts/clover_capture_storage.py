"""Clover source and completion receipts over shared immutable/atomic storage."""
import hashlib
import json
import math
import datetime as dt
from pathlib import Path

from clover_catalog import CatalogError, METHOD, SCHEMA_VERSION, prepare_capture
from clover_fulfillment import CATALOG_ONLY_MODE, MODES, ordering_availability
from menu_capture_storage import (CheckpointError, atomic_write, load_checkpoint,
                                  read_artifact, validate_object)

DISCOVERY_METHOD = 'clover-static-inventory-v1'
MIN_STABLE_FRAMES = 2
MIN_OBSERVATIONS = 3
MAX_OBSERVATIONS = 61
CAPTURE_FIELDS = ('schema_version', 'capture_method', 'source_url', 'menu_url', 'final_url',
    'merchant', 'fulfillment', 'json_ld_used', 'inventory_complete', 'options_captured',
    'options_scope', 'items', 'catalog', 'catalog_sha256', 'coverage')


def capture_time(value):
    if not isinstance(value, str):raise ValueError('Missing Clover capture timestamp')
    timestamp = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if timestamp.tzinfo is None or timestamp.utcoffset() != dt.timedelta(0):
        raise ValueError('Clover capture timestamp must be UTC')
    return timestamp


def seal_runtime_capture(document, output, run_id, *, order_mode=None):
    """Bind the successful worker run and capture time to immutable evidence."""
    fulfillment = document.get('fulfillment') or {}
    if order_mode == CATALOG_ONLY_MODE:
        if fulfillment.get('verified') is True:
            raise ValueError('A catalog_only Clover capture must remain fulfillment_verified=False')
        if not isinstance(document.get('ordering_availability'), dict):
            raise ValueError('A catalog_only Clover capture requires ordering_availability evidence')
        context = {'run_id':run_id, 'captured_at':dt.datetime.now(dt.timezone.utc).isoformat(),
                   'backend':'official-camoufox', 'proxy_verified':True,
                   'order_mode':CATALOG_ONLY_MODE, 'fulfillment_verified':False}
    else:
        if document.get('schema_version',0)>=3 and (fulfillment.get('verified') is not True or
                fulfillment.get('mode') not in MODES):
            raise ValueError('A live Clover capture requires verified pickup or delivery')
        context = {'run_id':run_id, 'captured_at':dt.datetime.now(dt.timezone.utc).isoformat(),
                   'backend':'official-camoufox', 'proxy_verified':True}
    proof = read_json_artifact(document['completion']['artifact'])
    proof['capture_run'] = context
    document['capture_run'] = context
    document['completion']['artifact'] = archive(output, run_id+'-runtime-proof', proof)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False,
                                     separators=(',', ':')).encode()).hexdigest()


def archive(output, label, value):
    # Raw rejected JSON can contain a non-finite value; retain those bytes, then
    # reject them in the strict reader rather than dropping the observation.
    content = (json.dumps(value, indent=2, ensure_ascii=False, allow_nan=True)+'\n').encode()
    digest = hashlib.sha256(content).hexdigest()
    path = Path(output).resolve().parent / (Path(output).stem+'-raw') / 'clover' / (label+'-'+digest+'.json')
    return atomic_write(path, content)


def _constant(value):
    raise CatalogError('Non-finite JSON in Clover evidence')


def read_json_artifact(reference):
    return json.loads(read_artifact(reference), parse_constant=_constant)


def rebuild(snapshot, source_url, include_options, schema_version=SCHEMA_VERSION):
    try:
        # Apply strict JSON constraints even to in-memory browser responses.
        json.dumps(snapshot, allow_nan=False)
        return prepare_capture(snapshot, source_url, include_options=include_options, schema_version=schema_version)
    except CatalogError:
        raise
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError) as error:
        raise CatalogError('Malformed Clover browser/catalog data') from error


def validate_payload(document, *, source_url=None):
    validate_object(document, fields={'source_url':str, 'options_captured':bool, 'raw_artifact':dict})
    if source_url is not None and document['source_url'] != source_url:
        raise ValueError('Clover capture source differs from requested source')
    if type(document['options_captured']) is not bool:
        raise ValueError('Invalid Clover options flag')
    snapshot = read_json_artifact(document['raw_artifact'])
    expected = rebuild(snapshot, document['source_url'], document['options_captured'], document.get('schema_version'))
    for key in CAPTURE_FIELDS:
        if key not in document or fingerprint(document[key]) != fingerprint(expected[key]):
            raise ValueError('Clover capture differs from source payload: '+key)
    if 'ordering_availability' in document:
        expected_avail = ordering_availability(snapshot, expected['merchant']['id'])
        if fingerprint(document['ordering_availability']) != fingerprint(expected_avail):
            raise ValueError('Clover capture differs from source payload: ordering_availability')
    return expected


def validate_stable_observations(expected, proof, raw_artifact):
    """Replay the validated frames. This alone never certifies a pickup or a successful run."""
    policy, trace, observations = proof['policy'], proof['traversal'], proof['observations']
    stable, minimum, maximum = (policy.get(k) for k in ('stable_frames','min_observations','max_observations'))
    if (any(type(v) is not int for v in (stable,minimum,maximum)) or
            stable < MIN_STABLE_FRAMES or minimum < MIN_OBSERVATIONS or
            not minimum <= maximum <= MAX_OBSERVATIONS or stable >= maximum):
        raise ValueError('Invalid Clover completion stability policy')
    if (any(isinstance(policy.get(k), bool) or not isinstance(policy.get(k), (int,float)) or
            not math.isfinite(policy[k]) or policy[k] <= 0 for k in ('timeout_s','settle_s'))):
        raise ValueError('Invalid Clover completion timing policy')
    frames = trace.get('frames')
    if (type(frames) is not int or frames != len(observations) or not minimum <= frames <= maximum or
            type(trace.get('stable_frames')) is not int or trace['stable_frames'] < stable or
            trace['stable_frames'] >= frames or type(trace.get('current_item_count')) is not int or
            trace.get('stop_reason') != 'inventory_stable' or trace.get('ready') is not True or
            trace.get('current_item_count') != len(expected['items'])):
        raise ValueError('Clover discovery did not certify a stable complete inventory')
    tail = observations[-(stable+1):]
    if len(tail) != stable+1:raise ValueError('Missing Clover stable observations')
    for number, observation in enumerate(tail, frames-stable):
        if (type(observation.get('number')) is not int or observation['number'] != number or observation.get('status') != 'validated' or
                observation.get('signature') != fingerprint(expected)):
            raise ValueError('Invalid Clover stable observation')
        rebuilt = rebuild(read_json_artifact(observation['artifact']), expected['source_url'], expected['options_captured'], expected['schema_version'])
        if rebuilt != expected:raise ValueError('Stable Clover payloads disagree')
    if tail[-1]['artifact'] != raw_artifact:
        raise ValueError('Clover final capture has different evidence')


def validate_inventory_proof(document, *, source_url=None):
    """Rebuild the stable tail from hashed payloads; do not trust progress counts."""
    expected = validate_payload(document, source_url=source_url)
    completion = document.get('completion')
    validate_object(completion, schema_version=1, fields={'method':str, 'artifact':dict})
    if completion['method'] != DISCOVERY_METHOD or completion.get('scope') != 'catalog':
        raise ValueError('Unsupported Clover completion method/scope')
    proof = read_json_artifact(completion['artifact'])
    validate_object(proof, schema_version=1,
                    fields={'policy':dict, 'traversal':dict, 'observations':list, 'source_url':str})
    if (proof.get('method') != DISCOVERY_METHOD or proof['source_url'] != document['source_url'] or
            proof.get('options_captured') is not document['options_captured']):
        raise ValueError('Clover completion proof identity mismatch')
    if 'capture_run' in proof or 'capture_run' in document:
        context = document.get('capture_run')
        validate_object(context, fields={'run_id':str, 'captured_at':str})
        if (not context['run_id'] or context.get('backend') != 'official-camoufox' or
                context.get('proxy_verified') is not True or
                document.get('capture_backend') != context['backend'] or document.get('proxy_verified') is not True or
                fingerprint(proof.get('capture_run')) != fingerprint(context)):
            raise ValueError('Clover runtime receipt mismatch')
        capture_time(context['captured_at'])
    validate_stable_observations(expected, proof, document['raw_artifact'])
    if (completion.get('inventory_complete') is not True or
            type(document.get('complete')) is not bool or
            document['complete'] is not document['options_captured']):
        raise ValueError('Invalid Clover inventory/detail completion flags')
    if completion.get('options_complete') is not document['options_captured']:
        raise ValueError('Invalid Clover options completion flag')
    if 'observation' in document or 'observation' in proof:
        validate_object(document.get('observation'),fields={'history_path':str,'observation_id':str,'inventory_id':str})
        if document['observation']!=proof.get('observation'):
            raise ValueError('Clover runtime/observation binding mismatch')
    return expected


def capture_complete(document, *, source_url=None, mode=None):
    """Require reconstructed mode evidence when mode-specific completion is requested."""
    try:
        validate_inventory_proof(document, source_url=source_url)
        from clover_observation_history import current_observation
        if not current_observation(document,mode=mode):return False
        fulfillment=document.get('fulfillment') or {}
        if mode == CATALOG_ONLY_MODE:
            context = document.get('capture_run') or {}
            return (document.get('complete') is True and document['options_captured'] is True and
                isinstance(document.get('ordering_availability'), dict) and
                context.get('order_mode') == CATALOG_ONLY_MODE and
                context.get('fulfillment_verified') is False and
                fulfillment.get('verified') is False)
        return (document.get('complete') is True and document['options_captured'] is True and
            (mode is None or mode in MODES and fulfillment.get('verified') is True and fulfillment.get('mode')==mode))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return False


def read_clover_capture(path, *, source_url=None):
    """Old captures remain readable, but cannot gain runtime completion by flag."""
    document = load_checkpoint(path)
    if document is None:return None
    try:
        if document.get('capture_method') == METHOD:
            validate_payload(document, source_url=source_url)
            if 'completion' in document or 'complete' in document:
                validate_inventory_proof(document, source_url=source_url)
        else:
            if 'catalog' in document or 'schema_version' in document:
                raise ValueError('Unsupported Clover capture format')
            validate_object(document, fields={'source_url':str, 'items':list})
            if source_url is not None and document['source_url'] != source_url:
                raise ValueError('Clover capture source differs from requested source')
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        raise CheckpointError(path, 'clover_capture_invalid', str(error)) from error
    return document
