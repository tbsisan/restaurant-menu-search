"""Toast DOM/JSON-LD projection over shared observational menu history."""
from __future__ import annotations

from datetime import datetime, timezone as utc_timezone
import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import uuid

from menu_capture_storage import (atomic_json, atomic_write, capture_lock, load_checkpoint,
    read_artifact, CheckpointError)
from menu_observation_history import (new_history, read_history, record_observation,
    inventory_for, normalize_inventory, digest)
from toast_capture_storage import same_toast_source
from toast_discovery import coverage, inventory_cards, inventory_structure
from toast_options_api import menu_page_identity
import toast_app


def history_path(output):
    output=Path(output).resolve()
    return output.with_name(output.stem+'.discovery-history.json')


def journal_path(output):
    return Path(str(Path(output).resolve())+'.attempts.json')


def scope(url):
    identity=menu_page_identity(url)
    source_mode=parse_qs(urlsplit(url).query).get('diningOption',[None])[-1]
    mode='pickup' if toast_app.order_slug(url) else {'takeout':'pickup','delivery':'delivery'}.get(source_mode,source_mode or 'unspecified')
    # Inventory evidence has a page identity, not a verified restaurant GUID.
    return {'provider':'toast','restaurant_id':json.dumps(identity,separators=(',',':')),
            'source_url':url,'order_mode':mode}


def _history_for_source(path, url):
    """Keep the original scope for atomic appends, including its exact source URL."""
    expected = scope(url)
    history = read_history(path)
    if history is None:
        return new_history(expected)
    stored = history['scope']
    if not same_toast_source(stored['source_url'], url) or {**stored, 'source_url': url} != expected:
        raise CheckpointError(path, 'observation_history_invalid', 'Observation history scope mismatch')
    return history


def prepare_history(output,url,checkpoint=None):
    path=history_path(output)
    with capture_lock(str(path)+'.lock'):
        if path.exists():
            return _history_for_source(path, url)
        proof=((checkpoint or {}).get('harvest') or {}).get('discovery') or {}
        journal=load_checkpoint(journal_path(output))
        if 'observation' in proof or (journal or {}).get('observation'):
            raise CheckpointError(path,'toast_observation_history_missing')
        history=new_history(scope(url));sources=[]
        directory=Path(output).resolve().parent/(Path(output).stem+'-raw')/'toast-discovery'
        for source in sorted(directory.glob('*.json')):
            document=load_checkpoint(source)
            if document.get('observation_system'):
                raise CheckpointError(path,'toast_observation_history_missing')
            if not same_toast_source(document.get('requested_source_url',document.get('source_url')), url):
                raise CheckpointError(source,'toast_legacy_discovery_scope_mismatch')
            sources.append({'path':str(source.resolve()),'sha256':hashlib.sha256(source.read_bytes()).hexdigest()})
        # Older menu-only checkpoints have no discovery times or immutable
        # inventory receipt. Preserve their exact bytes once before replacement.
        if not sources and checkpoint is not None:
            content=Path(output).read_bytes();checksum=hashlib.sha256(content).hexdigest()
            archived=directory/('legacy-checkpoint-'+checksum+'.json')
            if archived.exists() and archived.read_bytes()!=content:
                raise CheckpointError(archived,'toast_legacy_archive_mismatch')
            reference=atomic_write(archived,content) if not archived.exists() else {'path':str(archived.resolve()),'sha256':checksum}
            sources.append(reference)
        if sources:
            history['undated_legacy_artifacts']=sources
        atomic_json(path,history)
        return history


def project_inventory(snapshot,cards):
    """Map ordinary cards to native category IDs; retain the featured shelf too."""
    warnings=set();conflicts=set();categories={};items={}
    try:
        structure=inventory_structure(snapshot)
    except (KeyError,TypeError,ValueError,AttributeError):
        structure={'item_groups':{},'issues':['unusable_structure']}
    if structure.get('issues'):
        warnings.add('structured_inventory_unavailable')
    def clean(value):return ' '.join(value.split()).casefold() if isinstance(value,str) else ''
    usable=[card for card in cards if isinstance(card,dict) and isinstance(card.get('item_id'),str) and card['item_id']]
    if len(usable)!=len(cards):warnings.add('invalid_cards')
    def order(card):
        fields={key:card.get(key) for key in ('name','description','price')}
        return clean(card.get('section'))=='featured items',str(card.get('section') or ''),card['item_id'],digest(fields)
    for card in sorted(usable,key=order):
        key=card['item_id'];name=card.get('section') or 'Uncategorized'
        choices=[group for group in structure['item_groups'].get(key,[]) if clean(group['name'])==clean(name)]
        ident=card.get('section_id')
        candidates=[group for group in choices if ident is None or group['group_id']==ident]
        if len(candidates)==1:
            category=candidates[0]['group_id']
        elif clean(name)=='featured items':
            category='shelf:featured-items'  # Known UI rollup, not a native UUID.
        else:
            category='label:'+name
            warnings.add('unknown_category_mapping')
        if category in categories and categories[category]!=name:
            conflicts.add(key)
        categories.setdefault(category,name)
        record=items.setdefault(key,{'item_id':key,'category_ids':[],'fields':{}})
        if category not in record['category_ids']:record['category_ids'].append(category)
        for source,target in [('name','name'),('description','description'),('price','price_text')]:
            value=card.get(source)
            if value is not None and not isinstance(value,str):
                value=None;warnings.add('invalid_card_fields')
            old=record['fields'].get(target)
            if old and value and old!=value:conflicts.add(key)
            if not old:record['fields'][target]=value
    if conflicts:warnings.add('conflicting_card_fields')
    return list(items.values()),categories,sorted(warnings),sorted(conflicts)


def observer(output,url,timezone,*,phase,run_id=None):
    started=datetime.now(utc_timezone.utc).isoformat();observation_id=uuid.uuid4().hex
    def record(receipt,artifact,cards):
        snapshot=receipt.get('snapshot') or {}
        items,categories,warnings,conflicts=project_inventory(snapshot,cards)
        expected=_history_for_source(history_path(output), url)['scope'];checks=receipt.get('coverage') or {}
        if not receipt['complete']:warnings.append('discovery_incomplete')
        if expected['order_mode'] not in ('pickup','delivery'):warnings.append('unverified_order_mode')
        history=record_observation(history_path(output),scope=expected,items=items,categories=categories,
            started_at=started,finished_at=datetime.now(utc_timezone.utc).isoformat(),timezone=timezone,
            context={'schedule_kind':'unverified','mode_evidence':'pickup_control' if toast_app.order_slug(url) else 'source_url',
                     'requested_source_url':url,
                     'source_dining_option':parse_qs(urlsplit(url).query).get('diningOption',[None])[-1],
                     'resolved_source_url':snapshot.get('source_url'),'timezone_evidence':'configured'},
            complete=receipt['complete'],stop_reason=receipt['traversal'].get('stop_reason') or 'unknown',
            warnings=warnings,observation_id=observation_id,
            diagnostics={'phase':phase,'run_id':run_id,'source_artifact':artifact,
                         'coverage_reasons':checks.get('reasons',[]),'conflicting_item_ids':conflicts})
        row=next(row for row in history['snapshots'] if row['observation_id']==observation_id)
        return {'history_path':str(history_path(output)),'observation_id':observation_id,'inventory_id':row['inventory_id']}
    return record


def current_observation(document,*,output=None,require_final=False):
    """History supplements, and never replaces, Toast's existing receipt checks."""
    try:
        harvest=document.get('harvest') or {};proof=harvest.get('discovery') or {}
        if output is not None:
            journal=load_checkpoint(journal_path(output))
            if journal and journal.get('run_id'):
                if journal['run_id']!=harvest.get('run_id'):return False
                if require_final and journal.get('status')!='complete':return False
        first=proof.get('observation')
        if first is None:
            if output is None:return True
            history=_history_for_source(history_path(output),document['source_url'])
            return not history['snapshots']
        history=_history_for_source(first['history_path'],document['source_url'])
        initial=next(row for row in history['snapshots'] if row['observation_id']==first['observation_id'])
        if initial['inventory_id']!=first['inventory_id'] or not initial['complete']:return False
        accepted=json.loads(read_artifact(proof['artifact']))
        snapshot = accepted['snapshot']
        checks = coverage(snapshot, document['source_url'], accepted['resolved_source_url'])
        if not checks['complete'] or checks != accepted['coverage']:return False
        items,categories,_,_=project_inventory(snapshot,inventory_cards(snapshot, checks))
        if normalize_inventory(items,categories)!=inventory_for(history,initial):return False
        if initial['diagnostics']['source_artifact']!=proof['artifact']:return False
        latest=history['snapshots'][-1]
        if not latest['complete'] or latest['inventory_id']!=initial['inventory_id']:return False
        if require_final:
            pointer=proof['final_observation']
            if pointer['history_path']!=first['history_path'] or pointer['observation_id']!=latest['observation_id'] or pointer['inventory_id']!=latest['inventory_id']:return False
            if latest['diagnostics']['source_artifact']!=proof['final_artifact']:return False
        return True
    except (OSError,ValueError,KeyError,TypeError,AttributeError,StopIteration):
        return False
