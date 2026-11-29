"""Olo evidence validation, active inventory and capture publication."""
from datetime import datetime, timedelta, timezone
import json
import math
import random
from pathlib import Path

from menu_capture_storage import atomic_json, read_artifact
from menu_detail_queue import capture_progress, plan_batch, sample_categories
from olo_browser import canonical_url, verify_native, verify_packet
from olo_data import OloError, parse_catalog, parse_detail, signature


def instant(value):
    try:
        date = datetime.fromisoformat(value)
        if date.tzinfo is not None:
            return date
    except (TypeError, ValueError):
        pass
    raise OloError('invalid_acquisition_time')


def fresh(stamp, max_age_hours, clock=None):
    if not math.isfinite(max_age_hours) or max_age_hours <= 0:
        raise OloError('invalid_freshness_policy')
    age = (clock or datetime.now(timezone.utc)) - instant(stamp)
    return timedelta(0) <= age <= timedelta(hours=max_age_hours)


def read(ref):
    return json.loads(read_artifact(ref))


class Evidence:
    def __init__(self, output, rid):
        output = Path(output)
        self.root = output.parent / (output.stem + '-raw')
        self.run = self.root / rid

    def save(self, label, body):
        return atomic_json(self.run / f'{label}.json', body)

    def source(self, body):
        path = self.root / 'bodies' / (signature(body) + '.json')
        if path.exists():
            if json.loads(path.read_bytes()) != body:
                raise OloError('source_body_hash_conflict')
            import hashlib
            return {'path': str(path.resolve()), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
        return atomic_json(path, body)


def capture_packet(store, native, packets):
    return {'native': native, 'packets': [
        {**{k: v for k, v in packet.items() if k != 'data'}, 'data_ref': store.source(packet['data'])}
        for packet in packets
    ]}


def packets(evidence):
    native = evidence['native']
    result = []
    for packet in evidence['packets']:
        verify_packet(packet, native)
        result.append({**packet, 'data': read(packet['data_ref'])})
    return result


def catalog_evidence(ref, context):
    evidence = read(ref)
    packet, = packets(evidence)
    catalog = parse_catalog(packet, slug=context['slug'], vendor_id=context['vendor_id'])
    verify_native(evidence['native'], context, catalog['vendor'])
    return catalog


def receipt(ref, catalog, context, age, clock=None):
    row = read(ref)
    if row['context'] != context:
        raise OloError('incompatible_detail_context')
    product = next((p for p in catalog['items'] if p['id'] == row['product_id']), None)
    if product is None or signature(product) != row['product_signature']:
        raise OloError('changed_product_binding')
    captured = read(row['evidence'])
    cap = min(age, row['max_age_hours'])
    ages = [instant(row['acquired_at']), packet_time(captured)]
    if 'inventory' in row:
        original = catalog_evidence(row['inventory'], context)
        original_product = next((p for p in original['items'] if p['id'] == row['product_id']), None)
        if original_product != product:
            raise OloError('receipt_original_inventory_mismatch')
        runtime = read(row['runtime'])
        if runtime['backend'] != 'official-camoufox' or runtime['egress']['verified'] is not True:
            raise OloError('receipt_runtime_unverified')
        ages.append(packet_time(read(row['inventory'])))
    if not fresh(min(ages).isoformat(), cap, clock):
        raise OloError('expired_detail_receipt')
    verify_native(captured['native'], context, catalog['vendor'], product['id'])
    detail = parse_detail(product, packets(captured), context['vendor_id'])
    if signature(detail) != row['detail_signature']:
        raise OloError('changed_detail_projection')
    return detail


def packet_time(evidence):
    stamps = [p['response_ms'] for p in evidence['packets']] or [evidence['native']['now_ms']]
    return datetime.fromtimestamp(min(stamps) / 1000, timezone.utc)


def scan_receipts(work, catalog, age, clock=None):
    eligible = eligible_ids(catalog)
    results, rejected = {}, {}
    for pid, ref in work['entries'].items():
        if pid not in eligible:
            rejected[pid] = 'no_longer_eligible'
            continue
        try:
            detail = receipt(ref, catalog, work['context'], age, clock)
            if detail['product_id'] != pid:
                raise OloError('receipt_product_mismatch')
            results[pid] = detail
        except (OloError, ValueError, KeyError, TypeError, OSError) as error:
            rejected[pid] = str(error) if isinstance(error, OloError) else 'invalid_receipt'
    return results, rejected


def choose_batch(work, catalog, results, *, requested=(), per_category=None, mean=None, seed=None, run_id):
    eligible = eligible_ids(catalog)
    old = work.get('selection', {})
    known = set(old.get('selected_keys', [])) | set(work['entries'])
    if set(requested) - eligible - known:
        raise OloError('requested_product_ineligible_or_missing')
    categories = {c['id']: [p for p in c['item_ids'] if p in eligible] for c in catalog['categories']}

    def sample():
        if requested:
            return [p for p in requested if p in eligible]
        return sample_categories(categories, results, count=per_category, mean=mean, rng=random.Random(seed))[0]

    plan = plan_batch(eligible, results, sample, selected_keys=old.get('selected_keys', ()),
                      deferred_keys=old.get('deferred_keys', ()))
    if not plan['resumed'] and old:
        work.setdefault('selection_history', []).append({**old, 'deferred_keys': plan['previous_deferred_keys']})
    work['selection'] = {**plan, 'batch_run_id': old.get('batch_run_id', run_id) if plan['resumed'] else run_id}
    return work['selection']


def eligible_ids(catalog):
    return {p['id'] for p in catalog['items'] if not p['disabled'] and 'CounterPickup' not in p['unavailable_handoff_modes']}


def progress(catalog, selected, results, deferred=()):
    present = eligible_ids(catalog)
    batch = capture_progress(set(selected) - set(deferred), results)
    return {'successful': len(present & results.keys()), 'inventory_products': len(catalog['items']),
            'eligible_products': len(present), 'batch_complete': batch['complete'], 'selected_batch': batch,
            'served_menu_complete': bool(present) and present <= results.keys(), 'restaurant_complete': False}


def projection(catalog, results):
    return {'vendor': catalog['vendor'], 'categories': catalog['categories'],
            'most_ordered': catalog['most_ordered'], 'items': [
                {**p, 'options': results.get(p['id']), 'detail_complete': p['id'] in results} for p in catalog['items']
            ]}


def validate_publication(value, max_age_hours=None, clock=None):
    if value.get('platform') != 'olo' or value.get('schema_version') != 1:
        raise OloError('unsupported_publication')
    context = value['context']
    host = context['source_url'].split('/')[2]
    if (canonical_url(context['source_url'], host) != context['source_url']
            or context['handoff_mode'] != 'CounterPickup' or context['effective_time'] != 'asap'
            or context['order_mode'] != 'pickup' or value['source_url'] != context['source_url']):
        raise OloError('unsupported_publication_context')
    runtime = read(value['evidence']['runtime'])
    if runtime['backend'] != 'official-camoufox' or runtime['egress']['verified'] is not True or not value['run']['cleanup_verified']:
        raise OloError('runtime_unverified')
    age = min(max_age_hours if max_age_hours is not None else value['max_age_hours'], value['max_age_hours'])
    if not all(fresh(packet_time(read(value['evidence'][stage])).isoformat(), age, clock)
               for stage in ('initial', 'final')):
        raise OloError('expired_inventory')
    initial = catalog_evidence(value['evidence']['initial'], context)
    final = catalog_evidence(value['evidence']['final'], context)
    if initial['inventory_signature'] != final['inventory_signature']:
        raise OloError('inventory_drift')
    results = {pid: receipt(ref, final, context, age, clock) for pid, ref in value['receipts'].items()}
    if any(pid != detail['product_id'] for pid, detail in results.items()):
        raise OloError('receipt_product_mismatch')
    calculated = progress(final, value['selection']['selected_keys'], results, value['selection'].get('deferred_keys', ()))
    if value['completion'] != calculated or value['complete'] != calculated['served_menu_complete']:
        raise OloError('invalid_completion')
    if any(value.get(k) != v for k, v in projection(final, results).items()):
        raise OloError('invalid_publication_projection')
    return results
