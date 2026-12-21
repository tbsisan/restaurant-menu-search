#!/usr/bin/env python3
"""Context-verified Square catalog pagination and resumable availability batches."""
from copy import deepcopy
from datetime import datetime
import argparse
import os
from pathlib import Path
import re
import signal
import uuid

import requests

from camoufox_rest_client import CamoufoxRestClient,ProxyVerificationError
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing,run_capture
from menu_capture_storage import atomic_json,atomic_write,capture_lock,CheckpointError,CaptureLockedError
from scrape_network_policy import require_capture_proxy
from square_contract import SquareContractError,canonical_url,native_id,require_supported,bulk_task
from square_browser import SquareBrowser,SquareBrowserError,SquareRequestError
from square_data import CURRENT_PARSER_REVISION,parse_categories,parse_products,parse_item_availability,assemble_catalog
from square_capture_storage import (artifact,now,load_work,validate_setup,validate_packet,
                                    descriptor,validate_capture,parse_catalog_unit,validate_bound_response)
from square_catalog_details import needs_detail,detail_url
import square_lifecycle as lifecycle
import square_observation_history as observations


def classify(error,phase):
    value={'outcome':'failure','retryable':False,'recovery_required':False,'phase':phase,'error_type':type(error).__name__}
    if isinstance(error,ProxyVerificationError):value['kind']='proxy_verification_error'
    elif isinstance(error,SquareRequestError):
        value.update(kind='source_transport_error',http_status=error.status,
                     retryable=phase.endswith('_get') and (error.status==0 or 500<=error.status<600))
        if error.status in (401,403):value['kind']='source_access_denied'
        if error.status==429:value['kind']='source_rate_limited'
    elif isinstance(error,requests.RequestException):
        status=error.response.status_code if error.response is not None else None
        value.update(kind='browser_transport_error',http_status=status,
            retryable=phase.endswith('_get') and (status is None or 500<=status<600))
        if status==429:value.update(kind='browser_capacity_or_rate_limit',retryable=False)
    elif isinstance(error,InteractionError):value['kind']='interaction_unverified'
    elif isinstance(error,SquareContractError):
        code=error.code;value['reason']=code
        value['kind']=('route_configuration_error' if code.startswith('proxy_configuration') else
            'backend_unavailable' if code=='official_backend_unavailable' else
            'proxy_verification_error' if code=='proxy_egress_unverified' else
            'browser_access_denied' if code=='browser_access_blocked' else
            'inventory_changed' if code in ('inventory_changed_during_capture','inventory_changed_during_detail') else
            'unsupported_menu_structure' if code.startswith('unsupported_') else
            'fulfillment_unverified' if any(t in code for t in ('pickup','schedule','fulfillment','context_changed')) else 'data_rejected')
    elif isinstance(error,(CheckpointError,CaptureLockedError,OSError)):value['kind']='local_storage_error'
    elif isinstance(error,KeyboardInterrupt):value['kind']='interrupted'
    else:value['kind']='worker_error'
    if getattr(error,'reference',None):value['artifact']=error.reference
    return value


def pickup_path(value):
    p=Path(value)
    if p.parent.name=='delivery':raise SquareContractError('unsupported_order_mode')
    return p if p.parent.name=='pickup' else p.parent/'pickup'/p.name


def scrape(args,client=None,*,browser_class=SquareBrowser):
    require_supported(order_mode=args.order_mode)
    url=canonical_url(args.url);output=pickup_path(args.output)
    if args.expected_location_id is not None:native_id(args.expected_location_id)
    if type(args.page_size) is not int or not 1<=args.page_size<=200:raise ValueError('Page size must be 1..200')
    if type(args.catalog_page) is not int or args.catalog_page<1:raise ValueError('Page must be positive')
    if type(args.availability_batch_size) is not int or not 1<=args.availability_batch_size<=100:raise ValueError('Availability batch must be 1..100')
    if type(args.max_request_attempts) is not int or args.max_request_attempts<1:raise ValueError('Attempts must be positive')
    for value in (args.max_catalog_pages,args.max_availability_batches):
        if type(value) is not int or value<0:raise ValueError('Capture limits must be nonnegative')
    lifecycle.validate_age(args.max_age_hours)
    if args.pickup_at not in (None,'asap') and datetime.fromisoformat(args.pickup_at).utcoffset() is None:
        raise ValueError('Pickup timestamp requires an offset')
    run_id=args.run_id or uuid.uuid4().hex
    if not isinstance(run_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]+',run_id):raise ValueError('Invalid run ID')
    pacing=Pacing({'request':args.request_delay,'retry':args.retry_delay});pacing.draw('request');pacing.draw('retry')
    checkpoint=Path(str(output)+'.checkpoint.json');report_path=Path(str(output)+'.attempts.json')
    report={'schema_version':1,'platform':'square','run_id':run_id,'source_url':url,'order_mode':'pickup',
            'status':'running','started_at':now(),'complete':False}
    work=browser=tab=proof=None;phase='checkpoint';cleanup_attempted=False;opened=False;discovery=None;prepared_verified=False
    with capture_lock(str(output)+'.lock'):
        def save(label,value):return artifact(output,label,value,run_id)
        def persist():
            if work is not None:
                work['last_attempt']=deepcopy(report);atomic_json(checkpoint,work)
            atomic_json(report_path,report)
        def stage(name,operation,*,retry=False):
            nonlocal phase
            phase=name;entry={'run_id':run_id,'phase':name,'status':'running','attempts':[]}
            work['stages'].append(entry);report['current_phase']=name;persist()
            if args.verbose:print({'phase':name},flush=True)
            def attempt():
                try:return {'value':operation(),'diagnostic':{'outcome':'success','retryable':False}}
                except (SquareContractError,requests.RequestException,ProxyVerificationError,InteractionError) as error:
                    diagnostic=classify(error,name);diagnostic['recovery_required']=bool(retry and diagnostic['retryable'])
                    return {'error':error,'diagnostic':diagnostic}
            def record(packet,attempts):
                entry.update(attempts=attempts,status='success' if 'value' in packet else 'retrying' if attempts[-1]['retry_planned'] else 'failed')
                persist()
            try:
                result=run_capture(attempt,lambda x:x['diagnostic'],record,
                    max_attempts=args.max_request_attempts if retry else 1,pacing=pacing,
                    recover=lambda _:bool(browser.checked_state()) if browser else False)
                entry['stop_reason']=result.stop_reason
                if 'error' in result.value:raise result.value['error']
                persist();return result.value['value']
            except BaseException as error:
                entry.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',diagnostic=classify(error,name));persist();raise
        def cleanup():
            nonlocal cleanup_attempted
            cleanup_attempted=True
            try:
                if tab is not None:client.close_tab(tab,strict=True)
            finally:
                if client is not None and args.user is None and opened:client.close_session(strict=tab is not None)
        try:
            work=load_work(output,url);work.update(run_id=run_id,status='running',workflow_version=2,max_age_hours=args.max_age_hours,
                availability_batch_size=args.availability_batch_size);persist()
            client=client or CamoufoxRestClient(args.server,args.user or 'square-'+run_id,geo_mode=args.geo_mode)
            def preflight():
                try:require_capture_proxy(client.proxy,'Square website capture')
                except RuntimeError:raise SquareBrowserError('proxy_configuration_required') from None
                if args.proxy_kind not in ('static','datacenter'):raise SquareBrowserError('proxy_configuration_datacenter_required')
                if not client.health():raise SquareBrowserError('official_backend_unavailable')
                return save('backend',{'backend':'official-camoufox','verified':True,'verified_at':now()})
            backend_ref=stage('backend',preflight)
            opened=True;tab=stage('open',lambda:client.open_tab(args.url,args.latitude,args.longitude,args.timezone))
            if client.route_verified is not True or not isinstance(client.egress_evidence,dict):raise SquareBrowserError('proxy_egress_unverified')
            egress_ref=save('egress',client.egress_evidence)
            browser=browser_class(client,tab,save,pacing,source_url=args.url,
                expected_location_id=args.expected_location_id,expected_identity=work.get('identity'))
            proof=stage('fulfillment',lambda:browser.prepare_pickup(args.pickup_at))
            setup_ref=save('fulfillment',proof);stage('fulfillment_validation',lambda:validate_setup(setup_ref,run_id))
            prepared_verified=True
            context=proof['context'];work['identity']=proof['identity'];work['context']=context;persist()
            evidence={'backend':backend_ref,'egress':egress_ref,'setup':setup_ref};pointers={}
            work['evidence']=deepcopy(evidence);work['evidence_run_id']=run_id;persist()
            def discover(label):
                nonlocal discovery
                discovery={'started_at':now(),'categories':None,'pages':[],'sources':[]}
                refs=[];tasks=[];successful=[]
                def unit(task):
                    packet,packet_ref=stage(label+'_'+task['kind']+'_get',lambda:browser.get(task,label+'-'+task['kind']),retry=True)
                    discovery['sources'].append(packet_ref)
                    stage(label+'_'+task['kind']+'_context',lambda:validate_packet(packet_ref,task,proof,run_id))
                    details=[]
                    if task['kind']=='catalog_page':
                        from square_data import decode_source
                        for row in decode_source(packet['body'])['data']:
                            if not needs_detail(row,proof['identity'],discovery['categories']):continue
                            item=row['id']
                            def get_detail(kind,page=1):
                                url=detail_url(proof,item,kind,page)
                                value,ref=stage(label+'_detail_get',lambda:browser._fetch(url,label+'-detail',bound=True),retry=True)
                                stage(label+'_detail_context',lambda:validate_bound_response(ref,proof,run_id,url))
                                return value,ref
                            product,product_ref=get_detail('product');sku,sku_ref=get_detail('skus')
                            sku_refs=[sku_ref]
                            count=decode_source(sku['body'])['meta']['pagination']['total_pages']
                            if type(count) is not int or count<1:raise SquareBrowserError('invalid_sku_pagination')
                            for n in range(2,count+1):sku_refs.append(get_detail('skus',n)[1])
                            details.append({'item_id':item,'product':product_ref,'skus':sku_refs})
                    def parse():
                        if task['kind']=='categories':return parse_categories(packet['body'],context,effective_ready_at=proof['effective_ready_at'])
                        if task['kind']=='catalog_page':return parse_catalog_unit({'details':details,'parser_revision':CURRENT_PARSER_REVISION},packet,proof,run_id,discovery['categories'])
                        return parse_item_availability(packet['body'],context,effective_ready_at=proof['effective_ready_at'],product_ids=task['product_ids'])
                    parsed=stage(label+'_'+task['kind']+'_parse',parse)
                    receipt,complete=descriptor(task,packet,packet_ref,parsed,run_id)
                    ref=save(label+'-unit',{'task':task,'packet':packet_ref,'descriptor':receipt,'coverage_complete':complete,'details':details,'parser_revision':CURRENT_PARSER_REVISION})
                    refs.append(ref);tasks.append(task)
                    if complete:successful.append(task['key'])
                    work['units'][label+':'+task['key']]={'run_id':run_id,'status':'success' if complete else 'partial','receipt':ref}
                    report['saved_units']=sum(u['run_id']==run_id for u in work['units'].values());persist()
                    return parsed
                ready=proof['effective_ready_at']
                discovery['categories']=unit(bulk_task(context,'categories',effective_ready_at=ready))
                page_number=args.catalog_page;total_pages=page_number
                while page_number<=total_pages:
                    page=unit(bulk_task(context,'catalog_page',effective_ready_at=ready,page=page_number,per_page=args.page_size))
                    if page['pagination']['current_page']!=page_number or page['pagination']['per_page']!=args.page_size:
                        raise SquareBrowserError('pagination_request_mismatch')
                    discovery['pages'].append(page)
                    # Even an interrupted pagination pass retains an authenticated fragment.
                    fragment=save(label+'-inventory',{'kind':'catalog_inventory','evidence':deepcopy(evidence),
                        'references':deepcopy(refs),'started_at':discovery['started_at'],'finished_at':now()})
                    current=stage(label+'_inventory_validation',lambda:lifecycle.inventory(fragment))
                    work['inventory' if label=='initial' else 'final_inventory']=fragment;persist()
                    total_pages=page['pagination']['total_pages'];page_number+=1
                    if args.max_catalog_pages and len(discovery['pages'])>=args.max_catalog_pages:break
                catalog=current['catalog']
                pointer=observations.record(output,proof['identity'],context,catalog,refs,run_id=run_id,phase=label,
                    started_at=discovery['started_at'],finished_at=now(),verified=True)
                work.setdefault('observations',{})[label]=pointer;persist();discovery=None
                return current,refs,pointer
            initial,_,pointers['initial']=discover('initial')
            current_clock=lifecycle.instant(now())
            results,rejected=lifecycle.scan(work,initial,max_age_hours=args.max_age_hours,clock=current_clock)
            work['reuse_rejections']=rejected
            for key,u in initial['units'].items():
                if u['task']['kind']=='catalog_page' and key not in results:results[key]={**u,'inventory':initial['reference']}
            tasks=lifecycle.availability_tasks(initial,args.availability_batch_size)
            allowed=set(initial['units'])|{t['key'] for t in tasks};results={k:v for k,v in results.items() if k in allowed}
            work['bulk_entries']={k:{'receipt':v['receipt'],'inventory':v['inventory']} for k,v in results.items()}
            lifecycle.select(work,initial,tasks,set(results),clock=current_clock);persist()
            # Commit each batch before requesting the next one; successes are excluded on resume.
            pending=[t for t in tasks if t['key'] not in results and t['key'] in work['selection']['selected_keys']]
            for index,task in enumerate(pending):
                if args.max_availability_batches and index>=args.max_availability_batches:break
                packet,packet_ref=stage('availability_batch_get',lambda:browser.get(task,'availability'),retry=True)
                stage('availability_batch_context',lambda:validate_packet(packet_ref,task,proof,run_id))
                parsed=stage('availability_batch_parse',lambda:parse_item_availability(packet['body'],context,effective_ready_at=proof['effective_ready_at'],product_ids=task['product_ids']))
                receipt,complete=descriptor(task,packet,packet_ref,parsed,run_id)
                ref=save('availability-unit',{'task':task,'packet':packet_ref,'descriptor':receipt,'coverage_complete':complete})
                value=lifecycle.checked_unit(ref,proof,run_id,initial['categories']);value['inventory']=initial['reference'];results[task['key']]=value
                work['bulk_entries'][task['key']]={'receipt':ref,'inventory':initial['reference']};persist()
            final,_,pointers['final']=discover('final')
            if observations.discovery_signature(initial['catalog'])!=observations.discovery_signature(final['catalog']):
                raise SquareBrowserError('inventory_changed_during_capture')
            stage('cleanup',cleanup)
            run={'run_id':run_id,'started_at':report['started_at'],'finished_at':now(),'status':'success',
                 'backend':'official-camoufox','proxy_verified':True,'cleanup_verified':True}
            result=lifecycle.publication(initial,final,results,tasks,work['selection'],run,pointers,args.max_age_hours)
            stage('capture_validation',lambda:validate_capture(result,run_id=run_id))
            reference=save('capture',result);atomic_json(output,result)
            work['captures'].append(reference);work['status']=result['status']
            report.update(status=result['status'],complete=result['complete'],finished_at=now(),capture=reference,progress=result['completion'],
                          stop_reason='scoped_menu_complete' if result['complete'] else 'batch_limit_or_source_coverage_gaps')
            persist();return result
        except BaseException as error:
            report.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',
                          diagnostic=classify(error,phase),finished_at=now(),complete=False)
            if work is not None:work['status']=report['status']
            if browser is not None and browser.identity is not None:
                try:
                    partial=None
                    if discovery is not None and discovery['pages']:
                        partial=assemble_catalog(discovery['pages'],browser.identity,discovery['categories'],location_settings=proof['location'])
                    elif work.get('inventory') and lifecycle.run_for(work['inventory'])==run_id:
                        partial=lifecycle.inventory(work['inventory'])['catalog']
                    pointer=observations.record(output,browser.identity,browser.context,partial,
                        (discovery or {}).get('sources',[]),run_id=run_id,phase='incomplete',
                        started_at=(discovery or {}).get('started_at',now()),finished_at=now(),verified=prepared_verified)
                    work.setdefault('observations',{})['incomplete']=pointer
                except Exception as failed:report['observation_error_type']=type(failed).__name__
            if tab is not None and not cleanup_attempted:
                try:
                    save('failed-state',browser.state() if browser else {})
                    screenshot=client.screenshot(tab);directory=output.parent/(output.stem+'-raw')
                    directory.mkdir(parents=True,exist_ok=True);directory.chmod(0o700)
                    report['failure_screenshot']=atomic_write(directory/('failure-'+run_id+'.png'),screenshot)
                except Exception as failed:report['failure_evidence_error_type']=type(failed).__name__
            persist();raise
        finally:
            if not cleanup_attempted:
                try:cleanup()
                except BaseException as error:
                    report.update(status='failed',cleanup_error=classify(error,'cleanup'),finished_at=now(),complete=False)
                    if work is not None:work['status']='failed'
                    persist();raise


def parser():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('url');p.add_argument('output',type=Path);p.add_argument('--expected-location-id')
    p.add_argument('--order-mode',default='pickup');p.add_argument('--pickup-at')
    p.add_argument('--catalog-page',type=int,default=1);p.add_argument('--page-size',type=int,default=200)
    p.add_argument('--availability-batch-size',type=int,default=100)
    p.add_argument('--max-catalog-pages',type=int,default=0,help='0 captures all remaining pages; positive values bound this run')
    p.add_argument('--max-availability-batches',type=int,default=0,help='0 captures all pending batches')
    p.add_argument('--max-age-hours',type=float,default=lifecycle.DEFAULT_MAX_AGE_HOURS)
    p.add_argument('--server',default='http://localhost:9377');p.add_argument('--user');p.add_argument('--run-id')
    p.add_argument('--proxy-kind',default=os.environ.get('CAMOUFOX_PROXY_KIND',os.environ.get('CAMOFOX_PROXY_KIND')))
    p.add_argument('--geo-mode',default=os.environ.get('CAMOUFOX_PROXY_GEO_MODE',os.environ.get('CAMOFOX_PROXY_GEO_MODE','explicit-wins')))
    p.add_argument('--latitude',type=float,default=42.22);p.add_argument('--longitude',type=float,default=-83.27)
    p.add_argument('--timezone',default='America/Detroit')
    p.add_argument('--request-delay',type=float,nargs=2,default=(1.,2.));p.add_argument('--retry-delay',type=float,nargs=2,default=(3.,6.))
    p.add_argument('--max-request-attempts',type=int,default=2);p.add_argument('--verbose',action='store_true')
    return p


def main():
    def interrupted(*_):raise KeyboardInterrupt
    signal.signal(signal.SIGTERM,interrupted)
    try:
        result=scrape(parser().parse_args())
        print({'status':result['status'],'products':result['inventory']['products'],
               'batch_complete':result['completion']['batch_complete'],'menu_complete':result['completion']['menu_complete'],'complete':result['complete']})
    except KeyboardInterrupt:raise SystemExit(130)
    except Exception as error:print({'status':'failed',**classify(error,'worker')});raise SystemExit(1)


if __name__=='__main__':main()
