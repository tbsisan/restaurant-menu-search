"""Durable KwickMenu observations and receipt validation."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import math

from kwickpos_browser import estimate_minutes, graph_maps, graph_signature, normalized, verify_merchant
from kwickpos_data import INTERPRETATION_VERSION, KwickError, SCHEMA, parse_catalog, signature, strict_json
from menu_capture_storage import atomic_json, read_artifact


def now():
    return datetime.now(timezone.utc).isoformat()


def instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise KwickError('invalid_timestamp')
    return stamp


def validate_age(hours):
    if not math.isfinite(hours) or hours <= 0:
        raise KwickError('invalid_freshness')


def fresh(stamp, hours, clock=None):
    validate_age(hours)
    return timedelta(0) <= (clock or datetime.now(timezone.utc)) - instant(stamp) <= timedelta(hours=hours)


def context_for(url, name, address):
    return {'source_url': url, 'merchant': name, 'address': address, 'currency': 'USD',
            'timezone': 'America/Detroit', 'order_mode': 'pickup', 'schedule': {'kind': 'asap'},
            'source_schema': SCHEMA}


def evidence(ref):
    try:
        return strict_json(read_artifact(ref))
    except (OSError, ValueError):
        raise KwickError('invalid_capture_evidence') from None


def save_graph(root, packet):
    source = {key: packet[key] for key in ('catalog', 'pools', 'resources', 'url')}
    if 'inventory' in packet:
        source['inventory'] = packet['inventory']
    path = root / 'source' / f'{signature(source)}.json'
    if path.exists():
        data = path.read_bytes()
        if strict_json(data) != source:
            raise KwickError('inconsistent_source_blob')
        return {'path': str(path.resolve()), 'sha256': sha256(data).hexdigest()}
    return atomic_json(path, source)


def verify_window(context, before, after):
    for state in (before, after):
        verify_merchant(state, context['source_url'], context['merchant'], context['address'])
    if (normalized(before['address']) != normalized(after['address'])
            or before['navigation'] != after['navigation']
            or instant(before['observed_at']) > instant(after['observed_at'])):
        raise KwickError('incompatible_source_windows')
    before_estimate, after_estimate = estimate_minutes(before), estimate_minutes(after)
    return bool(before_estimate and before_estimate == after_estimate)


def read_receipt(reference, *, age=24, clock=None):
    row = evidence(reference)
    if row.get('schema_version') != 1 or row.get('source_schema') != SCHEMA:
        raise KwickError('unsupported_receipt')
    if row.get('interpretation_version', 1) != INTERPRETATION_VERSION:
        raise KwickError('incompatible_interpretation')
    runtime = evidence(row['runtime'])
    if runtime.get('backend') != 'official-camoufox' or runtime.get('egress', {}).get('verified') is not True:
        raise KwickError('unverified_runtime')
    before, after = evidence(row['before']), evidence(row['after'])
    if not fresh(before['observed_at'], min(age, row['max_age_hours']), clock):
        raise KwickError('expired_acquisition')
    if not verify_window(row['context'], before, after):
        raise KwickError('unverified_pickup_context')
    if row.get('acquired_at') is not None and (
            row['navigation'] != before['navigation']
            or not instant(before['observed_at']) <= instant(row['acquired_at']) <= instant(after['observed_at'])):
        raise KwickError('source_not_bound_to_native_window')
    packet = evidence(row['source'])
    catalog = parse_catalog(*graph_maps(packet, row['context']['source_url']), inventory=packet.get('inventory'))
    if graph_signature(packet, row['context']['source_url']) != row['graph_signature']:
        raise KwickError('graph_signature_mismatch')
    if row.get('inventory_signature') is not None and catalog['inventory_signature'] != row['inventory_signature']:
        raise KwickError('inventory_signature_mismatch')
    return row, catalog


def compatible_receipt(reference, context, graph, *, age=24, clock=None):
    """An unchanged current graph and fresh original proof permit receipt reuse."""
    row, catalog = read_receipt(reference, age=age, clock=clock)
    if row['context'] != context or row['graph_signature'] != graph:
        raise KwickError('incompatible_current_graph')
    return row, catalog


def completion(catalog, verified):
    candidates = [item for item in catalog['items'] if item['online'] and item['live'] is not False]
    supported = [item for item in candidates if not item['warnings'] and
                 not any(variant['warnings'] for variant in item.get('variants', []))]
    # Public source candidates include items disabled by unverified availability rules.
    return {'bulk_acquired': True, 'parsed_candidates': len(candidates),
            'successful': len(supported) if verified else 0,
            'review_candidates': len(candidates) - len(supported),
            'scoped_menu_complete': False, 'restaurant_complete': False}
