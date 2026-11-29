"""Hashed bulk evidence, receipt replay and scoped completion for Dinevate."""
from pathlib import Path
from copy import deepcopy
import uuid
from dinevate_contract import *
from dinevate_data import document_graph, parse_catalog, reconcile, strict_json
import dinevate_data
from menu_capture_storage import atomic_json, atomic_write, read_artifact


class Store:
    def __init__(self, output, run_id):
        self.root = Path(output).parent / (Path(output).stem + '-raw')
        self.run_id = run_id

    def save(self, label, value):
        value = deepcopy(value)
        if isinstance(value, dict) and isinstance(value.get('body'), str):
            content = value.pop('body').encode()
            sha = hashlib.sha256(content).hexdigest()
            path = self.root / 'bodies' / (sha + '.source')
            if path.exists():
                if path.read_bytes() != content:
                    raise DinevateError('damaged_body_pool')
                ref = {'path': str(path.resolve()), 'sha256': sha}
            else:
                ref = atomic_write(path, content)
            value['source_body'] = ref
        if label == 'publication':
            signature = digest(value)
            for key in projection_keys():
                value.pop(key)
            value.update(kind='dinevate_publication_manifest', capture_signature=signature)
        return atomic_json(self.root / self.run_id / (label + '-' + uuid.uuid4().hex[:8] + '.json'), value)


def read(ref):
    try:
        value = strict_json(read_artifact(ref).decode())
        if isinstance(value, dict) and 'source_body' in value:
            value['body'] = read_artifact(value['source_body']).decode()
        if isinstance(value, dict) and value.get('kind') == 'dinevate_publication_manifest':
            value.pop('kind')
            expected = value.pop('capture_signature')
            result = receipt(value['receipt'], value['context'], value['max_age_hours'])
            value.update(result['catalog'])
            if digest(value) != expected:
                raise DinevateError('changed_publication_projection')
        return value
    except (ValueError, OSError):
        raise DinevateError('damaged_evidence') from None


def projection_keys():
    return ('restaurant', 'menus', 'categories', 'items', 'inventory_signature',
            'availability_revision', 'availability_basis', 'availability_only_items', 'availability_missing_items',
            'availability_only_choices')


def source_packet(packet, context, kind):
    url = context['source_url']
    if kind == 'availability':
        url = url.split('/restaurants/', 1)[0] + '/api/restaurants/' + context['restaurant_id'] + '/menu-availability/'
    if (packet.get('requested_url') != url or packet.get('url') != url
            or packet.get('status') != 200 or packet.get('method', 'GET') != 'GET'):
        raise DinevateError('source_packet_identity_mismatch')
    expected = 'text/html' if kind == 'catalog' else 'application/json'
    if str(packet.get('content_type') or '').split(';')[0].lower() != expected:
        raise DinevateError('source_content_type')
    if instant(packet['finished_at']) < instant(packet['started_at']):
        raise DinevateError('invalid_acquisition_window')
    return packet


def verify_restaurant_metadata(catalog, native):
    source = catalog['restaurant']
    if native['hours'] != source['hours']:
        raise DinevateError('incompatible_restaurant_hours')
    source_ordering, native_ordering = source['ordering'], native['ordering']
    if native_ordering['status']['enabled'] != source_ordering['status']['enabled']:
        raise DinevateError('incompatible_ordering_status')
    for key in ('enabled', 'availableHours', 'isAvailableHoursSameAsRestaurant'):
        if native_ordering['pickup'].get(key) != source_ordering['pickup'].get(key):
            raise DinevateError('incompatible_pickup_context')


def acquisition(ref, context, age=24, clock=None):
    value = read(ref)
    if value.get('kind') != 'dinevate_bulk_acquisition' or value.get('context') != validate_context(context):
        raise DinevateError('incompatible_acquisition_context')
    first = source_packet(read(value['document']), context, 'catalog')
    overlay = source_packet(read(value['availability']), context, 'availability')
    if instant(first['finished_at']) > instant(overlay['started_at']):
        raise DinevateError('incompatible_source_windows')
    cap = min(age, value['max_age_hours'])
    if not fresh(first['started_at'], cap, clock) or not fresh(overlay['started_at'], cap, clock):
        raise DinevateError('expired_acquisition')
    runtime = read(value['runtime'])
    if runtime.get('backend') != 'official-camoufox' or runtime.get('egress', {}).get('verified') is not True:
        raise DinevateError('runtime_unverified')
    verify_fulfillment(context, read(value['before']), read(value['after']),
                       started_at=first['started_at'], finished_at=overlay['finished_at'])
    graph = document_graph(first['body'], context['source_url'])
    catalog = parse_catalog(graph, context['source_url'], context['restaurant_id'])
    for reference in (value['before'], value['after']):
        verify_restaurant_metadata(catalog, read(reference)['native']['restaurant'])
    if [m['id'] for m in catalog['menus']] != context['menu_ids'] or catalog['restaurant']['timezone'] != context['timezone']:
        raise DinevateError('catalog_scope_mismatch')
    result = reconcile(catalog, strict_json(overlay['body']))
    return {'catalog': result, 'reference': ref, 'acquired_at': first['started_at'],
            'finished_at': overlay['finished_at'], 'max_age_hours': value['max_age_hours']}


def receipt(ref, context, age=24, clock=None):
    value = read(ref)
    if value.get('kind') != 'dinevate_bulk_receipt' or value.get('context') != context:
        raise DinevateError('incompatible_receipt_context')
    if value.get('interpretation_version', 1) != dinevate_data.INTERPRETATION_VERSION:
        raise DinevateError('incompatible_interpretation_version')
    result = acquisition(value['acquisition'], context, min(age, value['max_age_hours']), clock)
    if digest(result['catalog']) != value.get('normalized_signature'):
        raise DinevateError('changed_source_interpretation')
    return {**result, 'reference': ref, 'supported_ids': sorted(i['id'] for i in result['catalog']['items'] if i['supported'])}


def ordered_receipts(references):
    """Known newer bulk snapshots supersede materially different old snapshots.

    Freshness policy cannot resurrect older prices/stock that a later successful
    graph already contradicted. Ordering reads original acquisition clocks; it
    does not renew them or qualify a receipt without full replay.
    """
    rows = []
    seen = set()
    for reference in references:
        key = digest(reference)
        if key in seen:
            continue
        seen.add(key)
        value = read(reference)
        acquired = read(value['acquisition'])
        document = read(acquired['document'])
        rows.append({'reference': reference, 'acquisition': value['acquisition'],
            'signature': value['normalized_signature'], 'version': value.get('interpretation_version', 1),
            'started_at': document['started_at']})
    return sorted(rows, key=lambda row: instant(row['started_at']), reverse=True)


def progress(catalog):
    supported = sorted(i['id'] for i in catalog['items'] if i['supported'])
    gaps = bool(catalog['availability_only_items'] or catalog['availability_missing_items'] or catalog['availability_only_choices'])
    single_visible_pickup_menu = (len(catalog['menus']) == 1
        and catalog['menus'][0]['visibility']['effective_online_visible']
        and 'PICKUP' in catalog['menus'][0]['visibility'].get('fulfillmentTypes', []))
    complete = bool(catalog['items']) and len(supported) == len(catalog['items']) and not gaps and single_visible_pickup_menu
    return {'successful': len(supported), 'inventory_products': len(catalog['items']),
            'unsupported_products': len(catalog['items']) - len(supported),
            'bulk_acquired': True, 'batch_complete': True,
            'served_menu_complete': complete, 'restaurant_complete': False,
            'availability_only_items': len(catalog['availability_only_items']),
            'availability_missing_items': len(catalog['availability_missing_items'])}


def validate_publication(cap, age=24, clock=None):
    if cap.get('platform') != 'dinevate' or cap.get('schema_version') != 1:
        raise DinevateError('invalid_publication')
    context = validate_context(cap['context'])
    if cap.get('source_url') != context['source_url'] or cap.get('order_mode') != context['order_mode']:
        raise DinevateError('publication_identity_mismatch')
    run = cap['run']
    if (run.get('backend') != 'official-camoufox' or run.get('proxy_verified') is not True
            or run.get('cleanup_verified') is not True):
        raise DinevateError('runtime_unverified')
    current_runtime = read(cap['evidence']['runtime'])
    if current_runtime.get('egress', {}).get('verified') is not True:
        raise DinevateError('runtime_unverified')
    current_before, current_after = read(cap['evidence']['before']), read(cap['evidence']['after'])
    if instant(current_before['observed_at']) > instant(current_after['observed_at']):
        raise DinevateError('invalid_current_context_window')
    for proof in (current_before, current_after):
        if not instant(run['started_at']) <= instant(proof['observed_at']) <= instant(run['finished_at']):
            raise DinevateError('unbound_current_context')
        verify_fulfillment(context, proof, proof, started_at=proof['observed_at'], finished_at=proof['observed_at'])
        if not fresh(proof['observed_at'], min(age, cap['max_age_hours']), clock):
            raise DinevateError('expired_current_context')
    result = receipt(cap['receipt'], context, min(age, cap['max_age_hours']), clock)
    for proof in (current_before, current_after):
        verify_restaurant_metadata(result['catalog'], proof['native']['restaurant'])
    if any(cap.get(key) != result['catalog'][key] for key in projection_keys()):
        raise DinevateError('normalized_publication_mismatch')
    p = progress(result['catalog'])
    if cap['completion'] != p or cap['complete'] != p['served_menu_complete']:
        raise DinevateError('invalid_completion')
    return result
