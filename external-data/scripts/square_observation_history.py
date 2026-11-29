"""Compact Square catalog sightings using shared history and content hashes."""
from pathlib import Path

from menu_observation_history import (digest, normalize_inventory, record_observation,
                                      read_history, inventory_for)
from square_contract import SquareContractError


def history_path(output):
    return Path(str(output)+'.discovery-history.json')


def scope(identity):
    return {'provider':'square','restaurant_id':identity['location_id'],
            'source_url':identity['source_url'],'order_mode':'pickup'}


def category_rules(catalog):
    return sorted(({k:s[k] for k in ('section_id','name','parent_id','hidden','declared_hours')}
                   for s in catalog['sections']+catalog['hidden_sections']),key=lambda x:x['section_id'])


def project_inventory(catalog):
    labels={s['section_id']:s['name'] for s in catalog['sections']+catalog['hidden_sections']}
    items=[]
    for row in catalog['result']:
        fields={k:row[k] for k in ('name','description','price_cents','source_visibility')}
        fields['unresolved_categories_sha256']=digest(row['unresolved_category_ids'])
        fields['variants_sha256']=digest(sorted(({k:v[k] for k in ('variant_id','name','price_cents')}
                                                for v in row['variants']),key=lambda v:v['variant_id']))
        items.append({'item_id':row['item_id'],'category_ids':row['section_ids'],'fields':fields})
    return items,labels


def same_inventory(a,b):
    return normalize_inventory(*project_inventory(a))==normalize_inventory(*project_inventory(b)) and category_rules(a)==category_rules(b)


def discovery_signature(catalog):
    """Bookend comparison includes modifiers/availability, without persisting copies."""
    return digest({'items':sorted(catalog['result'],key=lambda r:r['item_id']),
                   'categories':sorted(catalog['sections']+catalog['hidden_sections'],key=lambda s:s['section_id']),
                   'inventory':catalog['inventory']})


def record(output,identity,context,catalog,sources,*,run_id,phase,started_at,finished_at,verified):
    items,labels=project_inventory(catalog) if catalog is not None else ([],{})
    complete=bool(verified and catalog is not None and catalog['inventory']['source_pagination_complete'])
    warnings=[]
    if not complete:warnings.append('bounded_or_incomplete_discovery')
    if not verified:warnings.append('fulfillment_unverified')
    if catalog is not None:
        warnings.extend(w['code'] for w in catalog['warnings'])
    history=record_observation(history_path(output),scope=scope(identity),items=items,categories=labels,
        started_at=started_at,finished_at=finished_at,timezone=(context or {}).get('timezone'),
        context={'surface':'pickup_api_catalog_including_unavailable_and_hidden','pickup_context':context,
                 'fulfillment_verified':bool(verified),'declared_schedules_sha256':digest(category_rules(catalog)) if catalog else None},
        complete=complete and phase!='incomplete',stop_reason=phase,warnings=warnings,
        diagnostics={'run_id':run_id,'phase':phase,'source_artifacts':sources})
    row=history['snapshots'][-1]
    return {'history_path':str(history_path(output).resolve()),'observation_id':row['observation_id'],
            'inventory_id':row['inventory_id']}


def validate_pointer(pointer,catalog,context,sources,run_id,phase):
    history=read_history(pointer['history_path'],scope=scope(catalog['restaurant']))
    row=next((r for r in history['snapshots'] if r['observation_id']==pointer['observation_id']),None)
    if (row is None or row['inventory_id']!=pointer['inventory_id']
            or row['context']['pickup_context']!=context or row['context']['fulfillment_verified'] is not True
            or row['context']['declared_schedules_sha256']!=digest(category_rules(catalog))
            or row['diagnostics']!={'run_id':run_id,'phase':phase,'source_artifacts':sources}
            or inventory_for(history,row)!=normalize_inventory(*project_inventory(catalog))):
        raise SquareContractError('observation_binding_changed')
    return row
