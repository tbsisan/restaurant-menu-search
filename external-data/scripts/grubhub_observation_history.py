"""Grubhub card/category projection and discovery receipts over shared history."""
from __future__ import annotations

from datetime import datetime, timezone as utc_timezone
import hashlib
import json
from pathlib import Path
import re
import uuid
from urllib.parse import urlsplit

from menu_capture_storage import (atomic_json, atomic_write, capture_lock, load_checkpoint,
    read_artifact, validate_object, CheckpointError)
from menu_observation_history import (new_history, make_observation, record_observation,
    read_history, inventory_for, validate_history, normalize_inventory, digest)


def history_path(raw_dir):
    return Path(raw_dir)/'grubhub-discovery-history.json'


def missing_category_tabs(tabs, items):
    """Rendered tab text collapses whitespace that card impression IDs preserve."""
    seen = {' '.join(item['category_name'].split()) for item in items if item.get('category_name')}
    missing = []
    for label in tabs:
        key = ' '.join(label.split())
        if key not in seen and 'Best Seller' not in key:
            missing.append(label)
    return missing


def scope(source_url, mode):
    parsed = urlsplit(source_url)
    match = re.fullmatch(r'/restaurant/[^/]+/(\d+)/?', parsed.path)
    if not match or not (parsed.hostname == 'grubhub.com' or (parsed.hostname or '').endswith('.grubhub.com')):
        raise ValueError('Not a Grubhub restaurant URL')
    return {'provider':'grubhub', 'restaurant_id':match[1],
            'source_url':source_url, 'order_mode':mode or 'unspecified'}


def project_inventory(items):
    """Preserve all memberships; prefer ordinary card fields over featured copies.

    Blank featured descriptions can be filled from ordinary cards. Conflicting
    nonempty fields are flagged and retain a full source snapshot, since one
    normalized item cannot describe category-specific field differences.
    """
    if not isinstance(items,list) or any(not isinstance(item,dict) for item in items):
        raise ValueError('Invalid Grubhub observation cards')
    for item in items:
        for field in ('name','price','description','category_name'):
            if item.get(field) is not None and not isinstance(item[field],str):
                raise ValueError('Invalid Grubhub card text')
    categories, result, conflicts = {}, {}, set()
    warnings = set()
    def order(item):
        return (item.get('category_id') == 'popularItems' or 'best seller' in (item.get('category_name') or '').casefold(),
                str(item.get('category_id') or item.get('category_name') or ''),
                item.get('category_name') or '',str(item.get('id') or ''),
                item.get('name') or '',item.get('price') or '',item.get('description') or '')
    for item in sorted(items, key=order):
        key = str(item.get('id') or '')
        if not key:
            raise ValueError('Grubhub discovery item has no native ID')
        category = str(item.get('category_id') or ('label:'+item['category_name'] if item.get('category_name') else 'unknown'))
        label = item.get('category_name') or str(category)
        if not item.get('category_id') or not item.get('category_name'):
            warnings.add('unknown_category_mapping')
        if category in categories and categories[category] != label:
            conflicts.add(key)
        categories.setdefault(category,label)
        record = result.setdefault(key,{'item_id':key,'category_ids':[], 'fields':{}})
        if category not in record['category_ids']:
            record['category_ids'].append(category)
        for source, field in [('name','name'),('price','price_text'),('description','description')]:
            value = item.get(source)
            old = record['fields'].get(field)
            if old and value and old != value:
                conflicts.add(key)
            if not old and value is not None:
                record['fields'][field] = value
    if conflicts:
        warnings.add('conflicting_card_fields')
    return list(result.values()), categories, sorted(warnings), sorted(conflicts)


def prepare_history(raw_dir, source_url, mode):
    """Seed old timestamped snapshots once; keep their exact source files intact.

    Provider-specific directory migration stays outside the shared file format.
    A missing history with compact receipts is damage, not permission to reset.
    """
    path = history_path(raw_dir).resolve()
    expected = scope(source_url,mode)
    with capture_lock(str(path)+'.lock'):
        if path.exists():
            return read_history(path,scope=expected)
        history = new_history(expected)
        for source in sorted((Path(raw_dir)/'grubhub-discovery').glob('*.json')):
            document = load_checkpoint(source,fields={'source_url':str,'observed_at':str,'complete':bool})
            if document.get('schema_version') == 2:
                raise CheckpointError(path,'grubhub_observation_history_missing','compact discovery receipts require their history')
            if document.get('schema_version',1) != 1:
                raise CheckpointError(source,'grubhub_legacy_discovery_schema_unsupported')
            if document.get('source_url') != source_url or (document.get('order_mode') or 'unspecified') != expected['order_mode']:
                raise CheckpointError(source,'grubhub_legacy_discovery_scope_mismatch')
            validate_object(document,fields={'items':list,'category_tabs':list})
            items, categories, warnings, conflicts = project_inventory(document['items'])
            traversal = document.get('traversal') or {}
            if traversal.get('overlap_review_required'):
                warnings.append('overlap_review_required')
            warnings.append('legacy_context_unverified')
            checksum = hashlib.sha256(source.read_bytes()).hexdigest()
            key, inventory, snapshot = make_observation(items=items,categories=categories,
                started_at=document['observed_at'],finished_at=document['observed_at'],timezone=None,
                context={'schedule_kind':'unverified','mode_evidence':'legacy_unknown','timezone_evidence':'legacy_unknown'},
                complete=document['complete'], stop_reason=traversal.get('stop_reason') or 'legacy_snapshot',
                warnings=warnings, observation_id='legacy-'+checksum,
                diagnostics={'legacy_artifact':{'path':str(source.resolve()),'sha256':checksum},
                             'overlap_gaps':traversal.get('overlap_gaps',[]),'conflicting_item_ids':conflicts})
            if any(row['observation_id'] == snapshot['observation_id'] for row in history['snapshots']):
                continue
            history['inventories'].setdefault(key,inventory)
            history['snapshots'].append(snapshot)
        history['snapshots'].sort(key=lambda row:(datetime.fromisoformat(row['finished_at'].replace('Z','+00:00')),row['observation_id']))
        validate_history(history,expected)
        atomic_json(path,history)
        return history


def record_discovery(raw_dir, source_url, mode, items, tabs, complete, *, traversal=None,
                     started_at=None, finished_at=None, timezone=None, mode_context=None, run_id=None):
    expected = scope(source_url,mode)
    prepare_history(raw_dir,source_url,mode)
    finished_at = finished_at or datetime.now(utc_timezone.utc).isoformat()
    projected, categories, warnings, conflicts = project_inventory(items)
    traversal = traversal or {}
    missing = missing_category_tabs(tabs, items)
    if missing:
        warnings.append('missing_category_tabs')
    if traversal.get('overlap_review_required'):
        warnings.append('overlap_review_required')
    mode_context = mode_context if isinstance(mode_context,dict) else {}
    verified = mode_context.get('ui_verified') is True and mode_context.get('selected_mode') == mode
    if not verified:
        warnings.append('unverified_order_mode')
    request_mode = mode_context.get('last_restaurant_request_mode')
    if request_mode and str(request_mode).casefold() != str(mode).casefold():
        warnings.append('restaurant_request_mode_mismatch')
    observation_id = (run_id or uuid.uuid4().hex)+':discovery'
    history = record_observation(history_path(raw_dir),scope=expected,items=projected,categories=categories,
        started_at=started_at or finished_at,finished_at=finished_at,timezone=timezone,
        context={'schedule_kind':'unverified','mode_evidence':mode_context.get('mode_evidence','native_radio') if verified else 'unverified',
                 'last_restaurant_request_mode':request_mode,
                 'timezone_evidence':'configured' if timezone else 'unknown'},
        complete=complete,stop_reason=traversal.get('stop_reason') or ('inventory_complete' if complete else 'incomplete'),
        warnings=warnings, observation_id=observation_id,
        diagnostics={'missing_categories':missing,'overlap_gaps':traversal.get('overlap_gaps',[]),
                     'conflicting_item_ids':conflicts})
    snapshot = next(row for row in history['snapshots'] if row['observation_id'] == observation_id)
    pointer = {'history_path':str(history_path(raw_dir).resolve()),
        'observation_id':snapshot['observation_id'],'inventory_id':snapshot['inventory_id']}
    document = {'schema_version':2,'source_url':source_url,'order_mode':mode,
        'observed_at':snapshot['finished_at'],'complete':complete,'category_tabs':tabs,'observation':pointer}
    if conflicts:
        # Preserve exact conflicting per-category fields; fleet task keys must
        # not be reconstructed from a lossy merged projection. Reuse this
        # source artifact across observations, rather than repeating the menu.
        source = {'items':sorted(items,key=lambda item:json.dumps(item,sort_keys=True,ensure_ascii=False))}
        content = (json.dumps(source,indent=2,sort_keys=True,ensure_ascii=False,allow_nan=False)+'\n').encode()
        source_path = Path(raw_dir)/'grubhub-discovery/source-items'/(digest(source)+'.json')
        if source_path.exists():
            if source_path.read_bytes() != content:
                raise CheckpointError(source_path,'grubhub_source_inventory_hash_mismatch')
            source_ref = {'path':str(source_path.resolve()),'sha256':hashlib.sha256(content).hexdigest()}
        else:
            source_ref = atomic_write(source_path,content)
        document['source_items_artifact'] = source_ref
    path = Path(raw_dir)/'grubhub-discovery'/(hashlib.sha256(observation_id.encode()).hexdigest()+'.json')
    evidence = {**atomic_json(path,document),'complete':complete,
                'observed_at':snapshot['finished_at'],'observation':pointer}
    return evidence


def read_discovery(reference, *, require_latest=False):
    """Read legacy full snapshots or resolve a compact receipt against history."""
    document = json.loads(read_artifact(reference))
    validate_object(document,fields={'source_url':str,'complete':bool})
    version = document.get('schema_version',1)
    if version == 1:
        validate_object(document,fields={'items':list})
        for item in document['items']:
            validate_object(item)
        if 'observation' not in document:
            if require_latest:
                source = Path(reference['path'])
                if not source.is_absolute():
                    source = Path(__file__).resolve().parents[2]/source
                current = read_history(history_path(source.parent.parent),
                    scope=scope(document['source_url'],document.get('order_mode')))
                if current and current['snapshots'] and current['snapshots'][-1]['observation_id'] != 'legacy-'+reference['sha256']:
                    raise ValueError('Legacy Grubhub discovery predates the current observation')
            return document
    elif version != 2:
        raise ValueError('Unsupported Grubhub discovery receipt')
    validate_object(document,fields={'order_mode':(str,type(None)),'observed_at':str,'observation':dict})
    pointer = document['observation']
    history = read_history(pointer['history_path'],scope=scope(document['source_url'],document['order_mode']))
    if history is None:
        raise ValueError('Grubhub discovery history missing')
    snapshot = next((row for row in history['snapshots'] if row['observation_id'] == pointer['observation_id']),None)
    if snapshot is None or snapshot['inventory_id'] != pointer['inventory_id'] or snapshot['complete'] != document['complete'] or snapshot['finished_at'] != document['observed_at']:
        raise ValueError('Grubhub discovery receipt/history mismatch')
    if require_latest and snapshot['observation_id'] != history['snapshots'][-1]['observation_id']:
        raise ValueError('Grubhub accepted discovery is no longer the latest observation')
    inventory = inventory_for(history,snapshot)
    if version == 1 or 'source_items_artifact' in document:
        if 'source_items_artifact' in document:
            source=json.loads(read_artifact(document['source_items_artifact']))
            validate_object(source,fields={'items':list})
            document={**document,'items':source['items']}
        items, categories, _, _ = project_inventory(document['items'])
        if digest(normalize_inventory(items,categories)) != pointer['inventory_id']:
            raise ValueError('Conflicting Grubhub source snapshot/history mismatch')
        return document
    items = []
    for key, item in inventory['items'].items():
        for category in item['category_ids']:
            fields = item['fields']
            items.append({'id':key,'category_id':category,'category_name':inventory['categories'][category],
                          'name':fields.get('name',''),'price':fields.get('price_text',''),
                          'description':fields.get('description','')})
    return {**document,'items':items}
