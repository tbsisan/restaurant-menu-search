"""Small Menufy catalog sightings over the existing shared history format."""
from pathlib import Path

from menu_observation_history import (digest, normalize_inventory, read_history,
                                      record_observation, inventory_for)
from menufy_contract import MenufyContractError


def history_path(output):
    return Path(str(output) + '.discovery-history.json')


def scope(identity):
    return {'provider': 'menufy', 'restaurant_id': identity['location_id'],
            'source_url': identity['source_url'], 'order_mode': 'pickup'}


def category_rules(catalog):
    return sorted(({k:s[k] for k in ('section_id','name','description','declared_hours','source_availability')}
                   for s in catalog['sections'] + catalog['hidden_sections']),key=lambda s:s['section_id'])


def project_inventory(catalog):
    rules={s['section_id']:s for s in category_rules(catalog)}
    by_id={}
    for row in catalog['result']:
        entry=by_id.setdefault(row['item_id'],{'item_id':row['item_id'],'category_ids':[],
            'fields':{k:row[k] for k in ('name','description','price_cents','has_upgrades','quantity_available')},'facts':[]})
        entry['category_ids'].append(row['section_id'])
        entry['facts'].append({'section_id':row['section_id'],'source_availability':row['source_availability'],
                               'detail_eligible':row['detail_eligible'],'category_rules_sha256':digest(rules[row['section_id']])})
    for entry in by_id.values():
        entry['fields']['category_facts_sha256']=digest(sorted(entry.pop('facts'),key=lambda f:f['section_id']))
    return list(by_id.values()),{key:value['name'] for key,value in rules.items()}


def same_inventory(a,b):
    return (normalize_inventory(*project_inventory(a))==normalize_inventory(*project_inventory(b))
            and category_rules(a)==category_rules(b))


def record(output, identity, context, catalog, source, *, run_id, phase, started_at, finished_at, complete, verified=True):
    items,categories=project_inventory(catalog) if catalog is not None else ([],{})
    verified=bool(verified and context is not None)
    warnings=[] if complete and verified and catalog is not None else ['discovery_incomplete']
    if not verified:warnings.append('fulfillment_unverified')
    history=record_observation(history_path(output),scope=scope(identity),items=items,categories=categories,
        started_at=started_at,finished_at=finished_at,timezone=(context or {}).get('timezone'),
        context={'surface':'served_catalog_including_closed_and_hidden','pickup_context':context,
                 'fulfillment_verified':verified,
                 'category_rules_sha256':digest(category_rules(catalog)) if catalog else None},
        complete=bool(complete and verified and catalog is not None),
        stop_reason='inventory_validated' if complete else 'discovery_incomplete',warnings=warnings,
        diagnostics={'run_id':run_id,'phase':phase,'source_artifact':source})
    snapshot=history['snapshots'][-1]
    return {'history_path':str(history_path(output).resolve()),'observation_id':snapshot['observation_id'],
            'inventory_id':snapshot['inventory_id']}


def binding(pointer,catalog,context,source,run_id):
    history=read_history(pointer['history_path'],scope=scope(catalog['restaurant']))
    row=next((r for r in history['snapshots'] if r['observation_id']==pointer['observation_id']),None)
    if (row is None or not row['complete'] or row['warnings'] or row['context']['pickup_context']!=context
            or row['inventory_id']!=pointer['inventory_id'] or row['diagnostics']['source_artifact']!=source
            or row['diagnostics']['run_id']!=run_id
            or row['context']['category_rules_sha256']!=digest(category_rules(catalog))
            or inventory_for(history,row)!=normalize_inventory(*project_inventory(catalog))):
        raise MenufyContractError('observation_binding_changed')
    return row
