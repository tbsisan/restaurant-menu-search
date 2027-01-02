"""Clover embedded-catalog observations over the shared history format."""
from __future__ import annotations

import copy
from datetime import datetime,timezone as utc_timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
import uuid

from clover_catalog import GIFT_CATEGORY,GIFT_ITEM,CatalogError,extract_catalog,normalize_catalog
from clover_fulfillment import ALL_MODES,CATALOG_ONLY_MODE,FulfillmentError,ordering_availability,verify
from menu_capture_storage import atomic_json,atomic_write,capture_lock,load_checkpoint,CheckpointError
from menu_observation_history import new_history,read_history,record_observation,normalize_inventory,inventory_for,digest


def source_identity(url):
    if not isinstance(url,str):raise ValueError('Invalid Clover URL')
    parts=urlsplit(url)
    if parts.scheme!='https' or parts.username or parts.password or parts.port or parts.fragment:
        raise ValueError('Invalid Clover URL')
    if parts.hostname in ('clover.com','www.clover.com'):
        match=re.fullmatch(r'/online-ordering/([A-Za-z0-9_-]+)/?',parts.path)
        if match and match[1].casefold() != 'not-found':return 'id',match[1]
    match=re.fullmatch(r'([a-z0-9][a-z0-9-]*)\.cloveronline\.com',parts.hostname or '')
    if match and parts.path in ('','/','/menu/all','/menu/all/'):
        return 'slug',match[1]
    raise ValueError('Invalid Clover merchant menu URL')


def scope(url,mode):
    if mode not in ALL_MODES:raise ValueError('Clover observations require an explicit mode')
    return {'provider':'clover','restaurant_id':json.dumps(source_identity(url),separators=(',',':')),
            'source_url':url,'order_mode':mode}


def history_path(output):
    output=Path(output).resolve()
    return output.with_name(output.stem+'.discovery-history.json')


def prepare_history(output,url,mode,previous=None):
    path=history_path(output);expected=scope(url,mode)
    with capture_lock(str(path)+'.lock'):
        if path.exists():return read_history(path,scope=expected)
        report=load_checkpoint(str(output)+'.attempts.json')
        if (previous or {}).get('observation') or (report or {}).get('observation'):
            raise CheckpointError(path,'clover_observation_history_missing')
        history=new_history(expected)
        if previous:
            # Structured captures already have immutable source/proof files.
            # Keep a small reconstructable index instead of copying option trees.
            directory=Path(output).resolve().parent/(Path(output).stem+'-raw')/'clover'
            if isinstance(previous.get('raw_artifact'),dict):
                index={key:previous.get(key) for key in ('schema_version','source_url','options_captured','complete',
                    'raw_artifact','completion','capture_run','capture_backend','proxy_verified') if key in previous}
                index.update(method='legacy-clover-source-index',timestamp_basis='capture_record_only')
                content=(json.dumps(index,indent=2,ensure_ascii=False,allow_nan=False)+'\n').encode()
            else:
                content=Path(output).read_bytes()  # DOM-only legacy data has no other source.
            checksum=hashlib.sha256(content).hexdigest();archived=directory/('legacy-'+checksum+'.json')
            if archived.exists() and archived.read_bytes()!=content:
                raise CheckpointError(archived,'clover_legacy_archive_mismatch')
            reference=atomic_write(archived,content) if not archived.exists() else {'path':str(archived.resolve()),'sha256':checksum}
            history['undated_legacy_artifacts']=[reference]
        atomic_json(path,history)
        return history


def project_inventory(capture):
    categories={key:value['name'] for key,value in capture['catalog']['categories'].items()}
    if any(item.get('id') == GIFT_ITEM for item in capture['catalog'].get('items', [])):
        categories.pop(GIFT_CATEGORY, None)
    items={}
    for item in capture['items']:
        key=item['item_id']
        fields={name:item.get(name) for name in ('name','description','price','price_cents','currency','available')}
        fields.update(price_type=item.get('price_type','FIXED'),unit_name=item.get('unit_name'),
                      unit_price_cents=item.get('unit_price_cents'),has_options=bool(item.get('modifier_group_ids')))
        if 'variant' in item:
            fields.update(variant_id=item['variant']['id'], variant_name=item['variant']['name'])
        record={'item_id':key,'category_ids':list(item['category_ids']),'fields':fields}
        if key in items and items[key]!=record:
            raise ValueError('Conflicting Clover item occurrences')
        items[key]=record
    return list(items.values()),categories


def _partial_capture(snapshot,url):
    catalog,merchant=extract_catalog(snapshot.get('flight_scripts'),snapshot.get('url'),url)
    items=normalize_catalog(catalog,merchant,snapshot['url'],include_options=False)
    return {'catalog':catalog,'merchant':merchant,'items':items,'fulfillment':verify(snapshot,merchant['id'])}


def observer(output,url,mode,timezone,*,run_id,label):
    started=datetime.now(utc_timezone.utc).isoformat();observation_id=uuid.uuid4().hex
    def record(capture,snapshot,source_artifact,progress,complete):
        warnings=[];reason=None
        if capture is None and isinstance(snapshot,dict):
            try:capture=_partial_capture(snapshot,url)
            except (CatalogError,ValueError,TypeError,KeyError,AttributeError,RecursionError):
                reason='catalog_projection_unavailable'
        fulfillment=(capture or {}).get('fulfillment') or {'verified':False,'mode':'unknown'}
        merchant_id=(capture or {}).get('merchant',{}).get('id')
        avail=(capture or {}).get('ordering_availability')
        if avail is None and isinstance(snapshot,dict) and merchant_id is not None:
            try:avail=ordering_availability(snapshot,merchant_id)
            except (CatalogError,FulfillmentError,ValueError,TypeError,KeyError,AttributeError):avail=None
        verified=fulfillment.get('verified') is True and fulfillment.get('mode')==mode
        if not verified:warnings.append('fulfillment_unverified')
        if isinstance(avail,dict) and avail.get('status')=='not_accepting_orders':
            warnings.append('ordering_unavailable')
        if not complete:warnings.append('discovery_incomplete')
        if reason:warnings.append(reason)
        # A verified different service must not become a pickup/delivery price
        # observation in the requested namespace.
        if fulfillment.get('verified') is True and fulfillment.get('mode')!=mode:
            capture=None;warnings.append('fulfillment_changed')
        items,categories=project_inventory(capture) if capture is not None else ([],{})
        context={'surface':'embedded_catalog','merchant_id':merchant_id,
            'fulfillment_verified':verified,'observed_mode':fulfillment.get('mode'),
            'mode_evidence':fulfillment.get('method','unverified'),'scheduled':copy.deepcopy(fulfillment.get('scheduled')),
            'service_id':fulfillment.get('service_id'),'order_type_id':fulfillment.get('order_type_id'),
            'delivery_address_sha256':digest(fulfillment['delivery_address']) if fulfillment.get('delivery_address') else None,
            'resolved_source_url':snapshot.get('url') if isinstance(snapshot,dict) else None,
            'timezone_evidence':'configured'}
        if avail is not None:
            context['ordering_availability']=copy.deepcopy(avail)
        row_complete=bool(complete and fulfillment.get('verified') is False) if mode==CATALOG_ONLY_MODE else bool(complete and verified)
        history=record_observation(history_path(output),scope=scope(url,mode),items=items,categories=categories,
            started_at=started,finished_at=datetime.now(utc_timezone.utc).isoformat(),timezone=timezone,
            context=context,complete=row_complete,stop_reason=progress.get('stop_reason') or 'unknown',
            warnings=warnings,observation_id=observation_id,
            diagnostics={'run_id':run_id,'attempt_label':label,'source_artifact':source_artifact})
        row=next(row for row in history['snapshots'] if row['observation_id']==observation_id)
        return {'history_path':str(history_path(output)),'observation_id':observation_id,'inventory_id':row['inventory_id']}
    return record


def current_observation(document,*,output=None,mode=None):
    try:
        if output is not None:
            report=load_checkpoint(str(output)+'.attempts.json')
            if report is not None and (report.get('source_url')!=document['source_url'] or
                    report.get('run_id')!=document.get('capture_run',{}).get('run_id') or
                    report.get('status')!='success' or (mode is not None and report.get('order_mode')!=mode)):
                return False
        pointer=document.get('observation')
        if pointer is None:
            if output is None:return True
            history=read_history(history_path(output),scope=scope(document['source_url'],mode or document['fulfillment']['mode']))
            return not history['snapshots']
        expected=scope(document['source_url'],mode or (document.get('capture_run') or {}).get('order_mode') or document['fulfillment']['mode'])
        history=read_history(pointer['history_path'],scope=expected);row=history['snapshots'][-1]
        if row['observation_id']!=pointer['observation_id'] or row['inventory_id']!=pointer['inventory_id'] or not row['complete']:
            return False
        if row['diagnostics']['source_artifact']!=document['raw_artifact']:return False
        if document.get('capture_run') and row['diagnostics']['run_id']!=document['capture_run']['run_id']:return False
        if expected['order_mode']==CATALOG_ONLY_MODE:
            if row['context']['fulfillment_verified'] or (document.get('capture_run') or {}).get('order_mode')!=CATALOG_ONLY_MODE:
                return False
        elif not row['context']['fulfillment_verified'] or row['context']['observed_mode']!=expected['order_mode']:
            return False
        items,categories=project_inventory(document)
        return normalize_inventory(items,categories)==inventory_for(history,row)
    except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError):
        return False
