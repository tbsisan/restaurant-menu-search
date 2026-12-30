"""BeyondMenu schemas, immutable receipts and resume identity over shared I/O."""
import copy
from datetime import date, datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import time
from zoneinfo import ZoneInfo

from beyondmenu_catalog import restaurant_id
from beyondmenu_fulfillment import FulfillmentError, fingerprint, verify_context
from menu_capture_storage import (CheckpointError, atomic_json, atomic_write, load_checkpoint,
                                  read_artifact, validate_object)

SCHEMA = 1
ITEM_FIELDS = ('item_id', 'name', 'description', 'price', 'price_amount', 'price_is_starting')


def checkpoint_path(output): return Path(str(output)+'.checkpoint.json')
def lock_path(output): return Path(str(output)+'.lock')


def archive(output, area, label, value, *, extension=None):
    raw = value.encode() if isinstance(value, str) else (
        json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)+'\n').encode()
    digest = hashlib.sha256(raw).hexdigest()
    label = re.sub(r'[^a-zA-Z0-9_-]', '_', label)
    path = Path(output).parent/(Path(output).stem+'-raw')/('beyondmenu-'+area)/(
        label+'-'+digest+(extension or ('.txt' if isinstance(value, str) else '.json')))
    if path.exists():
        previous=path.read_bytes()
        if previous==raw:return {'path':str(path.resolve()),'sha256':digest}
        # Retain damaged bytes before restoring a content-addressed location.
        atomic_write(path.with_name(path.name+'.damaged-'+hashlib.sha256(previous).hexdigest()),previous)
    return atomic_write(path, raw)


def item_identity(item): return {k: item.get(k) for k in ITEM_FIELDS}


def context_key(fulfillment):
    verify_context(fulfillment['state'], fulfillment)
    schedule = fulfillment['schedule']
    validate_object(schedule, fields={'kind': str, 'timezone': str})
    if schedule['kind'] not in ('asap', 'scheduled'): raise ValueError('Unknown scheduling context')
    # "Today" alone is not a date: prevent yesterday's pickup prices being
    # reused tomorrow. ASAP caches are limited to the local capture date too.
    day = schedule.get('date') if schedule['kind']=='scheduled' else fulfillment.get('capture_date')
    if not day: raise ValueError('Missing absolute fulfillment date')
    date.fromisoformat(day)
    date.fromisoformat(fulfillment['capture_date'])
    ZoneInfo(schedule['timezone'])
    if schedule['kind']=='scheduled' and (not isinstance(schedule.get('minute'),str) or
            not schedule['minute'].isdigit() or not 0<=int(schedule['minute'])<1440):
        raise ValueError('Invalid scheduled minute')
    return fingerprint({'signature': fulfillment['signature'], 'kind': schedule['kind'],
        'date': day, 'minute': schedule.get('minute'), 'timezone': schedule['timezone'],
        'captured_on':fulfillment.get('capture_date')})


def dated_context(fulfillment,*,captured_at=None):
    context = copy.deepcopy(fulfillment)
    if 'capture_date' not in context:
        moment=datetime.fromisoformat(captured_at) if captured_at else datetime.now(ZoneInfo(context['schedule']['timezone']))
        context['capture_date']=moment.astimezone(ZoneInfo(context['schedule']['timezone'])).date().isoformat()
    return context


def task_key(item, fulfillment):
    return str(item['item_id'])+':'+fingerprint({'item': item_identity(item), 'context': context_key(fulfillment)})


def validate_attempts(attempts):
    if not isinstance(attempts, list): raise ValueError('Invalid attempts')
    for entry in attempts:
        validate_object(entry, fields={'outcome': str, 'attempt': int, 'max_attempts': int,
                                      'elapsed_ms': int, 'retryable': bool})
        if entry['outcome'] not in ('success', 'failure'): raise ValueError('Invalid outcome')
        if any(type(entry[k]) is not int or entry[k]<0 for k in ('attempt','max_attempts','elapsed_ms')):
            raise ValueError('Invalid attempt budget')


def validate_work(work, source_url, mode):
    validate_object(work, schema_version=SCHEMA, fields={'platform': str, 'restaurant_id': str,'source_url':str,
        'order_mode': str, 'entries': dict, 'selection': dict, 'batch_history': list, 'stages': list})
    if (work['platform']!='beyondmenu' or work['restaurant_id']!=restaurant_id(source_url) or
            restaurant_id(work['source_url'])!=restaurant_id(source_url) or work['order_mode']!=mode):
        raise ValueError('Checkpoint restaurant/mode mismatch')
    def selection(value):
        if not value: return
        validate_object(value, fields={'selected_keys': list, 'deferred_keys': list, 'batch_id': str})
        for name in ('selected_keys','deferred_keys'):
            keys=value[name]
            if any(not isinstance(k,str) for k in keys) or len(set(keys))!=len(keys):
                raise ValueError('Invalid detail selection keys')
        if not set(value['deferred_keys'])<=set(value['selected_keys']): raise ValueError('Invalid deferral')
    selection(work['selection'])
    for previous in work['batch_history']: selection(previous)
    for key, entry in work['entries'].items():
        if not isinstance(key,str): raise ValueError('Invalid detail key')
        validate_object(entry, fields={'item': dict, 'fulfillment': dict, 'status': str, 'attempts': list})
        validate_object(entry['item'],fields={'item_id':str,'name':str})
        if entry['fulfillment'].get('mode')!=mode:raise ValueError('Detail receipt mode mismatch')
        if key!=task_key(entry['item'],entry['fulfillment']): raise ValueError('Detail key/identity mismatch')
        if entry['status'] not in ('success','failed','capturing','interrupted','invalidated'):
            raise ValueError('Invalid detail status')
        if entry['status']=='success':validate_object(entry,fields={'receipt':dict})
        validate_attempts(entry['attempts'])
    for stage in work['stages']:
        validate_object(stage, fields={'phase':str,'run_id':str,'attempts':list})
        validate_attempts(stage['attempts'])
    return work


def read_main(output, source_url, mode):
    main=load_checkpoint(output)
    if main is None:return None
    try:
        validate_object(main,fields={'schema_version':int,'result':list,'source_url':str,'order_mode':str,'fulfillment':dict})
        if main['schema_version'] not in (4,5) or not main['result'] or main['order_mode']!=mode or restaurant_id(main['source_url'])!=restaurant_id(source_url):
            raise ValueError('Capture restaurant/mode/schema mismatch')
        if main.get('order_mode_verified') is not True:raise ValueError('Unverified prior capture')
        if main['fulfillment'].get('mode')!=mode:raise ValueError('Prior fulfillment mode mismatch')
        if main['fulfillment']['schedule']['kind']=='asap' and not main.get('captured_at') and not main['fulfillment'].get('capture_date'):
            raise ValueError('Prior ASAP capture has no date')
        context_key(dated_context(main['fulfillment'],captured_at=main.get('captured_at')))
        for item in main['result']:validate_object(item,fields={'item_id':str,'name':str})
    except (ValueError,KeyError,TypeError,FulfillmentError) as error:
        raise CheckpointError(output,'beyondmenu_capture_invalid',str(error)) from error
    return main


def read_work(output, source_url, mode):
    main=read_main(output,source_url,mode)
    path=checkpoint_path(output)
    work=load_checkpoint(path,schema_version=SCHEMA)
    if work is not None:
        try:return validate_work(work,source_url,mode)
        except (ValueError,KeyError,TypeError,FulfillmentError) as error:
            raise CheckpointError(path,'beyondmenu_checkpoint_invalid',str(error)) from error
    work={'schema_version':SCHEMA,'platform':'beyondmenu','restaurant_id':restaurant_id(source_url),
        'source_url':source_url,'order_mode':mode,'entries':{},'selection':{},'batch_history':[],'stages':[]}
    # Existing verified schema-4 results can seed the new queue. Every receipt
    # is still revalidated against raw deltas and the newly observed context.
    if main:
        context=dated_context(main['fulfillment'],captured_at=main.get('captured_at'))
        for item in main['result']:
            if item.get('options_captured') and isinstance(item.get('option_receipt'),dict):
                work['entries'][task_key(item,context)]={'item':item_identity(item),'fulfillment':context,
                    'status':'success','attempts':[],'receipt':item['option_receipt'],'imported_schema':main['schema_version']}
    return validate_work(work,source_url,mode)


def save_work(output,work):
    validate_work(work,work['source_url'],work['order_mode'])
    work['updated_at']=time.time()
    return atomic_json(checkpoint_path(output),work)


def read_requests(output):
    path=Path(str(output)+'.option-requests.json')
    value=load_checkpoint(path,fields={'method':str,'requests':list})
    if value is None:return []
    if value['method']!='beyondmenu_aspnet_item_and_size_v1' or any(not isinstance(r,dict) for r in value['requests']):
        raise CheckpointError(path,'beyondmenu_request_log_invalid')
    return value['requests']


def reusable(entry,item,fulfillment):
    """Reconstruct options from hashed raw replies; flags alone cannot succeed."""
    if entry.get('status')!='success' or task_key(entry['item'],entry['fulfillment'])!=task_key(item,fulfillment):return None
    try:
        from beyondmenu_options_api import normalize_item
        from beyondmenu_options import decode_delta,parse_details
        result=json.loads(read_artifact(entry['receipt']))
        json.dumps(result,allow_nan=False)
        validate_object(result,fields={'option_artifacts':list,'captured_at':(int,float)})
        detail_time(result)
        replies=result['option_artifacts'];states={}
        if not replies or replies[0].get('kind')!='item' or replies[0].get('size_id') is not None:return None
        for index,reply in enumerate(replies):
            if (reply.get('status')!='validated_state' or reply.get('http_status')!=200 or
                reply.get('item_id')!=item['item_id'] or reply.get('order_mode')!=fulfillment['mode'] or
                reply.get('fulfillment_fingerprint')!=fulfillment['fingerprint'] or
                restaurant_id(reply.get('response_url'))!=restaurant_id(fulfillment['state']['url'])):return None
            verify_context(reply.get('fulfillment_before'),fulfillment)
            verify_context(reply.get('fulfillment_after'),fulfillment)
            if index and (reply.get('kind')!='size' or not reply.get('size_id')):return None
            parsed=parse_details(decode_delta(read_artifact(reply['artifact']).decode()),item['item_id'],size_id=reply.get('size_id'))
            sid=parsed['selected_size_id']
            if sid in states:return None
            states[sid]=parsed
        rebuilt=normalize_item(item,states,replies,fulfillment,captured_at=result['captured_at'])
        if rebuilt!=result:return None
        return {**result,'option_receipt':entry['receipt']}
    except (OSError,ValueError,KeyError,TypeError,RuntimeError):
        return None


def json_artifact(reference):
    value=json.loads(read_artifact(reference))
    json.dumps(value,allow_nan=False)
    return validate_object(value)


def capture_time(value):
    moment=datetime.fromisoformat(value.replace('Z','+00:00'))
    if moment.tzinfo is None or moment.utcoffset().total_seconds()!=0:raise ValueError('Expected UTC capture time')
    return moment


def detail_time(result):
    values=[result['captured_at']]+[r['captured_at'] for r in result['option_artifacts']]
    if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or v<=0 for v in values):
        raise ValueError('Invalid detail capture time')
    if any(v>result['captured_at'] for v in values):raise ValueError('Invalid detail capture chronology')
    return min(values)


def seal_capture(document,output,run_id,*,started_at=None):
    """Bind the exact published body and time to an immutable run receipt."""
    document['capture_run']={'run_id':run_id,'captured_at':datetime.now(timezone.utc).isoformat(),
        'backend':'official-camoufox','proxy_verified':True}
    document['capture_run']['started_at']=started_at or document['capture_run']['captured_at']
    document['runtime_receipt']=archive(output,'runtime','run-'+run_id,{'schema_version':1,
        'capture_run':document['capture_run'],'source_url':document['source_url'],
        'order_mode':document['order_mode'],'capture_sha256':fingerprint(document)})


def validate_inventory(document,source_url,mode):
    fulfillment=dated_context(document['fulfillment'],captured_at=document.get('captured_at'))
    if fulfillment['mode']!=mode or restaurant_id(document['source_url'])!=restaurant_id(source_url):
        raise ValueError('Inventory source/mode mismatch')
    return _replay_inventory(document,source_url,fulfillment),fulfillment


def validate_unavailable_inventory(document,source_url,run_id):
    """Replay a menu with an explicit notice, never grant pickup verification."""
    notice = document.get('ordering_notice')
    if (not isinstance(notice,str) or not notice.strip() or document.get('source_url')!=source_url
            or document.get('order_mode')!='catalog_only' or document.get('order_mode_verified') is not False
            or document.get('fulfillment') is not None or document.get('options_captured') is not False
            or document.get('complete') is not False or document.get('catalog_complete') is not True
            or document.get('capture_run',{}).get('run_id')!=run_id or not _validate_runtime(document)):
        raise ValueError('Invalid unavailable BeyondMenu receipt')
    return _replay_inventory(document,source_url,None)


def _replay_inventory(document,source_url,fulfillment):
    from beyondmenu_catalog import parse_catalog,validate_rendered
    from beyondmenu_discovery import METHOD
    proof=json_artifact(document['completion']['artifact'])
    validate_object(proof,schema_version=1,fields={'policy':dict,'traversal':dict,'observations':list})
    if (proof.get('method')!=METHOD or proof.get('schema_version')!=1 or proof['source_url']!=document['source_url'] or
        proof['source_artifact']!=document['raw_artifact']):
        raise ValueError('Inventory proof identity/context mismatch')
    if fulfillment is None:
        if proof['fulfillment'] is not None:
            raise ValueError('Unexpected order settings in unavailable menu')
    elif context_key(dated_context(proof['fulfillment'],captured_at=document.get('captured_at')))!=context_key(fulfillment):
        raise ValueError('Inventory proof identity/context mismatch')
    if 'observation' in document or 'observation' in proof:
        validate_object(document.get('observation'),fields={'history_path':str,'observation_id':str,'inventory_id':str})
        if document['observation']!=proof.get('observation'):raise ValueError('Inventory observation binding mismatch')
    metadata=json_artifact(proof['document_artifact'])
    if metadata.get('status')!=200 or 'text/html' not in metadata.get('content_type',''):
        raise ValueError('Invalid inventory response')
    if fulfillment is not None:
        verify_context(metadata.get('fulfillment_before'),fulfillment)
        verify_context(metadata.get('fulfillment_after'),fulfillment)
    catalog=parse_catalog(read_artifact(proof['source_artifact']).decode(),metadata['response_url'],source_url,
                          observed_at=metadata.get('rating_observed_at'), include_ratings='rating_observed_at' in metadata)
    if fulfillment is not None:
        verify_context(catalog['fulfillment_state'],fulfillment,source=True)
    trace=proof['traversal'];observations=proof['observations'];policy=proof['policy']
    minimum,maximum=policy.get('min_observations'),policy.get('max_observations')
    if (trace.get('stop_reason')!='inventory_stable' or trace.get('ready') is not True or
        type(trace.get('frames')) is not int or trace['frames']!=len(observations) or
        type(minimum) is not int or type(maximum) is not int or not 3<=minimum<=maximum<=61 or
        not minimum<=len(observations)<=maximum or
        len(observations)<3 or type(policy.get('stable_frames')) is not int or policy['stable_frames']<2 or
        trace.get('stable_frames',0)<policy['stable_frames'] or len(observations)<=policy['stable_frames']):
        raise ValueError('Inventory lacks stable complete observations')
    expected=None
    for index,observation in enumerate(observations[-(policy['stable_frames']+1):],len(observations)-policy['stable_frames']):
        if observation.get('status')!='validated' or observation.get('number')!=index:
            raise ValueError('Invalid stable observation')
        snapshot=json_artifact(observation['artifact'])
        state=snapshot.get('fulfillment_state') or {}
        if fulfillment is not None:
            verify_context(state,fulfillment)
        elif state.get('ordering_notice')!=document['ordering_notice'] or state.get('url')!=snapshot['restaurant']['url']:
            raise ValueError('Missing or changed BeyondMenu ordering notice')
        rebuilt=validate_rendered(catalog,snapshot,source_url)
        if expected is not None and expected!=rebuilt:raise ValueError('Stable inventory observations disagree')
        expected=rebuilt
    if proof['inventory']!=expected['inventory'] or trace.get('current_item_count')!=expected['inventory']['item_occurrence_count']:
        raise ValueError('Inventory proof counts differ')
    for key in ('restaurant','sections','inventory'):
        if document[key]!=expected[key]:raise ValueError('Capture differs from inventory: '+key)
    if len(document['result'])!=len(expected['result']):raise ValueError('Capture item count differs')
    for actual,base in zip(document['result'],expected['result']):
        if any(actual.get(k)!=v for k,v in base.items()):raise ValueError('Capture item differs from source')
    return expected


def _validate_runtime(document):
    runtime=document.get('runtime_receipt')
    if runtime:
        body=json_artifact(runtime)
        validate_object(body,schema_version=1)
        expected_body={'schema_version':1,'capture_run':document['capture_run'],'source_url':document['source_url'],
            'order_mode':document['order_mode'],'capture_sha256':fingerprint({k:v for k,v in document.items() if k!='runtime_receipt'})}
        if body!=expected_body:raise ValueError('Runtime receipt differs from capture')
        run=document['capture_run'];validate_object(run,fields={'run_id':str,'captured_at':str})
        if not run['run_id'] or run.get('backend')!='official-camoufox' or run.get('proxy_verified') is not True:
            raise ValueError('Invalid runtime identity')
        capture_time(run['captured_at'])
        if 'started_at' in run and capture_time(run['started_at'])>capture_time(run['captured_at']):
            raise ValueError('Invalid capture chronology')
    return runtime


def validate_capture(document,source_url,mode,*,allow_invalid_options=False):
    expected,fulfillment=validate_inventory(document,source_url,mode)
    runtime=_validate_runtime(document)
    if (document.get('order_mode')!=mode or document.get('order_mode_verified') is not True or
        document.get('capture_backend')!='official-camoufox' or document.get('proxy_verified') is not True or
        fulfillment.get('server_document_verified') is not True):raise ValueError('Missing verified runtime context')
    if document['completion'].get('scope')!='served_document':raise ValueError('Unsupported completion scope')
    from beyondmenu_fulfillment import html_state
    final=fulfillment['final_context']
    state=html_state(read_artifact(final['source_artifact']).decode(),document['final_url'])
    verify_context(state,fulfillment,source=True)
    if state!=final['state']:raise ValueError('Final server context differs')
    if document.get('observation'):
        from beyondmenu_catalog import parse_catalog
        from beyondmenu_observation_history import source_matches
        final_catalog=parse_catalog(read_artifact(final['source_artifact']).decode(),document['final_url'],source_url)
        if not source_matches(final_catalog,expected):raise ValueError('Final server catalog differs')
    successful={};invalid=[]
    for item in document['result']:
        if item.get('options_captured') is True:
            entry={'status':'success','item':item_identity(item),'fulfillment':fulfillment,'receipt':item.get('option_receipt')}
            result=reusable(entry,item,fulfillment)
            if result is None or any(item.get(k)!=v for k,v in result.items()):
                invalid.append(item['item_id']);continue
            previous=successful.setdefault(item['item_id'],result)
            if previous!=result:raise ValueError('Conflicting repeated option receipt')
    all_done=len(successful)==expected['inventory']['item_count']
    # Explicit conjunctions avoid letting truthy metadata stand in for receipts.
    flags_valid=(document.get('options_complete') is all_done and document.get('complete') is all_done and
        document['completion'].get('options_complete') is all_done and
        document['completion'].get('inventory_complete') is True and document['completion'].get('fulfillment_complete') is True)
    flags_valid=flags_valid and document.get('options_captured') is bool(successful)
    if successful:flags_valid=flags_valid and document.get('options_scope')=='returned_groups_for_all_listed_sizes'
    if not allow_invalid_options and (invalid or not flags_valid):raise ValueError('Invalid option receipts/completion flags')
    return {'inventory':expected,'fulfillment':fulfillment,'items':successful,'runtime_verified':bool(runtime),
            'all_done':all_done and flags_valid and not invalid,'invalid_item_ids':invalid}
