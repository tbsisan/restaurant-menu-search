"""Uber Eats API-catalog observations over provider-neutral history storage."""
from __future__ import annotations

import copy
from datetime import datetime, timezone as utc_timezone
import hashlib
import json
from pathlib import Path

import ubereats_capture as capture
from menu_capture_storage import (atomic_json, capture_lock, load_checkpoint,
    read_artifact, validate_object, CheckpointError)
from menu_observation_history import (new_history, make_observation, record_observation,
    read_history, inventory_for, normalize_inventory, digest, validate_history)


FIELDS = ('name','description','price_minor_units','price','price_text','currency',
          'has_customizations','is_available','is_sold_out')


def history_path(directory):
    return Path(directory)/'ubereats-discovery-history.json'


def scope(url,mode):
    if mode not in ('pickup','delivery'):
        raise ValueError('Uber Eats observations require an explicit order mode')
    return {'provider':'ubereats','restaurant_id':capture.store_id_from_url(url),
            'source_url':url,'order_mode':mode}


def project_inventory(sections):
    """One native item with all menu/subsection memberships and scalar fields.

    Exact per-occurrence fields remain in the existing API evidence. Conflicting
    copies are flagged rather than guessed to be one price/option configuration.
    """
    categories,items,conflicts = {},{},set()
    ordered=[]
    for section in sections:
        key=json.dumps([section['menu_uuid'],section['platform_section_id']],separators=(',',':'))
        if key in categories and categories[key]!=section['name']:
            raise ValueError('Conflicting Uber Eats category labels')
        categories[key]=section['name']
        for item in section['items']:
            if item.get('section_uuid')!=section['menu_uuid'] or item.get('subsection_uuid')!=section['platform_section_id']:
                raise ValueError('Uber Eats item/category identity mismatch')
            fields={name:item[name] for name in FIELDS if name in item}
            ordered.append((key,str(item['platform_item_id']),fields))
    for category,key,fields in sorted(ordered,key=lambda row:(row[0],row[1],digest(row[2]))):
        record=items.setdefault(key,{'item_id':key,'category_ids':[],'fields':fields})
        if record['fields']!=fields:
            conflicts.add(key)
        if category not in record['category_ids']:
            record['category_ids'].append(category)
    return list(items.values()),categories,sorted(conflicts)


def _check_context(context,expected):
    validate_object(context,fields={'store_uuid':str,'order_mode':str,'request_body':dict,'query_key':list})
    if context['store_uuid']!=expected['restaurant_id'] or context['order_mode']!=expected['order_mode']:
        raise ValueError('Uber Eats observation store/mode mismatch')
    if context['request_body'].get('storeUuid')!=expected['restaurant_id'] or context['request_body'].get('diningMode')!=expected['order_mode'].upper():
        raise ValueError('Uber Eats observation request mismatch')


def _legacy_time(document,path):
    if isinstance(document.get('observed_at'),str):
        return document['observed_at'],'saved_observation'
    for name in (document.get('original_capture_id'),path.parent.name):
        if not isinstance(name,str):
            continue
        try:
            return datetime.strptime(name,'%Y%m%dT%H%M%S%fZ').replace(tzinfo=utc_timezone.utc).isoformat(),'capture_start_only'
        except ValueError:
            continue
    return None,'unknown'


def prepare_history(directory,url,mode):
    """Project old discoveries once; preserve sources and unknown legacy times."""
    path=history_path(directory).resolve();expected=scope(url,mode)
    with capture_lock(str(path)+'.lock'):
        if path.exists():
            return read_history(path,scope=expected)
        history=new_history(expected)
        sources=set((Path(directory)/'raw').glob('*/accepted-discovery.json'))
        # An interrupted new run may have only its compact provisional receipt.
        sources.update((Path(directory)/'raw').glob('*/discovery.json'))
        undated=[]
        for source in sorted(sources):
            document=load_checkpoint(source,fields={'context':dict,'complete':bool})
            if document.get('schema_version')==2:
                raise CheckpointError(path,'ubereats_observation_history_missing','compact discoveries require their history')
            if document.get('schema_version',1)!=1:
                raise CheckpointError(source,'ubereats_legacy_discovery_schema_unsupported')
            validate_object(document,fields={'sections':list})
            _check_context(document['context'],expected)
            checksum=hashlib.sha256(source.read_bytes()).hexdigest()
            reference={'path':str(source.resolve()),'sha256':checksum}
            stamp,basis=_legacy_time(document,source)
            if stamp is None or basis!='saved_observation':
                undated.append({**reference,**({'capture_started_at':stamp,'timestamp_basis':basis} if stamp else {})})
                continue
            items,categories,conflicts=project_inventory(document['sections'])
            key,inventory,snapshot=make_observation(items=items,categories=categories,
                started_at=stamp,finished_at=stamp,timezone=None,
                context={'schedule_kind':'source_defined','order_time':copy.deepcopy(document['context']['request_body'].get('time')),
                         'timezone_evidence':'legacy_unknown'},complete=document['complete'],
                stop_reason='legacy_discovery',warnings=['legacy_context_unverified'],observation_id='legacy-'+checksum,
                diagnostics={'legacy_artifact':reference,'timestamp_basis':basis,'conflicting_item_ids':conflicts})
            history['inventories'].setdefault(key,inventory)
            if not any(row['observation_id']==snapshot['observation_id'] for row in history['snapshots']):
                history['snapshots'].append(snapshot)
        history['snapshots'].sort(key=lambda row:(datetime.fromisoformat(row['finished_at'].replace('Z','+00:00')),row['observation_id']))
        if undated:
            history['undated_legacy_artifacts']=undated
        validate_history(history,expected);atomic_json(path,history)
        return history


def record_discovery(directory,url,context,sections,*,started_at,finished_at,timezone,
                     complete,stop_reason,warnings=(),diagnostics=None,observation_id):
    expected=scope(url,context['order_mode']);_check_context(context,expected)
    prepare_history(directory,url,context['order_mode'])
    items,categories,conflicts=project_inventory(sections)
    warnings=list(warnings)
    if context.get('verification_basis')!='selected_ui_and_reloaded_bootstrap_and_fresh_request':
        warnings.append('unverified_mode_context')
    if conflicts:
        warnings.append('conflicting_item_fields')
    history=record_observation(history_path(directory),scope=expected,items=items,categories=categories,
        started_at=started_at,finished_at=finished_at,timezone=timezone,
        context={'schedule_kind':'source_defined','order_time':copy.deepcopy(context['request_body'].get('time')),
                 'mode_evidence':context.get('verification_basis','unverified'),
                 'request_context_sha256':digest(context),'timezone_evidence':'configured'},
        complete=complete,stop_reason=stop_reason,warnings=warnings,
        diagnostics={**(diagnostics or {}),'conflicting_item_ids':conflicts},observation_id=observation_id)
    snapshot=next(row for row in history['snapshots'] if row['observation_id']==observation_id)
    return {'history_path':str(history_path(directory).resolve()),'observation_id':observation_id,
            'inventory_id':snapshot['inventory_id']}


def read_discovery(reference,*,directory=None,url=None,mode=None,require_latest=False):
    """Replay legacy full receipts or rebuild compact sections from existing API proof."""
    document=json.loads(read_artifact(reference))
    validate_object(document,fields={'context':dict,'complete':bool})
    version=document.get('schema_version',1)
    if version==1:
        validate_object(document,fields={'sections':list})
        if require_latest and directory is not None:
            history=read_history(history_path(directory),scope=scope(url,mode))
            if history and history['snapshots'] and history['snapshots'][-1]['observation_id']!='legacy-'+reference['sha256']:
                raise ValueError('Uber Eats legacy discovery predates current observation')
        return document
    if version!=2 or 'sections' in document:
        raise ValueError('Invalid compact Uber Eats discovery schema')
    validate_object(document,fields={'source_url':str,'observed_at':str,'observation':dict,'store_start':dict})
    expected=scope(document['source_url'],document['context']['order_mode'])
    if mode is not None and expected['order_mode']!=mode:
        raise ValueError('Uber Eats discovery mode mismatch')
    if url is not None and capture.store_id_from_url(url)!=expected['restaurant_id']:
        raise ValueError('Uber Eats discovery identity mismatch')
    _check_context(document['context'],expected)
    pointer=document['observation'];history=read_history(pointer['history_path'],scope=expected)
    snapshot=next((row for row in history['snapshots'] if row['observation_id']==pointer['observation_id']),None)
    if snapshot is None or snapshot['inventory_id']!=pointer['inventory_id'] or snapshot['finished_at']!=document['observed_at'] or snapshot['complete']!=document['complete']:
        raise ValueError('Uber Eats discovery/history mismatch')
    if snapshot['context']['request_context_sha256']!=digest(document['context']):
        raise ValueError('Uber Eats discovery request context mismatch')
    if require_latest and snapshot['observation_id']!=history['snapshots'][-1]['observation_id']:
        raise ValueError('Uber Eats accepted discovery is not the latest observation')
    source=json.loads(read_artifact(document['store_start']))
    if source.get('request_body')!=document['context']['request_body'] or source['response']['body'].get('status')!='success':
        raise ValueError('Uber Eats discovery source context mismatch')
    store=source['response']['body']['data']
    if store.get('uuid')!=expected['restaurant_id']:
        raise ValueError('Uber Eats discovery source identity mismatch')
    sections,_=capture.inventory(store,expected['order_mode'])
    items,categories,_=project_inventory(sections)
    if normalize_inventory(items,categories)!=inventory_for(history,snapshot):
        raise ValueError('Uber Eats discovery source inventory mismatch')
    return {**document,'sections':sections}
