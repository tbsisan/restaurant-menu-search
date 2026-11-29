"""Run-bound Square artifacts and replay validation over shared file storage."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import uuid
from urllib.parse import parse_qs,urlsplit

from menu_capture_storage import atomic_json,atomic_write,read_artifact,load_checkpoint,CheckpointError
from square_contract import (CAPTURE_SCHEMA_VERSION,SOURCE_SCHEMA,REQUIRED_RELATIONS,
                             SquareContractError,canonical_url,context_key,validate_context,
                             validate_request,verify_fulfillment,validate_receipt_descriptor,completion_summary)
from square_browser import (api_base,identity_from_sources,derive_context,observation_from_state)
from square_data import (decode_source,parse_location_settings,parse_categories,parse_products,
                         parse_item_availability,assemble_catalog)
import square_observation_history as observations


def now():
    return datetime.now(timezone.utc).isoformat()


def artifact(output,label,value,run_id):
    directory=Path(output).parent/(Path(output).stem+'-raw');directory.mkdir(parents=True,exist_ok=True);directory.chmod(0o700)
    value=deepcopy(value);bodies={}
    if isinstance(value,dict) and isinstance(value.get('body'),str):
        raw=value.pop('body').encode();checksum=hashlib.sha256(raw).hexdigest();path=directory/('source-'+checksum+'.txt')
        if path.exists():
            if path.read_bytes()!=raw:raise SquareContractError('damaged_source_blob')
        else:atomic_write(path,raw)
        bodies['body']={'path':str(path.resolve()),'sha256':checksum}
    token=uuid.uuid4().hex
    return atomic_json(directory/(label+'-'+token+'.json'),
        {'schema_version':1,'platform':'square','run_id':run_id,'artifact_id':token,'captured_at':now(),'label':label,
         'data':value,'body_artifacts':bodies})


def read(reference,run_id):
    saved=decode_source(read_artifact(reference))
    if (type(saved.get('schema_version')) is not int or saved['schema_version']!=1
            or saved.get('platform')!='square' or saved.get('run_id')!=run_id
            or 'data' not in saved or not isinstance(saved.get('body_artifacts'),dict)):
        raise SquareContractError('invalid_artifact_run_binding')
    value=saved['data']
    for key,ref in saved['body_artifacts'].items():
        if key!='body' or not isinstance(value,dict) or key in value:raise SquareContractError('invalid_artifact_body')
        value[key]=read_artifact(ref).decode('utf-8')
    return value


def load_work(output,url):
    path=Path(str(output)+'.checkpoint.json');work=load_checkpoint(path,schema_version=1)
    published=load_checkpoint(output,schema_version=1)
    if published is not None and (work is None or published.get('platform')!='square'
            or published.get('source_url')!=url or published.get('order_mode')!='pickup'):
        raise CheckpointError(output,'square_output_or_checkpoint_mismatch')
    if work is None:
        return {'schema_version':1,'platform':'square','source_url':url,'order_mode':'pickup',
                'stages':[],'units':{},'captures':[],'status':'new'}
    if (work.get('platform')!='square' or work.get('source_url')!=url or work.get('order_mode')!='pickup'
            or not isinstance(work.get('stages'),list) or not isinstance(work.get('units'),dict)
            or not isinstance(work.get('captures'),list) or any(not isinstance(s,dict) for s in work['stages'])
            or any(not isinstance(v,dict) for v in work['units'].values())):
        raise CheckpointError(path,'square_checkpoint_identity_or_schema')
    if work.get('observations') and not observations.history_path(output).exists():
        raise CheckpointError(observations.history_path(output),'square_observation_history_missing')
    if work.get('workflow_version')==2 and (not isinstance(work.get('bulk_entries',{}),dict)
            or any(not isinstance(e,dict) for e in work.get('bulk_entries',{}).values())
            or work.get('selection') is not None and not isinstance(work['selection'],dict)):
        raise CheckpointError(path,'square_checkpoint_batch_schema')
    return work


def _response(packet):
    if (packet.get('method')!='GET' or packet.get('status')!=200
            or packet.get('requested_url')!=packet.get('response_url')
            or 'application/json' not in (packet.get('content_type') or '')
            or not isinstance(packet.get('body'),str)):
        raise SquareContractError('invalid_response_evidence')
    try:
        start=datetime.fromisoformat(packet['started_at'].replace('Z','+00:00'))
        finish=datetime.fromisoformat(packet['finished_at'].replace('Z','+00:00'))
        if start.utcoffset() is None or finish.utcoffset() is None or finish<start:raise ValueError()
    except (KeyError,TypeError,ValueError):raise SquareContractError('invalid_capture_window') from None


def validate_setup(reference,run_id):
    proof=read(reference,run_id);locations=read(proof['locations'],run_id);schedule=read(proof['schedule'],run_id)
    _response(locations);_response(schedule)
    ident=identity_from_sources(proof['native'],locations['body'],proof['requested_url'],
        expected_location_id=proof['identity']['location_id'],expected_identity=proof['identity'])
    base=api_base(proof['native']);p=urlsplit(locations['requested_url'])
    if p.scheme+'://'+p.netloc+p.path!=base+'/store-locations':raise SquareContractError('identity_request_mismatch')
    p=urlsplit(schedule['requested_url']);q=parse_qs(p.query)
    if (p.scheme+'://'+p.netloc+p.path!=base+f"/store-locations/{ident['location_id']}/schedule"
            or q.get('fulfillment')!=['pickup']):raise SquareContractError('schedule_request_mismatch')
    loc=parse_location_settings(locations['body'],ident,requested_url=proof['requested_url'])
    early=decode_source(schedule['body'])['data']['earliest']
    if (type(early['time_unix']) is not int or datetime.fromisoformat(early['time_iso8601']).timestamp()!=early['time_unix']):
        raise SquareContractError('schedule_response_mismatch')
    context,ready,label=derive_context(proof['native'],ident,loc,schedule,requested=proof['requested'])
    if (observations.digest(proof['context'])!=observations.digest(context)
            or type(proof['effective_ready_at']) is not int or proof['effective_ready_at']!=ready
            or proof['accepted_label']!=label or observations.digest(proof['location'])!=observations.digest(loc)):
        raise SquareContractError('fulfillment_proof_mismatch')
    observation_from_state(proof['native'],ident,context,ready,label)
    return proof


def validate_packet(reference,task,proof,run_id):
    packet=read(reference,run_id);_response(packet)
    if task['context']!=proof['context'] or task['effective_ready_at']!=proof['effective_ready_at']:
        raise SquareContractError('receipt_scope_mismatch')
    validate_request(task,packet['requested_url'])
    return validate_bound_response(reference,proof,run_id,packet['requested_url'])


def validate_bound_response(reference,proof,run_id,url):
    packet=read(reference,run_id);_response(packet)
    if packet['requested_url']!=url:raise SquareContractError('request_context_mismatch')
    before=observation_from_state(packet['native_before'],proof['identity'],proof['context'],proof['effective_ready_at'],proof['accepted_label'])
    after=observation_from_state(packet['native_after'],proof['identity'],proof['context'],proof['effective_ready_at'],proof['accepted_label'])
    verify_fulfillment(proof['context'],before,after,request_started_at=packet['started_at'],request_finished_at=packet['finished_at'])
    return packet


def parse_catalog_unit(unit,packet,proof,run_id,categories):
    from square_catalog_details import detail_url,expanded_source,needs_detail
    rows={r['id']:r for r in decode_source(packet['body'])['data']}
    details=[]
    for entry in unit.get('details',[]):
        item=entry['item_id']
        if item not in rows or not needs_detail(rows[item],proof['identity'],categories):raise SquareContractError('unnecessary_detail_binding')
        product=validate_bound_response(entry['product'],proof,run_id,detail_url(proof,item,'product'))
        skus=[validate_bound_response(ref,proof,run_id,detail_url(proof,item,'skus',i))['body'] for i,ref in enumerate(entry['skus'],1)]
        details.append({'item_id':item,'product':product['body'],'skus':skus})
    return parse_products(expanded_source(packet['body'],details),proof['identity'],categories,parser_revision=unit.get('parser_revision',1))


def coverage_for(task,parsed):
    if task['kind']=='catalog_page':
        return {'pagination':parsed['pagination'],'products':[{
            'item_id':p['item_id'],'catalog_site_id':task['context']['catalog_site_id'],
            'sku_ids':[v['variant_id'] for v in p['variants']],
            'modifier_group_ids':[g['platform_group_id'] for g in p['option_groups']],
            'option_ids':[o['option_id'] for o in p['variant_options']],
            'complete_relations':[key for key in REQUIRED_RELATIONS if p['options_captured'] or key not in ('options','skus')]
            } for p in parsed['result']]}
    if task['kind']=='categories':return {'category_ids':[s['section_id'] for s in parsed['sections']]}
    return {'product_ids':sorted(parsed['items'])}


def descriptor(task,packet,packet_ref,parsed,run_id):
    saved=decode_source(read_artifact(packet_ref));body=saved['body_artifacts']['body']
    receipt={'schema_version':1,'source_schema':SOURCE_SCHEMA,'task_key':task['key'],'context_key':context_key(task['context']),
        'effective_ready_at':task['effective_ready_at'],'run_id':run_id,'attempt_id':saved['artifact_id'],
        'method':packet['method'],'status':packet['status'],'request_url':packet['requested_url'],
        'request_started_at':packet['started_at'],'request_finished_at':packet['finished_at'],
        'body':body,'coverage':coverage_for(task,parsed)}
    try:validate_receipt_descriptor(receipt,task);complete=True
    except SquareContractError as error:
        if error.code!='incomplete_relation_coverage':raise
        complete=False
    return receipt,complete


def replay_discovery(references,proof,run_id,*,allow_incomplete=False):
    units=[read(ref,run_id) for ref in references]
    if len({u['task']['key'] for u in units})!=len(units):raise SquareContractError('duplicate_worker_units')
    counts=[sum(u['task']['kind']==kind for u in units) for kind in ('categories','catalog_page')]
    if any(n>1 for n in counts) or not allow_incomplete and counts!=[1,1]:
        raise SquareContractError('invalid_worker_scope')
    ordered=sorted(units,key=lambda u:('categories','catalog_page','availability_batch').index(u['task']['kind']))
    categories=page=None;batches=[];tasks=[];successful=[]
    for unit in ordered:
        task=unit['task'];packet=validate_packet(unit['packet'],task,proof,run_id)
        if task['kind']=='categories':parsed=parse_categories(packet['body'],proof['context'],effective_ready_at=proof['effective_ready_at']);categories=parsed
        elif task['kind']=='catalog_page':
            parsed=parse_catalog_unit(unit,packet,proof,run_id,categories);page=parsed
            if parsed['pagination']['current_page']!=task['page'] or parsed['pagination']['per_page']!=task['per_page']:
                raise SquareContractError('pagination_request_mismatch')
        else:
            parsed=parse_item_availability(packet['body'],proof['context'],effective_ready_at=proof['effective_ready_at'],product_ids=task['product_ids']);batches.append(parsed)
        actual,complete=descriptor(task,packet,unit['packet'],parsed,run_id)
        if observations.digest(unit.get('descriptor'))!=observations.digest(actual) or unit.get('coverage_complete') is not complete:
            raise SquareContractError('unit_receipt_mismatch')
        tasks.append(task)
        if complete:successful.append(task['key'])
    if page is None:
        if allow_incomplete:return None,tasks,successful
        raise SquareContractError('invalid_worker_scope')
    catalog=assemble_catalog([page],proof['identity'],categories,availability_batches=batches,location_settings=proof['location'])
    if not allow_incomplete and not catalog['inventory']['availability_complete']:raise SquareContractError('incomplete_availability_coverage')
    return catalog,tasks,successful


def validate_runtime(evidence,run_id):
    """Replay common setup for publications and interrupted checkpoint progress."""
    backend=read(evidence['backend'],run_id);egress=read(evidence['egress'],run_id)
    if backend.get('backend')!='official-camoufox' or backend.get('verified') is not True:raise SquareContractError('invalid_backend_evidence')
    if (egress.get('verified') is not True or egress.get('method')!='browser_ip_echo_vs_direct'
            or egress.get('browser_sha256')==egress.get('direct_sha256')
            or any(not isinstance(egress.get(k),str) or not re.fullmatch(r'[0-9a-f]{64}',egress[k]) for k in ('browser_sha256','direct_sha256'))):
        raise SquareContractError('invalid_egress_evidence')
    return validate_setup(evidence['setup'],run_id)


def publication(catalog,run,evidence,pointers,tasks,successful):
    result=deepcopy(catalog);context=validate_context(catalog['context'])
    progress=completion_summary(tasks,[t['key'] for t in tasks],successful,inventory_validated=False,
        relations_validated=catalog['inventory']['parsed_details_complete'],context_verified=True,latest_attempt_valid=True)
    progress.update(worker_scope='one_expanded_catalog_page',catalog_page=next(t['page'] for t in tasks if t['kind']=='catalog_page'))
    result.update(status='partial',order_mode='pickup',order_mode_verified=True,capture_run=run,evidence=evidence,
        discovery_observations=pointers,completion=progress,complete=False)
    for row in result['result']:
        row.update(order_mode='pickup',order_mode_verified=True,
                   bulk_task_key=next(t['key'] for t in tasks if t['kind']=='catalog_page'))
    return result


def validate_capture(capture,*,run_id=None,output=None):
    if capture.get('workflow_version')==2:
        from square_lifecycle import validate_publication
        result=validate_publication(capture,run_id=run_id)
        if output is not None:
            work=load_checkpoint(str(output)+'.checkpoint.json',schema_version=1)
            if (not work or work.get('run_id')!=capture['capture_run']['run_id']
                    or work.get('status')!=capture['status'] or work.get('last_attempt',{}).get('status')!=capture['status']
                    or work['last_attempt'].get('run_id')!=capture['capture_run']['run_id']):
                raise SquareContractError('newer_attempt_invalidates_output')
        return result
    run=capture['capture_run'];run_id=run_id or run['run_id']
    if (run['run_id']!=run_id or run.get('status')!='success' or run.get('backend')!='official-camoufox'
            or run.get('proxy_verified') is not True or run.get('cleanup_verified') is not True):
        raise SquareContractError('invalid_capture_run')
    try:
        start=datetime.fromisoformat(run['started_at'].replace('Z','+00:00'))
        finish=datetime.fromisoformat(run['finished_at'].replace('Z','+00:00'))
        if start.utcoffset() is None or finish.utcoffset() is None or finish<start:raise ValueError()
    except (KeyError,TypeError,ValueError,AttributeError):raise SquareContractError('invalid_capture_run') from None
    evidence=capture['evidence'];proof=validate_runtime(evidence,run_id)
    initial,_,_=replay_discovery(evidence['initial'],proof,run_id)
    final,tasks,successful=replay_discovery(evidence['final'],proof,run_id)
    if observations.discovery_signature(initial)!=observations.discovery_signature(final):
        raise SquareContractError('inventory_changed_during_capture')
    for phase,catalog in [('initial',initial),('final',final)]:
        observations.validate_pointer(capture['discovery_observations'][phase],catalog,proof['context'],evidence[phase],run_id,phase)
    expected=publication(final,run,evidence,capture['discovery_observations'],tasks,successful)
    if observations.digest(capture)!=observations.digest(expected):raise SquareContractError('capture_evidence_mismatch')
    if output is not None:
        work=load_checkpoint(str(output)+'.checkpoint.json',schema_version=1)
        if (not work or work.get('run_id')!=run_id or work.get('status')!='partial'
                or work.get('last_attempt',{}).get('run_id')!=run_id or work['last_attempt'].get('status')!='partial'):
            raise SquareContractError('newer_attempt_invalidates_output')
    return capture
