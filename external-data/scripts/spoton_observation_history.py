"""Compact SpotOn sightings using shared history, not copies of option trees."""
from pathlib import Path

from menu_observation_history import digest, normalize_inventory, record_observation, read_history, inventory_for
from spoton_contract import SpotOnContractError


def history_path(output):
    return Path(str(output) + '.discovery-history.json')


def scope(identity):
    return {'provider': 'spoton', 'restaurant_id': identity['merchant_id'] + ':' + identity['location_id'],
            'source_url': identity['source_url'], 'order_mode': 'pickup'}


def project(catalog):
    categories = {s['section_id']: s['name'] for s in catalog['sections'] + catalog['hidden_sections']}
    items = [{'item_id': r['item_location_id'], 'category_ids': r['section_ids'],
              'fields': {**{key: r[key] for key in ('item_id', 'name', 'description', 'price_cents')},
                         'source_availability_sha256': digest(r['source_availability'])}}
             for r in catalog['result']]
    return items, categories


def signature(catalog):
    return digest({'result': sorted(catalog['result'], key=lambda r: r['item_location_id']),
                   'sections': sorted(catalog['sections'] + catalog['hidden_sections'], key=lambda s: s['section_id']),
                   'declared_hours': catalog['location_settings']['declared_hours']})


def record(output, identity, context, catalog, sources, *, run_id, phase, started_at, finished_at, verified):
    items, categories = project(catalog) if catalog else ([], {})
    complete = bool(verified and context and catalog and phase != 'incomplete')
    warnings = [] if complete else ['discovery_incomplete']
    if not verified:
        warnings.append('fulfillment_unverified')
    history = record_observation(history_path(output), scope=scope(identity), items=items, categories=categories,
        started_at=started_at, finished_at=finished_at, timezone=(context or {}).get('timezone'),
        context={'surface': 'served_pickup_api_catalog', 'pickup_context': context, 'fulfillment_verified': bool(verified),
                 'declared_schedules_sha256': digest(catalog['location_settings']['declared_hours']) if catalog else None},
        complete=complete, stop_reason=phase, warnings=warnings,
        diagnostics={'run_id': run_id, 'phase': phase, 'source_artifacts': sources})
    last = history['snapshots'][-1]
    return {'history_path': str(history_path(output).resolve()), 'observation_id': last['observation_id'], 'inventory_id': last['inventory_id']}


def validate_pointer(pointer, catalog, sources, run_id, phase):
    history = read_history(pointer['history_path'], scope=scope(catalog['restaurant']))
    row = next((r for r in history['snapshots'] if r['observation_id'] == pointer['observation_id']), None)
    if (row is None or row['inventory_id'] != pointer['inventory_id'] or not row['complete'] or row['warnings']
            or row['context']['pickup_context'] != catalog['context'] or not row['context']['fulfillment_verified']
            or row['context']['declared_schedules_sha256'] != digest(catalog['location_settings']['declared_hours'])
            or row['diagnostics'] != {'run_id': run_id, 'phase': phase, 'source_artifacts': sources}
            or inventory_for(history, row) != normalize_inventory(*project(catalog))):
        raise SpotOnContractError('observation_binding_changed')
    return row
