"""Content addressed source bodies, run-bound receipts and compact shared history."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import uuid

from appfront_contract import AppFrontError, digest, instant, context_key, validate_request, verify_fulfillment, completion
from appfront_data import decode_source, parse_catalog, parse_detail, parse_directory
from menu_capture_storage import atomic_json, atomic_write, read_artifact
from menu_observation_history import record_observation
from appfront_browser import native_observation


def now(): return datetime.now(timezone.utc).isoformat()


def artifact(output,label,value,run_id):
    directory=Path(str(output)+'.raw');directory.mkdir(parents=True,exist_ok=True);directory.chmod(0o700)
    value=deepcopy(value);body=None
    if isinstance(value,dict) and isinstance(value.get('body'),str):
        raw=value.pop('body').encode();checksum=hashlib.sha256(raw).hexdigest();path=directory/('source-'+checksum+'.json')
        if path.exists():
            if path.read_bytes()!=raw:raise AppFrontError('damaged_source_blob')
            body={'path':str(path.resolve()),'sha256':checksum}
        else:body=atomic_write(path,raw)
    return atomic_json(directory/(label+'-'+uuid.uuid4().hex+'.json'),{'schema_version':1,'platform':'appfront',
        'run_id':run_id,'recorded_at':now(),'data':value,'body':body})


def read(reference,run_id=None):
    envelope=decode_source(read_artifact(reference))
    if envelope.get('platform')!='appfront' or envelope.get('schema_version')!=1 or run_id and envelope.get('run_id')!=run_id:
        raise AppFrontError('artifact_run_mismatch')
    value=envelope['data']
    if envelope.get('body'):value['body']=read_artifact(envelope['body']).decode()
    return value


def validate_packet(packet, context=None, item_id=None, *, allow_preview=False):
    if (packet.get('method')!='GET' or packet.get('credentials_mode')!='omit' or packet.get('status')!=200
            or packet.get('requested_url')!=packet.get('response_url') or
            (packet.get('content_type')or'').split(';')[0].strip()!='application/json' or not isinstance(packet.get('body'),str)):
        raise AppFrontError('invalid_response_evidence')
    if instant(packet['started_at'])>instant(packet['finished_at']):raise AppFrontError('invalid_capture_window')
    if context:
        validate_request(packet['requested_url'],context,item_id)
        try:verify_fulfillment(context,packet['native_before'],packet['native_after'],started_at=packet['started_at'],finished_at=packet['finished_at'])
        except AppFrontError:
            if not allow_preview or context['schedule']['kind']!='preview':raise
    return packet


def observe(output,catalog,reference,packet,run_id,phase,*,warning=None,inventory=None,failed_at=None):
    ids=set(inventory['evaluation']['ordinary_item_ids'])if inventory else None
    items=[{'item_id':p['item_id'],'category_ids':[p['category_id']], 'fields':{
        'name':p['name'],'description':p['description'],'visibility':p['visibility'],
        'price_fingerprint':digest(p['serving_sizes'])}} for p in catalog['products'].values() if p['branch_candidate']and(ids is None or p['item_id']in ids)]
    categories={c['id']:c['name'] for c in catalog['categories']}
    context=deepcopy(catalog['context']);verified=bool(inventory and inventory['gate']['discovery_complete'])
    context.update(inventory_scope='ordinary_menu'if inventory else'branch_catalog_candidates',
                   inventory_time_basis=inventory['gate']['inventory_time_basis']if inventory else'unverified')
    return record_observation(str(output)+'.history.json',scope={'provider':'appfront',
        'restaurant_id':catalog['context']['business_id']+':'+catalog['context']['branch_id'],
        'source_url':catalog['context']['source_origin'],'order_mode':'pickup'},items=items,categories=categories,
        started_at=packet['started_at'],finished_at=packet['finished_at'],timezone=catalog['context']['timezone'],
        context=context,complete=verified,stop_reason=phase,warnings=[warning]if warning else[]if verified else['inventory_applicability_unverified'],
        observation_id=run_id+':'+phase,diagnostics={'source':reference,'offers_fingerprint':digest(catalog['offers']),
            **({'failed_at':failed_at}if failed_at else{})})


def replay(value):
    run=value['capture_run'];run_id=run['run_id'];context=value['context'];evidence=value['evidence']
    setup=read(evidence['setup'],run_id)
    directory=validate_packet(read(evidence['directory'],run_id))
    identity=parse_directory(directory['body'],source_url=directory['requested_url'],branch_id=context['branch_id'])
    if identity!=setup['identity'] or identity!=value['identity'] or context!=setup['context']:
        raise AppFrontError('setup_projection_mismatch')
    if any(context.get(k)!=identity.get(k)for k in ('source_origin','business_id','branch_id','pos_inner_menu_id','serving_option_id','timezone')):
        raise AppFrontError('setup_context_mismatch')
    packets=[read(evidence[k],run_id)for k in ('initial_catalog','final_catalog')]
    def check_native(packet):
        if context['schedule']['kind']=='preview':return
        for key in ('native_before','native_after'):
            actual=native_observation(packet[key]['raw_state'],identity,context['schedule'])
            if actual!=packet[key]:raise AppFrontError('native_context_projection_mismatch')
    for packet in packets:check_native(packet)
    catalogs=[parse_catalog(validate_packet(p,context,allow_preview=True)['body'],context,request_url=p['requested_url'],
                            interpretation_version=value.get('interpretation_version',1))for p in packets]
    if catalogs[0]['inventory_version']!=catalogs[1]['inventory_version']:raise AppFrontError('inventory_changed_during_capture')
    details={}
    for ident,reference in evidence.get('details',{}).items():
        p=validate_packet(read(reference,run_id),context,ident,allow_preview=True)
        check_native(p)
        if not instant(packets[0]['finished_at'])<=instant(p['started_at'])<=instant(p['finished_at'])<=instant(packets[1]['started_at']):
            raise AppFrontError('detail_outside_inventory_bookends')
        details[ident]=parse_detail(p['body'],catalogs[0],ident,request_url=p['requested_url'],interpretation_version=value.get('interpretation_version',1))
    return catalogs[0],details


def validate_publication(value,*,run_id=None):
    if value.get('workflow_version')==2:
        from appfront_lifecycle import validate_batch_publication
        return validate_batch_publication(value,run_id=run_id)
    if value.get('platform')!='appfront' or value.get('schema_version')!=1:raise AppFrontError('unsupported_capture_schema')
    run=value['capture_run']
    if run_id and run['run_id']!=run_id:raise AppFrontError('capture_run_mismatch')
    if not run.get('cleanup_verified') or run.get('backend')!='official-camoufox' or not run.get('proxy_verified'):
        raise AppFrontError('invalid_capture_runtime')
    catalog,details=replay(value)
    if (value['inventory_version']!=catalog['inventory_version'] or value['details']!=details
            or any(value[k]!=catalog[k]for k in ('products','result','offers','coverage'))):
        raise AppFrontError('publication_projection_mismatch')
    succeeded=[ident for ident,detail in details.items()if detail['detail_supported']and value['context']['schedule']['kind']!='preview']
    expected=completion(ordinary_ids=catalog['ordinary_item_ids'],promotional_ids=[],selected_ids=list(details),successful_ids=succeeded,
                        context_verified=value['context']['schedule']['kind']!='preview',latest_attempt_valid=True)
    if value['completion']!=expected:raise AppFrontError('completion_projection_mismatch')
    runtime=read(value['evidence']['runtime'],run['run_id'])
    if runtime.get('backend')!='official-camoufox' or runtime.get('headless')is not False or not runtime.get('egress',{}).get('verified'):
        raise AppFrontError('invalid_capture_runtime')
    egress=runtime['egress']
    if egress.get('browser_sha256')==egress.get('direct_sha256'):raise AppFrontError('invalid_capture_runtime')
    first=read(value['evidence']['initial_catalog'],run['run_id']);last=read(value['evidence']['final_catalog'],run['run_id'])
    if not instant(run['started_at'])<=instant(egress['verified_at'])<=instant(first['started_at'])<=instant(last['finished_at'])<=instant(run['finished_at']):
        raise AppFrontError('invalid_capture_window')
    if value['completion'].get('complete') or value['completion'].get('restaurant_complete'):
        raise AppFrontError('unvalidated_inventory_completion')
    return value
