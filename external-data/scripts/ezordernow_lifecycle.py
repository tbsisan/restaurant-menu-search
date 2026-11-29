"""Content-addressed bulk receipts, original freshness and publication checks."""
from copy import deepcopy
from pathlib import Path
import json
import uuid
from ezordernow_contract import *
from ezordernow_data import parse_catalog, completion
from ezordernow_browser import EzOrderNowBrowser
from menu_capture_storage import atomic_json, atomic_write, read_artifact, validate_object


class Store:
    def __init__(self, output, run_id):
        self.root = Path(output).parent / (Path(output).stem + '-raw')
        self.run_id = run_id

    def save(self, label, value):
        value = deepcopy(value)
        if isinstance(value, dict) and isinstance(value.get('body'), str):
            body = value.pop('body').encode()
            sha = hashlib.sha256(body).hexdigest()
            path = self.root / 'bodies' / (sha + '.source')
            if path.exists():
                if path.read_bytes() != body:
                    raise EzOrderNowError('damaged_body_pool')
                ref = {'path': str(path.resolve()), 'sha256': sha}
            else:
                ref = atomic_write(path, body)
            value['source_body'] = ref
        if label == 'publication':
            signature = digest(value)
            for key in ('items', 'categories', 'restaurant', 'feature_item_ids', 'warnings'):
                value.pop(key)
            value.update(kind='ezordernow_publication_manifest', capture_signature=signature)
        return atomic_json(self.root / self.run_id / (label + '-' + uuid.uuid4().hex[:8] + '.json'), value)


def read(reference):
    try:
        value = json.loads(read_artifact(reference))
        if isinstance(value, dict) and 'source_body' in value:
            value['body'] = read_artifact(value['source_body']).decode()
        if value.get('kind') == 'ezordernow_publication_manifest':
            value.pop('kind')
            signature = value.pop('capture_signature')
            context = value['context']
            rec = read(value['receipt'])
            packet = read(rec['response'])
            catalog = parse_catalog(response_json(packet, context['restaurant_id']), context['source_url'],
                context['restaurant_id'], context['merchant_id'])
            value.update(projection(catalog))
            if digest(value) != signature:
                raise EzOrderNowError('changed_publication_projection')
        return value
    except (ValueError, OSError):
        raise EzOrderNowError('damaged_evidence') from None


def projection(catalog):
    return {k: catalog[k] for k in ('restaurant', 'items', 'categories', 'feature_item_ids', 'warnings')}


def receipt(reference, context, age=24, clock=None):
    value = read(reference)
    if value.get('kind') != 'ezordernow_bulk' or value.get('context') != validate_context(context) or value.get('parser') != PARSER:
        raise EzOrderNowError('incompatible_bulk_receipt')
    checked = acquisition(value, context, age, clock)
    catalog = checked['catalog']
    if digest(catalog) != value.get('normalized_signature'):
        raise EzOrderNowError('changed_bulk_interpretation')
    return {'reference': reference, **checked}


def acquisition(value, context, age=24, clock=None):
    """Validate a durable response/context pair before redoing local parsing."""
    if value.get('context') != validate_context(context):
        raise EzOrderNowError('incompatible_acquisition_context')
    packet = read(value['response'])
    if packet.get('recipe_basis') != 'current_browser_axios_defaults_v1' or set(packet.get('header_names', [])) != {'Accept', 'X-Requested-With', 'X-CSRF-TOKEN'}:
        raise EzOrderNowError('unverified_request_recipe')
    runtime = read(value['runtime'])
    if runtime.get('backend') != 'official-camoufox' or runtime.get('egress', {}).get('verified') is not True:
        raise EzOrderNowError('runtime_unverified')
    if not fresh(packet['started_at'], min(age, value['max_age_hours']), clock):
        raise EzOrderNowError('expired_receipt')
    catalog = parse_catalog(response_json(packet, context['restaurant_id']), context['source_url'],
        context['restaurant_id'], context['merchant_id'])
    before, after = read(value['before']), read(value['after'])
    verify_fulfillment(context, before, after, started_at=packet['started_at'], finished_at=packet['finished_at'])
    if not all(EzOrderNowBrowser.cards_match(o['native'], catalog) for o in (before, after)):
        raise EzOrderNowError('native_catalog_evidence_mismatch')
    return {'catalog': catalog, 'acquired_at': packet['started_at']}


def scan(work, context, age=24, clock=None):
    refs = ([work['receipt']] if work.get('receipt') else []) + list(reversed(work.get('history', [])))
    rejected = []
    for reference in refs:
        try:
            return receipt(reference, context, age, clock), rejected
        except (ValueError, KeyError, TypeError, OSError) as error:
            rejected.append({'reference': reference, 'reason': getattr(error, 'code', 'invalid_receipt')})
    return None, rejected


def validate_publication(cap, age=None, clock=None):
    try:
        validate_object(cap, schema_version=1, fields={'context': dict, 'run': dict,
            'evidence': dict, 'receipt': dict, 'completion': dict, 'complete': bool})
    except ValueError:
        raise EzOrderNowError('invalid_publication') from None
    if cap.get('platform') != 'ezordernow' or cap.get('schema_version') != 1:
        raise EzOrderNowError('invalid_publication')
    context = validate_context(cap['context'])
    if cap.get('source_url') != context['source_url'] or cap.get('order_mode') != context['order_mode']:
        raise EzOrderNowError('publication_context_mismatch')
    run = cap['run']
    if run.get('backend') != 'official-camoufox' or run.get('proxy_verified') is not True or run.get('cleanup_verified') is not True:
        raise EzOrderNowError('runtime_unverified')
    runtime = read(cap['evidence']['runtime'])
    if runtime.get('backend') != 'official-camoufox' or runtime.get('egress', {}).get('verified') is not True:
        raise EzOrderNowError('runtime_unverified')
    checked = receipt(cap['receipt'], context, min(age or cap['max_age_hours'], cap['max_age_hours']), clock)
    before, after = read(cap['evidence']['before']), read(cap['evidence']['after'])
    verify_fulfillment(context, before, after, started_at=before['observed_at'], finished_at=after['observed_at'])
    if not all(EzOrderNowBrowser.cards_match(o['native'], checked['catalog']) for o in (before, after)):
        raise EzOrderNowError('native_catalog_evidence_mismatch')
    if 'observed_availability' in cap and cap['observed_availability'] != EzOrderNowBrowser.availability(after['native']):
        raise EzOrderNowError('observed_availability_mismatch')
    expected = completion(checked['catalog'])
    if cap['completion'] != expected or cap['complete'] != expected['served_menu_complete']:
        raise EzOrderNowError('invalid_completion')
    if any(cap.get(k) != v for k, v in projection(checked['catalog']).items()):
        raise EzOrderNowError('normalized_publication_mismatch')
    return checked
