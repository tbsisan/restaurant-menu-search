#!/usr/bin/env python3
"""Capture the active SkyTab/Shift4 pickup menu and recursive item-option APIs.

A complete configured proxy and official Camoufox REST are mandatory, including
catalog-only/limited-detail runs. Fleet registration is a separate integration.
"""
import argparse
import copy
from datetime import datetime,timezone
import math
from pathlib import Path
from zoneinfo import ZoneInfo
import sys
import time
import uuid
from urllib.parse import urlsplit

import requests
from camoufox_rest_client import CamoufoxRestClient,ProxyVerificationError
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing,run_capture
from menu_capture_storage import CheckpointError,CaptureLockedError,atomic_json,atomic_write,capture_lock
from skytab_detail_queue import validate_sampling,select_batch,progress as queue_progress,stop_reason
from scrape_network_policy import require_capture_proxy
from skytab_api import SkyTabAPI,RequestError,artifact
from skytab_browser_interactions import prepare_pickup,StorefrontError,STATE_JS
from skytab_capture_storage import (capture_context,read_work,reusable,save_work,
                                   seal,task_key,validate_capture,document)
from skytab_data import SkyTabError,parse_options,store_id,ref,verify_context
from skytab_coverage import (SCOPE,activate_selection,retain_selection,read_coverage,coverage_path,context_key,
    remember_capture,build_coverage,publish_coverage,record_failure)
from menu_capture_storage import load_checkpoint
import skytab_observation_history as observations

# Conservative shared structured-request convention, not measured SkyTab tuning.
REQUEST_DELAY=(4.,7.)
RETRY_DELAY=(4.,7.)
MAX_ATTEMPTS=2


def classify(error,phase=None):
    result={'outcome':'failure','retryable':False,'recovery_required':False,'error_type':type(error).__name__}
    if isinstance(error,RequestError):
        status=error.status
        result.update(kind='browser_rate_limited' if status==429 else 'browser_access_denied' if status in (401,403) else 'browser_transport_error',http_status=status)
        if status in (404,410):result['kind']='source_request_unavailable'
        result['retryable']=status is None or isinstance(status,int) and 500<=status<600
        if error.reference:result['artifact']=error.reference
        if error.retry_after:result['retry_after']=error.retry_after
    elif isinstance(error,requests.RequestException):
        status=error.response.status_code if error.response is not None else None
        result.update(kind='browser_transport_error',http_status=status,
                      retryable=isinstance(error,(requests.ConnectionError,requests.Timeout)) or isinstance(status,int) and 500<=status<600)
        if status==429:result.update(kind='browser_rate_limited',retryable=False)
    elif isinstance(error,ProxyVerificationError):result['kind']='proxy_verification_error'
    elif isinstance(error,InteractionError):result.update(kind='fulfillment_unverified',reason=str(error)[:400])
    elif isinstance(error,SkyTabError):
        if str(error)=='browser_proxy_egress_unverified':
            result.update(kind='proxy_verification_error',reason=str(error))
        elif str(error) in ('pickup_timezone_changed','active_menu_changed','pickup_context_unverified',
                'fulfillment_context_changed','scheduled_pickup_unverified','native_pickup_slot_mismatch',
                'committed_pickup_slot_changed','invalid_pickup_timestamp','active_menu_unverified'):
            result.update(kind='fulfillment_unverified',reason=str(error))
        else:
            result.update(kind=source_error_kind(error),reason=str(error))
        if error.reference:result['artifact']=error.reference
    elif isinstance(error,(CheckpointError,CaptureLockedError,OSError)):result['kind']='local_storage_error'
    elif isinstance(error,KeyboardInterrupt):result['kind']='interrupted'
    else:result['kind']='worker_error'
    if getattr(error,'reference',None):result['artifact']=error.reference
    if phase is not None:result['phase']=phase
    if phase=='fulfillment':result.update(retryable=False,recovery_required=False)
    return result


def source_error_kind(error):
    return 'route_configuration_error' if str(error).startswith('proxy_configuration') else 'backend_unavailable' if str(error)=='official_backend_unavailable' else 'source_unavailable' if str(error)=='source_ordering_unavailable' else 'unsupported_menu_structure' if str(error).startswith('unsupported_') else 'data_rejected'


def pickup_path(path):
    path=Path(path)
    if path.parent.name=='delivery':raise ValueError('SkyTab output belongs to delivery; only pickup is supported')
    return path if path.parent.name=='pickup' else path.parent/'pickup'/path.name


def scrape(args,client=None):
    if args.order_mode!='pickup':raise SkyTabError('unsupported_order_mode')
    ident=store_id(args.url);output=pickup_path(args.output);run_id=getattr(args,'run_id',None) or uuid.uuid4().hex
    mean,count,seed=(getattr(args,k,None) for k in ('mean_per_category','per_category','sample_seed'))
    validate_sampling(mean,count,seed)
    max_attempts=getattr(args,'max_request_attempts',MAX_ATTEMPTS)
    if type(max_attempts) is not int or max_attempts<1:raise ValueError('Request attempts must be a positive integer')
    if type(args.detail_limit) is not int or args.detail_limit<0:raise ValueError('Detail limit must be nonnegative')
    if not math.isfinite(args.max_age_hours) or args.max_age_hours<=0:raise ValueError('Receipt age must be finite and positive')
    if args.no_options and (args.item_id or args.detail_limit or mean is not None or count is not None):raise ValueError('Catalog-only mode cannot select detail work')
    for value in args.item_id:ref(value,'item_id')
    ZoneInfo(args.timezone)
    if not math.isfinite(args.latitude) or not -90<=args.latitude<=90 or not math.isfinite(args.longitude) or not -180<=args.longitude<=180:raise ValueError('Invalid geolocation')
    pacing=Pacing({'request':args.request_delay,'retry':args.retry_delay});pacing.draw('request');pacing.draw('retry')
    started=datetime.now(timezone.utc).isoformat();report_path=Path(str(output)+'.attempts.json')
    tab=None;work=None;coverage=None;publish_progress=None;active=[None];current_key=None
    with capture_lock(str(output)+'.lock'):
        previous_report=load_checkpoint(report_path)
        report={'schema_version':1,'platform':'skytab','run_id':run_id,'source_url':args.url,'order_mode':'pickup',
            'status':'running','started_at':started,'progress':None}
        atomic_json(report_path,report)
        def save_state():
            retain_selection(work);save_work(output,work)
            atomic_json(report_path,report)
        def stage(phase,operation,*,label=None,attempts=1,recover=None):
            record={'run_id':run_id,'phase':phase,'label':label or phase,'attempts':[],'status':'running'}
            work['stages'].append(record);work['current_phase']=phase
            report.update(current_phase=phase,current_request=label)
            save_state()
            history=copy.deepcopy(active[0]['attempts']) if active[0] else []
            def attempt():
                try:return {'value':operation(),'diagnostic':{'outcome':'success','retryable':False}}
                except (RequestError,requests.RequestException,ProxyVerificationError,SkyTabError,InteractionError) as error:
                    diagnostic=classify(error,phase)
                    diagnostic['recovery_required']=recover is not None and diagnostic['retryable']
                    return {'error':error,'diagnostic':diagnostic}
            def checkpoint(packet,diagnostics):
                record['attempts']=diagnostics
                if phase=='request' and 'value' in packet:record['artifact']=packet['value'][1]
                record['status']='success' if 'value' in packet else 'retrying' if diagnostics[-1]['retry_planned'] else 'failed'
                if active[0] is not None:
                    active[0]['attempts']=history+[{**a,'run_id':run_id,'phase':'get','request':label} for a in diagnostics]
                report['last_attempt']=copy.deepcopy(diagnostics[-1])
                if publish_progress is not None:publish_progress()
                else:save_state()
            try:
                result=run_capture(attempt,lambda p:p['diagnostic'],checkpoint,max_attempts=attempts,pacing=pacing,recover=recover)
                record['stop_reason']=result.stop_reason
                if 'error' in result.value:raise result.value['error']
                return result.value['value']
            except BaseException as error:
                record.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',diagnostic=classify(error,phase))
                save_state();raise
        try:
            coverage=read_coverage(output,ident)
            work=read_work(output,ident,archives=coverage['captures'],max_age_hours=args.max_age_hours)
            if work.get('progress') is not None:work['last_progress']=work.pop('progress')
            if work.get('diagnostic') is not None:work['last_failure']={'run_id':work.get('run_id'),'diagnostic':work.pop('diagnostic')}
            work.update(status='opening',run_id=run_id,attempt_started_at=started,current_phase='preflight');save_state()
            prior=load_checkpoint(output)
            if prior is not None:
                remember_capture(coverage,output,prior);atomic_json(coverage_path(output),coverage)
            observations.prepare_history(output,args.url,work,coverage,previous_report)
            def observer(label):
                record=observations.observer(output,args.url,args.timezone,run_id=run_id,label=label)
                def committed(*values):
                    pointer=record(*values)
                    work.update(observation=pointer,observation_run_id=run_id)
                    report['observation']=pointer
                    save_state()
                    return pointer
                return committed
            if client is None:
                try:client=CamoufoxRestClient(args.server,args.user or 'skytab-capture-'+uuid.uuid4().hex)
                except ValueError:raise SkyTabError('proxy_configuration_invalid') from None
            try:require_capture_proxy(client.proxy,'SkyTab menu capture')
            except RuntimeError:raise SkyTabError('proxy_configuration_required_home_direct_disabled') from None
            def backend():
                if not client.health():raise SkyTabError('official_backend_unavailable')
            stage('backend',backend)
            entry_url='https://'+urlsplit(args.url).hostname+'/'+ident
            tab=stage('open',lambda:client.open_tab(entry_url,args.latitude,args.longitude,args.timezone))
            if client.route_verified is not True:raise SkyTabError('browser_proxy_egress_unverified')
            def prepare():
                try:return prepare_pickup(client,tab,ident,timezone_id=args.timezone)
                except StorefrontError as error:
                    error.reference=artifact(output,'rejected-storefront',{'reason':str(error),'captured_at':time.time(),'state':error.state})
                    raise
                except (InteractionError,SkyTabError) as error:
                    # A passive failure snapshot identifies blank/unmounted UI
                    # without replaying input or losing the original error.
                    state=None;read_error=None
                    try:state=client.evaluate(tab,STATE_JS)
                    except Exception as failed:read_error=type(failed).__name__
                    error.reference=artifact(output,'rejected-fulfillment',{'reason':str(error)[:400],
                        'captured_at':time.time(),'state':state,'state_read_error':read_error})
                    raise
            fulfillment=stage('fulfillment',prepare)
            api=SkyTabAPI(client,tab,ident,output,pacing=pacing,expected_context=fulfillment['signature'],timezone_id=args.timezone)
            def recover_read(diagnostic):
                state=api.context()
                verify_context(state,ident,api.menu_id,api.bound_context)
                if state.get('timezone')!=args.timezone:raise SkyTabError('pickup_timezone_changed')
                return True
            api.request=lambda label,url:stage('request',lambda:api.get(label,url),label=label,attempts=max_attempts,recover=recover_read)
            catalog,initial=api.catalog(on_observation=observer('initial'));context=capture_context(ident,api.menu_id,args.timezone,fulfillment['signature'])
            activate_selection(work,context)
            work.update(current_inventory=initial,inventory_run_id=run_id,inventory_started_at=started,status='capturing')
            tasks={task_key(i,context):i for i in catalog['result']};results={}
            for key,item in tasks.items():
                entry=work['entries'].get(key);value=reusable(entry,item,context,max_age_hours=args.max_age_hours)
                if value is not None:results[key]=value
                elif entry and entry['status']=='success':entry.update(status='invalidated',reuse_rejected='receipt_missing_changed_invalid_or_stale')
            initial_successful=set(results)
            work['run_baseline_receipts']={k:v['option_receipt']['sha256'] for k,v in results.items()}
            plan=select_batch(work,tasks,catalog['sections'],results,requested=args.item_id,mean=mean,count=count,seed=seed,
                context_key=context_key(context),inventory_reference=initial,select=not args.no_options)
            pending=plan['pending_keys'][:args.detail_limit] if args.detail_limit else plan['pending_keys']
            run_selected=[] if args.no_options else pending
            def progress():
                value=queue_progress(work,tasks,results,run_id=run_id,initial_successful=initial_successful,
                    run_selected=run_selected,current_key=current_key)
                work['progress']=value;report['progress']=copy.deepcopy(value);save_state()
            publish_progress=progress
            progress()  # Selection/actual policy is durable before a detail GET.
            for key in run_selected:
                current_key=key;item=tasks[key]
                entry=work['entries'].setdefault(key,{'item_id':item['item_id'],'status':'capturing','attempts':[]})
                entry['status']='capturing';active[0]=entry;progress();response=None
                try:
                    payload,response=api.options(item)
                    work['current_phase']='normalize';report['current_phase']='normalize';save_state()
                    normalized=parse_options(payload,item)
                    receipt=artifact(output,'option-receipt',{'schema_version':1,'context':context,'response':response,
                        'captured_at':document(response)['captured_at'],'normalized':normalized})
                    if entry.get('receipt'):entry.setdefault('prior_receipts',[]).append(entry['receipt'])
                    entry.update(status='success',receipt=receipt)
                    result=reusable(entry,item,context,max_age_hours=args.max_age_hours)
                    if result is None:raise SkyTabError('new_detail_receipt_did_not_validate')
                    results[key]=result
                except BaseException as error:
                    if isinstance(error,SkyTabError) and response is not None and error.reference is None:error.reference=response
                    entry['status']='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed'
                    if response is not None:
                        entry['attempts'].append({**classify(error),'run_id':run_id,'phase':'normalize'})
                    progress();raise
                finally:active[0]=None;current_key=None
                progress()
            final_catalog,final=api.catalog(on_observation=observer('final'))
            if final_catalog!=catalog:raise SkyTabError('inventory_changed_during_capture')
            fulfillment.update(catalog_context_verified=True)
            result=copy.deepcopy(catalog)
            for item in result['result']:
                key=task_key(item,context)
                item.update(copy.deepcopy(results[key]) if key in results else {'options_captured':False,'option_capture_status':'pending'})
                item.update(order_mode='pickup',order_mode_verified=True)
            menu_complete=len(results)==len(tasks)
            menu_coverage=build_coverage(coverage,catalog,context,run_id,menu_complete,max_age_hours=args.max_age_hours)
            complete=menu_coverage['complete'];progress()
            reason=stop_reason(work['progress'],complete=complete,menu_complete=menu_complete,no_options=args.no_options)
            result.update(schema_version=2,platform='skytab',source_url=fulfillment['state']['url'],requested_url=args.url,
                order_mode='pickup',order_mode_verified=True,fulfillment=fulfillment,context=context,
                catalog_complete=True,options_complete=menu_complete,menu_complete=menu_complete,complete=complete,menu_coverage=menu_coverage,
                detail_progress=copy.deepcopy(work['progress']),
                options_scope='returned_recursive_modifier_tree',completion={'scope':SCOPE,'menu_scope':'active_menu_returned_recursive_modifier_trees',
                    'initial_inventory':initial,'final_inventory':final,
                    'initial_observation':document(initial)['observation'],'final_observation':document(final)['observation']},
                capture_run={'run_id':run_id,'started_at':started,'finished_at':datetime.now(timezone.utc).isoformat(),
                             'backend':'official-camoufox','proxy_verified':True})
            if work['selection']:result['detail_batch']=copy.deepcopy(work['selection'])
            seal(result,output);validate_capture(result,max_age_hours=args.max_age_hours)
            work['current_phase']='validated';report.update(current_phase='validated',current_request=None)
            atomic_json(output,result);work['status']='complete' if complete else 'partial';progress()
            capture_reference=remember_capture(coverage,output,result)
            report.update(capture=capture_reference,context=copy.deepcopy(context),status='success',complete=complete,menu_complete=menu_complete,successful_items=len(results),inventory_items=len(tasks),
                stop_reason=reason,profile_health_effect='neutral' if reason in ('sample_empty','selection_empty') else 'none',
                finished_at=result['capture_run']['finished_at'])
            atomic_json(report_path,report);publish_coverage(coverage,output,result,report)
            return result
        except BaseException as error:
            if work is not None:
                work['status']='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed'
                work['diagnostic']=classify(error,work.get('current_phase'))
                if publish_progress is not None:publish_progress()
                else:save_work(output,work)
            report.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',
                diagnostic=classify(error,work.get('current_phase') if work else 'preflight'),finished_at=datetime.now(timezone.utc).isoformat())
            atomic_json(report_path,report)
            if coverage is not None:record_failure(coverage,output,report)
            raise
        finally:
            try:
                if tab is not None:
                    if client.route_verified:
                        try:
                            artifact(output,'final-page',{'url':client.evaluate(tab,'location.href'),'text':client.evaluate(tab,'document.body.innerText')})
                            atomic_write(output.parent/(output.stem+'-raw')/'final-page.png',client.screenshot(tab))
                            atomic_write(output.parent/(output.stem+'-raw')/'final-page.html',client.evaluate(tab,'document.documentElement.outerHTML').encode())
                        except Exception as error:
                            report['page_evidence_error_type']=type(error).__name__;atomic_json(report_path,report)
                    client.close_tab(tab)
                if client is not None and args.user is None:client.close_session()
            except BaseException as error:
                # Publication precedes owned browser cleanup. A cleanup failure
                # must revoke current acceptance while retaining captured facts.
                diagnostic=classify(error,'cleanup')
                report.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',
                    diagnostic=diagnostic,finished_at=datetime.now(timezone.utc).isoformat())
                if work is not None:
                    work.update(status=report['status'],diagnostic=diagnostic)
                    save_work(output,work)
                atomic_json(report_path,report)
                if coverage is not None:record_failure(coverage,output,report)
                raise



def parser():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('url');p.add_argument('output',type=Path)
    p.add_argument('--server',default='http://127.0.0.1:9377');p.add_argument('--user')
    p.add_argument('--order-mode',choices=['pickup'],default='pickup',help='verified pickup; ASAP or a verified available scheduled slot')
    p.add_argument('--latitude',type=float,default=42.214);p.add_argument('--longitude',type=float,default=-83.1494)
    p.add_argument('--timezone',default='America/Detroit');p.add_argument('--run-id')
    p.add_argument('--no-options',action='store_true');p.add_argument('--item-id',action='append',default=[])
    p.add_argument('--detail-limit',type=int,default=0,help='0 captures all pending item trees; full catalog always needs a proxy')
    sampling=p.add_mutually_exclusive_group()
    sampling.add_argument('--mean-per-category',type=float,help='Poisson mean for a new batch; zero draws are valid')
    sampling.add_argument('--per-category',type=int,help='Fixed draw per eligible category, capped by remaining candidates')
    p.add_argument('--sample-seed',type=int,help='Reproducible new-batch seed; omitted seeds are generated and saved')
    p.add_argument('--max-request-attempts',type=int,default=MAX_ATTEMPTS,help='Bounded safe GET attempts; opening/settings input are never replayed')
    p.add_argument('--max-age-hours',type=float,default=24)
    p.add_argument('--request-delay',nargs=2,type=float,default=REQUEST_DELAY,metavar=('MIN','MAX'))
    p.add_argument('--retry-delay',nargs=2,type=float,default=RETRY_DELAY,metavar=('MIN','MAX'))
    return p


def main():
    args=parser().parse_args()
    try:
        result=scrape(args);print({'output':str(pickup_path(args.output)),'items':result['inventory']['item_count'],
            'options_captured':sum(i['options_captured'] for i in result['result']),'menu_complete':result['menu_complete'],
            'complete':result['complete'],'schedule_kind':result['context']['schedule_kind'],
            'scheduled_for':result['context'].get('scheduled_for'),'coverage':str(coverage_path(pickup_path(args.output))),
            'new_details':result['detail_progress']['new_successful'],'reused_details':result['detail_progress']['reused_successful'],
            'batch_pending':result['detail_progress']['active_batch_pending']});return 0
    except KeyboardInterrupt:return 130
    except (SkyTabError,InteractionError,ProxyVerificationError,RequestError,requests.RequestException,
            CheckpointError,CaptureLockedError,OSError,ValueError,RuntimeError) as error:
        diagnostic=classify(error);print(diagnostic,file=sys.stderr);return 3 if diagnostic['kind']=='local_storage_error' else 2


if __name__=='__main__':raise SystemExit(main())
