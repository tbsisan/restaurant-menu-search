"""Menufy run-bound proof replay using shared atomic storage, hashes and locks."""
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import uuid

from menu_capture_storage import atomic_json, atomic_write, read_artifact, load_checkpoint, CheckpointError
from menufy_browser import identity_from_state, settings_observation
from menufy_contract import (MenufyContractError, require_supported, validate_context,
                             detail_task, completion_summary, context_key, verify_fulfillment)
from menufy_data import parse_catalog, parse_options, validate_rendered, combine_size_states
import menufy_observation_history as observations


def now():
    return datetime.now(timezone.utc).isoformat()


def artifact(output,label,value,run_id):
    output=Path(output);directory=output.parent/(output.stem+'-raw');directory.mkdir(parents=True,exist_ok=True)
    directory.chmod(0o700)
    value=copy.deepcopy(value);bodies={}
    if isinstance(value,dict):
        for field in ('body','html','snapshot'):
            structured=field=='snapshot' and isinstance(value.get(field),dict)
            if not structured and not isinstance(value.get(field),str):continue
            data=value.pop(field)
            content=(json.dumps(data,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False) if structured else data).encode()
            checksum=hashlib.sha256(content).hexdigest()
            path=directory/('source-'+checksum+'.txt')
            if path.exists():
                if path.read_bytes()!=content:raise MenufyContractError('damaged_source_blob')
            else:atomic_write(path,content)
            bodies[field]={'path':str(path.resolve()),'sha256':checksum}
            if structured:bodies[field]['encoding']='json'
    return atomic_json(directory/(label+'-'+uuid.uuid4().hex+'.json'),
        {'schema_version':1,'platform':'menufy','run_id':run_id,'captured_at':now(),
         'label':label,'data':value,'body_artifacts':bodies})


def read(reference,run_id):
    saved=json.loads(read_artifact(reference))
    if (type(saved.get('schema_version')) is not int or saved['schema_version']!=1
            or saved.get('platform')!='menufy' or saved.get('run_id')!=run_id or 'data' not in saved
            or not isinstance(saved.get('body_artifacts'),dict)):
        raise MenufyContractError('invalid_artifact_run_binding')
    value=saved['data']
    if saved['body_artifacts'] and not isinstance(value,dict):raise MenufyContractError('invalid_artifact_body')
    for key,ref in saved['body_artifacts'].items():
        if key not in ('body','html','snapshot') or key in value:raise MenufyContractError('invalid_artifact_body')
        content=read_artifact(ref).decode('utf-8')
        value[key]=json.loads(content) if ref.get('encoding')=='json' else content
    return value


def load_work(output,url):
    path=Path(str(output)+'.checkpoint.json')
    work=load_checkpoint(path,schema_version=1)
    published=load_checkpoint(output,schema_version=1)
    if published is not None:
        try:
            require_supported(order_mode=published.get('order_mode'),source_schema=published.get('source_schema'),
                              schema_version=published.get('schema_version'))
        except MenufyContractError:
            raise CheckpointError(output,'menufy_output_source_schema') from None
    if published is not None and (published.get('platform')!='menufy' or published.get('source_url')!=url
                                 or published.get('order_mode')!='pickup' or work is None):
        raise CheckpointError(output,'menufy_output_or_checkpoint_mismatch')
    if work is None:
        return {'schema_version':1,'platform':'menufy','source_url':url,'order_mode':'pickup',
                'entries':{},'stages':[],'captures':[],'status':'new','selection':{},'batch_history':[]}
    if (work.get('platform')!='menufy' or work.get('source_url')!=url or work.get('order_mode')!='pickup'
            or not isinstance(work.get('entries'),dict) or not isinstance(work.get('stages'),list)
            or not isinstance(work.get('captures'),list)
            or any(not isinstance(stage,dict) for stage in work['stages'])
            or any(not isinstance(e,dict) or not isinstance(e.get('history'),list) for e in work['entries'].values())):
        raise CheckpointError(path,'menufy_checkpoint_identity_or_schema')
    if (work.get('observations') or (published or {}).get('discovery_observations')) and not observations.history_path(output).exists():
        raise CheckpointError(observations.history_path(output),'menufy_observation_history_missing')
    work.setdefault('selection',{});work.setdefault('batch_history',[])
    selection=work['selection']
    if not isinstance(selection,dict) or not isinstance(work['batch_history'],list):
        raise CheckpointError(path,'menufy_batch_schema')
    if selection:
        if (not isinstance(selection.get('batch_id'),str) or not isinstance(selection.get('context_key'),str)
                or not isinstance(selection.get('inventory_reference'),dict)):
            raise CheckpointError(path,'menufy_batch_schema')
        for key in ('selected_keys','deferred_keys'):
            keys=selection.get(key)
            if (not isinstance(keys,list) or any(not isinstance(k,str) for k in keys) or len(keys)!=len(set(keys))):
                raise CheckpointError(path,'menufy_batch_schema')
        if not set(selection['deferred_keys'])<=set(selection['selected_keys']):raise CheckpointError(path,'menufy_batch_schema')
    # Older published one-pair receipts need their original immutable publication
    # as inventory proof. Never fabricate an origin for interrupted legacy work.
    for entry in work['entries'].values():
        if entry.get('status')!='success' or entry.get('origin') or not entry.get('receipt'):continue
        detail=read(entry['receipt'],entry['run_id'])
        if detail.get('inventory'):continue
        for origin in work['captures']:
            saved=json.loads(read_artifact(origin));value=read(origin,saved['run_id'])
            if not value.get('workflow_version') and value.get('detail_receipt')==entry['receipt']:
                entry['origin']=origin;break
    return work


def checked_observation(value,identity,context,run_id):
    if not isinstance(value,dict) or 'evidence' not in value:raise MenufyContractError('missing_context_proof')
    expected=settings_observation(read(value['evidence'],run_id),identity,context)
    if value!={**expected,'evidence':value['evidence']}:raise MenufyContractError('context_proof_mismatch')
    return value


def validate_window(packet,identity,context,run_id):
    before=checked_observation(packet['context_before'],identity,context,run_id)
    after=checked_observation(packet['context_after'],identity,context,run_id)
    verify_fulfillment(context,before,after,request_started_at=packet['started_at'],request_finished_at=packet['finished_at'])


def validate_packet(packet,identity,context,run_id,url):
    if packet.get('status')!=200 or packet.get('url')!=url or packet.get('requested_url')!=url:
        raise MenufyContractError('invalid_response_evidence')
    if identity_from_state(packet.get('native'),expected_location_id=identity['location_id'])!=identity:
        raise MenufyContractError('identity_mismatch')
    content=packet.get('content_type','') or ''
    if ('api.menufy.com/' in url and 'application/json' not in content
            or 'api.menufy.com/' not in url and 'text/html' not in content):
        raise MenufyContractError('invalid_response_content_type')
    validate_window(packet,identity,context,run_id)


def validate_detail(receipt_ref,catalog,context,run_id):
    receipt=read(receipt_ref,run_id);identity=catalog['restaurant'];task=receipt['task']
    pairs=[r for r in catalog['result'] if (r['item_id'],r['section_id'])==(task.get('item_id'),task.get('section_id')) and r['detail_eligible']]
    if len(pairs)!=1:raise MenufyContractError('detail_item_missing')
    item=pairs[0];section=next(s for s in catalog['sections'] if s['section_id']==item['section_id'])
    if receipt.get('context')!=context or task!=detail_task(item,section,context):raise MenufyContractError('detail_binding_changed')
    packet=read(receipt['response'],run_id)
    validate_packet(packet,identity,context,run_id,identity['source_url'].rstrip('/')+task['item_route'])
    detailed=parse_options(packet['body'],item,section,location_id=identity['location_id'])
    native=read(receipt['native'],run_id);validate_window(native,identity,context,run_id)
    rendered=parse_options(native['html'],item,section,location_id=identity['location_id'])
    if detailed!=rendered:raise MenufyContractError('native_options_mismatch')
    states=[parse_options(read(ref,run_id)['html'],item,section,location_id=identity['location_id']) for ref in native.get('size_states',[])]
    detailed=combine_size_states(detailed,states)
    if receipt.get('normalized')!=detailed:raise MenufyContractError('native_options_mismatch')
    return item,task,detailed


def publication(catalog,context,run,evidence,pointers,receipt_ref,task,details):
    result=copy.deepcopy(catalog);keys=[]
    sections={s['section_id']:s for s in catalog['sections']}
    for row in result['result']:
        if row['detail_eligible']:keys.append(detail_task(row,sections[row['section_id']],context)['key'])
        if (row['item_id'],row['section_id'])==(task['item_id'],task['section_id']):
            row.update(copy.deepcopy(details),option_capture_status='success',option_receipt=receipt_ref)
        row.update(order_mode='pickup',order_mode_verified=True)
    completion=completion_summary(keys,[task['key']],[task['key']],inventory_validated=True)
    completion.update(menu_complete=False,restaurant_complete=False,complete=False,worker_scope='one_item_category_pair')
    result.update(order_mode='pickup',order_mode_verified=True,context=context,status='partial',complete=False,
        capture_run=run,evidence=evidence,discovery_observations=pointers,detail_receipt=receipt_ref,
        selected_task=task,completion=completion,
        detail_batch={'batch_id':run['run_id'],'context_key':context_key(context),'selected_keys':[task['key']],
                      'deferred_keys':[],'inventory_reference':evidence['initial_catalog']})
    result['inventory']['inventory_validated']=True
    return result


def validate_capture(capture,*,run_id=None,clock=None):
    require_supported(order_mode=capture.get('order_mode'),source_schema=capture.get('source_schema'),schema_version=capture.get('schema_version'))
    if capture.get('workflow_version')==2:
        from menufy_lifecycle import validate_publication
        return validate_publication(capture,run_id=run_id,clock=clock)
    if 'workflow_version' in capture:raise MenufyContractError('unsupported_workflow_version')
    run=capture['capture_run'];identity=capture['restaurant'];context=validate_context(capture['context'])
    if (run.get('run_id')!=run_id and run_id is not None or run.get('status')!='success'
            or run.get('backend')!='official-camoufox' or run.get('proxy_verified') is not True
            or run.get('cleanup_verified') is not True):raise MenufyContractError('invalid_capture_run')
    run_id=run['run_id'];evidence=capture['evidence']
    backend=read(evidence['backend'],run_id);egress=read(evidence['egress'],run_id)
    if backend.get('backend')!='official-camoufox' or backend.get('verified') is not True:raise MenufyContractError('invalid_backend_evidence')
    if (egress.get('verified') is not True or egress.get('method')!='browser_ip_echo_vs_direct'
            or egress.get('browser_sha256')==egress.get('direct_sha256')
            or any(not re.fullmatch(r'[0-9a-f]{64}',egress.get(k,'')) for k in ('browser_sha256','direct_sha256'))):
        raise MenufyContractError('invalid_egress_evidence')
    if identity_from_state(read(evidence['identity'],run_id),expected_location_id=context['location_id'])!=identity:
        raise MenufyContractError('identity_mismatch')
    prepared=checked_observation(read(evidence['fulfillment'],run_id),identity,context,run_id)
    catalogs=[];packets=[]
    for phase in ('initial','final'):
        source=read(evidence[phase+'_catalog'],run_id)
        validate_packet(source,identity,context,run_id,f"https://api.menufy.com/v1/locations/{identity['location_id']}/categories/all")
        catalog=parse_catalog(source['body'],identity,expected_location_id=context['location_id'])
        native=read(evidence[phase+'_rendered'],run_id);validate_window(native,identity,context,run_id)
        validate_rendered(catalog,native['snapshot'],context=context,observed_at=native['context_before']['observed_at'])
        observations.binding(capture['discovery_observations'][phase],catalog,context,evidence[phase+'_catalog'],run_id)
        catalogs.append(catalog);packets.extend((source,native))
    if not observations.same_inventory(*catalogs):raise MenufyContractError('inventory_changed_during_capture')
    item,task,detailed=validate_detail(capture['detail_receipt'],catalogs[0],context,run_id)
    expected=publication(catalogs[0],context,run,evidence,capture['discovery_observations'],capture['detail_receipt'],task,detailed)
    if expected!=capture:raise MenufyContractError('capture_normalization_mismatch')
    detail=read(capture['detail_receipt'],run_id)
    packets=packets[:2]+[read(detail['response'],run_id),read(detail['native'],run_id)]+packets[2:]
    stamps=[run['started_at'],egress['verified_at'],prepared['observed_at']]
    for packet in packets:
        stamps.extend((packet['context_before']['observed_at'],packet['started_at'],packet['finished_at'],packet['context_after']['observed_at']))
    stamps.append(run['finished_at'])
    try:
        times=[datetime.fromisoformat(t) for t in stamps]
        if any(t.utcoffset() is None for t in times) or times!=sorted(times):raise ValueError()
    except (ValueError,TypeError):raise MenufyContractError('invalid_evidence_timeline') from None
    return {'status':'partial','captured_pairs':1,'inventory_pairs':capture['completion']['inventory_tasks'],'complete':False}


def read_current(output,*,clock=None,max_age_hours=None):
    """An old valid publication cannot satisfy a newer failed worker attempt."""
    capture=load_checkpoint(output,schema_version=1)
    report=load_checkpoint(str(output)+'.attempts.json',schema_version=1)
    if capture is None or report is None or report.get('status') not in ('partial','complete'):
        raise MenufyContractError('latest_attempt_not_successful')
    if read(report['capture'],report['run_id'])!=capture:
        raise MenufyContractError('current_publication_changed')
    clock=clock or datetime.now(timezone.utc)
    if capture.get('workflow_version')==2:
        from menufy_lifecycle import validate_publication
        limit=capture['max_age_hours'] if max_age_hours is None else min(max_age_hours,capture['max_age_hours'])
        validate_publication(capture,run_id=report['run_id'],clock=clock,max_age_hours=limit)
    else:
        validate_capture(capture,run_id=report['run_id'])
        from menufy_lifecycle import fresh,DEFAULT_MAX_AGE_HOURS
        detail=read(capture['detail_receipt'],report['run_id']);packet=read(detail['response'],report['run_id'])
        catalog=read(capture['evidence']['initial_catalog'],report['run_id'])
        if not all(fresh(t,capture['context'],clock=clock,max_age_hours=max_age_hours or DEFAULT_MAX_AGE_HOURS)
                   for t in (packet['started_at'],catalog['started_at'])):
            raise MenufyContractError('detail_receipt_stale')
    return capture
