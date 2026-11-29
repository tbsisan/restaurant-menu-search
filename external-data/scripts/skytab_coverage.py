"""Context-scoped selections, immutable captures and advertised-menu coverage.

Coverage never enumerates unobserved menus or treats an inactive menu as empty.
The index is a projection over hash-bound capture receipts; flags are replayed.
"""
import copy
from pathlib import Path

from menu_capture_storage import CheckpointError,load_checkpoint,atomic_json,validate_object
from skytab_api import artifact
from skytab_capture_storage import digest,document,validate_capture
from skytab_data import SkyTabError,store_id

SCOPE='advertised_menus_in_selected_pickup_context'


def coverage_path(output):return Path(str(output)+'.coverage.json')
def context_key(context):return digest(context)
def fulfillment_key(context):return digest({k:v for k,v in context.items() if k!='menu_id'})


def activate_selection(work,context):
    """Retain each context's pending batch, including legacy checkpoint selection."""
    saved=work.setdefault('context_selections',{})
    if not isinstance(saved,dict):raise CheckpointError('checkpoint','skytab_context_selections_invalid')
    for selection in saved.values():
        try:validate_object(selection,fields={'batch_id':str,'selected_keys':list,'deferred_keys':list})
        except ValueError as error:raise CheckpointError('checkpoint','skytab_context_selections_invalid',str(error)) from error
    old=work.get('context')
    if old and work.get('selection'):saved[context_key(old)]=copy.deepcopy(work['selection'])
    work['selection']=copy.deepcopy(saved.get(context_key(context),{}))
    work['context']=context


def retain_selection(work):
    if work.get('selection'):work.setdefault('context_selections',{})[context_key(work['context'])]=copy.deepcopy(work['selection'])


def read_coverage(output,ident):
    path=coverage_path(output)
    value=load_checkpoint(path,schema_version=1)
    if value is None:return {'schema_version':1,'platform':'skytab','store_id':ident,'order_mode':'pickup','captures':[],
        'completion_scope':SCOPE,'restaurant_complete':False,'menus':[]}
    try:
        validate_object(value,fields={'platform':str,'store_id':str,'captures':list})
        if value['platform']!='skytab' or value['store_id']!=ident or value.get('order_mode','pickup')!='pickup':raise ValueError('coverage identity differs')
        for record in value['captures']:
            validate_object(record,fields={'capture':dict,'context':dict,'menu_id':str,'capture_run_id':str})
            if record['context']['store_id']!=ident or record['context']['menu_id']!=record['menu_id']:raise ValueError('coverage scope differs')
    except (ValueError,KeyError,TypeError) as error:raise CheckpointError(path,'skytab_coverage_invalid',str(error)) from error
    value.setdefault('order_mode','pickup')
    return value


def remember_capture(index,output,main):
    """Archive a prior/current publication without deleting or rewriting receipts."""
    if store_id(main['source_url'])!=index['store_id']:raise SkyTabError('coverage_store_changed')
    for row in main.get('menu_coverage',{}).get('menus',[]):
        context=row.get('capture_context')
        if row.get('capture') and context and not any(r['capture']==row['capture'] for r in index['captures']):
            if context.get('store_id')!=index['store_id'] or context.get('menu_id')!=row['menu_id']:raise SkyTabError('coverage_store_changed')
            index['captures'].append({'capture':row['capture'],'context':context,'menu_id':row['menu_id'],'capture_run_id':row['capture_run_id']})
    identity=digest(main)
    existing=next((r for r in index['captures'] if r.get('body_sha256')==identity),None)
    if existing:return existing['capture']
    reference=artifact(output,'capture-snapshot',main)
    index['captures'].append({'capture':reference,'body_sha256':identity,'context':copy.deepcopy(main['context']),
        'menu_id':main['active_menu']['menu_id'],'capture_run_id':main['capture_run']['run_id']})
    return reference


def build_coverage(index,catalog,context,run_id,menu_complete,*,max_age_hours):
    rows=[];active=catalog['active_menu']['menu_id'];group=fulfillment_key(context)
    for menu in catalog['known_menus']:
        row={'menu_id':menu['menu_id'],'name':menu['name'],'status':'pending','reason':'not_selected_in_verified_context',
             'capture':None,'capture_run_id':None,'capture_context':None}
        if menu['menu_id']==active:
            row.update(status='complete' if menu_complete else 'partial',reason=None,capture_run_id=run_id)
        else:
            records=[r for r in index['captures'] if r['menu_id']==menu['menu_id'] and fulfillment_key(r['context'])==group]
            if records:
                record=records[-1];row.update(capture=record['capture'],capture_run_id=record['capture_run_id'],capture_context=record['context'])
                try:
                    saved=document(record['capture'])
                    if saved['context']!=record['context'] or saved['active_menu']['menu_id']!=menu['menu_id'] or saved['capture_run']['run_id']!=record['capture_run_id']:
                        raise SkyTabError('coverage_receipt_identity_changed')
                    # The child's aggregate claim is irrelevant. Rebuild its
                    # active menu only, avoiding recursive coverage chains.
                    result=validate_capture(saved,max_age_hours=max_age_hours,_menu_only=True)
                    from skytab_observation_history import current_capture
                    if not current_capture(saved,history=index.get('observation_history')):raise SkyTabError('menu_observation_not_current')
                    row.update(status='complete' if result['menu_complete'] else 'partial',reason=None)
                except (OSError,ValueError,KeyError,TypeError,SkyTabError) as error:
                    row.update(status='stale_or_damaged',reason=type(error).__name__)
        rows.append(row)
    return {'scope':SCOPE,'context':{k:v for k,v in context.items() if k!='menu_id'},
        'menus':rows,'complete':bool(rows) and all(r['status']=='complete' for r in rows),
        'unadvertised_menus':'unknown','availability_scope':'observed_store_schedules_and_verified_selected_context'}


def validate_coverage(main,menu_complete,*,max_age_hours):
    supplied=main.get('menu_coverage')
    if not isinstance(supplied,dict) or not isinstance(supplied.get('menus'),list):raise SkyTabError('invalid_menu_coverage')
    records=[]
    try:
        for row in supplied['menus']:
            if row.get('capture') is not None:
                records.append({'capture':row['capture'],'context':row['capture_context'],'menu_id':row['menu_id'],'capture_run_id':row['capture_run_id']})
        expected=build_coverage({'captures':records,'observation_history':main['completion'].get('final_observation',{}).get('history_path')},
            main,main['context'],main['capture_run']['run_id'],menu_complete,max_age_hours=max_age_hours)
        if supplied!=expected:raise SkyTabError('invalid_menu_coverage')
    except (OSError,ValueError,KeyError,TypeError) as error:raise SkyTabError('invalid_menu_coverage') from error
    return expected


def publish_coverage(index,output,main,report):
    reference=remember_capture(index,output,main)
    coverage=copy.deepcopy(main['menu_coverage'])
    for row in coverage['menus']:
        if row['menu_id']==main['active_menu']['menu_id']:row.update(capture=reference,capture_context=main['context'])
    index.update(selected_context=main['context'],menus=coverage['menus'],restaurant_complete=coverage['complete'],
        current_capture=reference,last_attempt=copy.deepcopy(report),availability='verified_pickup',unadvertised_menus='unknown',
        coverage_status='complete' if coverage['complete'] else 'partial',coverage_as_of=main['capture_run']['finished_at'])
    atomic_json(coverage_path(output),index)


def record_failure(index,output,report):
    if index.get('coverage_status') in ('complete','partial'):
        index['last_successful_coverage']={k:copy.deepcopy(index[k]) for k in ('selected_context','menus','restaurant_complete','current_capture')}
    index['last_attempt']=copy.deepcopy(report)
    index['availability']='ordering_unavailable' if report.get('diagnostic',{}).get('kind')=='source_unavailable' else 'capture_failed_or_interrupted'
    index.update(restaurant_complete=False,coverage_status='unverified_for_latest_attempt')
    # Historical receipts remain intact; a failed attempt cannot inherit success.
    atomic_json(coverage_path(output),index)
