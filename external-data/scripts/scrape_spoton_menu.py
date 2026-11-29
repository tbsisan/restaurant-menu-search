#!/usr/bin/env python3
"""Verified SpotOn pickup catalogs with persistent, resumable detail batches."""
from copy import deepcopy
from datetime import datetime
import argparse
import os
from pathlib import Path
import re
import signal
import uuid

import requests

from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, atomic_write, capture_lock, CheckpointError, CaptureLockedError
from scrape_network_policy import require_capture_proxy
from spoton_contract import SpotOnContractError, require_supported, native_id, canonical_url, catalog_task
from spoton_data import parse_catalog, parse_item_detail, CURRENT_INTERPRETATION_VERSION
from spoton_browser import SpotOnBrowser, SpotOnBrowserError, SpotOnRequestError
from spoton_capture_storage import (now, artifact, read, load_work, validate_setup, validate_packet,
                                    descriptor, validate_capture)
import spoton_observation_history as observations
import spoton_lifecycle as lifecycle


def classify(error, phase):
    value={'outcome':'failure','retryable':False,'recovery_required':False,'phase':phase,'error_type':type(error).__name__}
    if isinstance(error,ProxyVerificationError):value['kind']='proxy_verification_error'
    elif isinstance(error,SpotOnRequestError):
        value.update(kind='source_transport_error',http_status=error.status,
                     retryable=phase.endswith('_get') and (error.status==0 or 500<=error.status<600))
        if error.status in (401,403):value['kind']='source_access_denied'
        if error.status==429:value['kind']='source_rate_limited'
    elif isinstance(error,requests.RequestException):
        status=error.response.status_code if error.response is not None else None
        value.update(kind='browser_transport_error',http_status=status,
                     retryable=phase.endswith('_get') and (status is None or 500<=status<600))
        if status==429:value.update(kind='browser_capacity_or_rate_limit',retryable=False)
    elif isinstance(error,InteractionError):
        value['kind']='interaction_unverified'
        if isinstance(error.__cause__,requests.HTTPError) and error.__cause__.response is not None:
            value['native_http_status']=error.__cause__.response.status_code
    elif isinstance(error,SpotOnContractError):
        code=error.code;value['reason']=code
        value['kind']=('route_configuration_error' if code.startswith('proxy_configuration') else
            'proxy_verification_error' if code=='proxy_egress_unverified' else
            'backend_unavailable' if code=='official_backend_unavailable' else
            'browser_access_denied' if code=='browser_access_blocked' else
            'ordering_unavailable' if code=='ordering_unavailable' else
            'stale_evidence' if code in ('detail_receipt_stale','inventory_evidence_stale') else
            'inventory_changed' if code in ('inventory_changed_during_capture','catalog_detail_mismatch') else
            'fulfillment_unverified' if any(t in code for t in ('pickup','schedule','fulfillment','context_mismatch','context_changed')) else
            'unsupported_menu_structure' if code.startswith('unsupported_') else 'data_rejected')
    elif isinstance(error,(CheckpointError,CaptureLockedError,OSError)):value['kind']='local_storage_error'
    elif isinstance(error,KeyboardInterrupt):value['kind']='interrupted'
    else:value['kind']='worker_error'
    if getattr(error,'reference',None):value['artifact']=error.reference
    return value


def pickup_path(value):
    path=Path(value)
    if path.parent.name=='delivery':raise SpotOnContractError('unsupported_order_mode')
    return path if path.parent.name=='pickup' else path.parent/'pickup'/path.name


def scrape(args,client=None,*,browser_class=SpotOnBrowser):
    require_supported(order_mode=args.order_mode);canonical_url(args.url)
    output=pickup_path(args.output)
    if args.item_location_id is not None:native_id(args.item_location_id)
    if args.expected_merchant_id is not None:canonical_url('https://order.spoton.com/'+args.expected_merchant_id)
    if args.expected_location_id is not None:native_id(args.expected_location_id)
    if args.pickup_at not in (None,'asap') and datetime.fromisoformat(args.pickup_at).utcoffset() is None:
        raise ValueError('Pickup timestamp requires an offset')
    if type(args.max_request_attempts) is not int or args.max_request_attempts<1:raise ValueError('Attempts must be positive')
    lifecycle.validate_age(args.max_age_hours)
    lifecycle.validate_policy(args.mean_per_category,args.per_category,args.sample_seed)
    if type(args.detail_limit) is not int or args.detail_limit<0:raise ValueError('Detail limit must be nonnegative')
    run_id=args.run_id or uuid.uuid4().hex
    if not isinstance(run_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]+',run_id):raise ValueError('Invalid run ID')
    pacing=Pacing({'request':args.request_delay,'retry':args.retry_delay});pacing.draw('request');pacing.draw('retry')
    checkpoint=Path(str(output)+'.checkpoint.json');attempts=Path(str(output)+'.attempts.json')
    report={'schema_version':1,'platform':'spoton','run_id':run_id,'source_url':canonical_url(args.url),
            'requested_url':args.url,'order_mode':'pickup','started_at':now(),'status':'running','complete':False}
    work=browser=tab=current=proof=None;phase='checkpoint'
    opened=cleanup_attempted=verified=False;last_sources=[];evidence={}
    with capture_lock(str(output)+'.lock'):
        def save(label,value):return artifact(output,label,value,run_id)
        def persist():
            if work is not None:
                work['last_attempt']=deepcopy(report);work['current_evidence']=deepcopy(evidence);atomic_json(checkpoint,work)
            atomic_json(attempts,report)
        def stage(name,operation,*,retry=False,reference=None):
            nonlocal phase
            phase=name;row={'run_id':run_id,'phase':name,'status':'running','attempts':[]}
            work['stages'].append(row);report['current_phase']=name;persist()
            if args.verbose:print({'phase':name},flush=True)
            def attempt():
                try:return {'value':operation(),'diagnostic':{'outcome':'success','retryable':False}}
                except (SpotOnContractError,requests.RequestException,ProxyVerificationError,InteractionError) as error:
                    if reference is not None and getattr(error,'reference',None)is None:error.reference=reference
                    diagnostic=classify(error,name);diagnostic['recovery_required']=bool(retry and diagnostic['retryable'])
                    return {'error':error,'diagnostic':diagnostic}
            def record(packet,diagnostics):
                row.update(attempts=diagnostics,status='success' if 'value'in packet else 'retrying' if diagnostics[-1]['retry_planned'] else 'failed');persist()
            result=run_capture(attempt,lambda p:p['diagnostic'],record,
                max_attempts=args.max_request_attempts if retry else 1,pacing=pacing,
                recover=lambda _:bool(browser.checked_state()) if browser else False)
            row['stop_reason']=result.stop_reason
            if 'error'in result.value:raise result.value['error']
            persist();return result.value['value']
        def cleanup():
            nonlocal cleanup_attempted
            cleanup_attempted=True
            try:
                if tab is not None:client.close_tab(tab,strict=True)
            finally:
                if client is not None and args.user is None and opened:client.close_session(strict=tab is not None)
        try:
            work=load_work(output,args.url)
            if any(s.get('run_id')==run_id for s in work['stages']):raise SpotOnContractError('run_id_reuse')
            work.update(run_id=run_id,status='running',workflow_version=2,max_age_hours=args.max_age_hours);persist()
            client=client or CamoufoxRestClient(args.server,args.user or 'spoton-'+run_id,geo_mode=args.geo_mode)
            def preflight():
                try:require_capture_proxy(client.proxy,'SpotOn website capture')
                except RuntimeError:raise SpotOnBrowserError('proxy_configuration_required') from None
                if args.proxy_kind not in ('static','datacenter'):raise SpotOnBrowserError('proxy_configuration_datacenter_required')
                if not client.health():raise SpotOnBrowserError('official_backend_unavailable')
                return save('backend',{'backend':'official-camoufox','verified':True,'verified_at':now()})
            evidence['backend']=stage('backend',preflight)
            opened=True;tab=stage('open',lambda:client.open_tab(args.url,args.latitude,args.longitude,args.timezone))
            if client.route_verified is not True or not isinstance(client.egress_evidence,dict):raise SpotOnBrowserError('proxy_egress_unverified')
            evidence['egress']=save('egress',client.egress_evidence)
            browser=browser_class(client,tab,save,pacing,source_url=args.url,expected_identity=work.get('identity'))
            proof=stage('fulfillment',lambda:browser.prepare_pickup(args.pickup_at))
            def expected_identity():
                if any(expected is not None and proof['identity'][key]!=expected for key,expected in (
                    ('merchant_id',args.expected_merchant_id),('location_id',args.expected_location_id))):
                    raise SpotOnBrowserError('target_identity_mismatch')
            stage('target_identity',expected_identity)
            evidence['setup']=save('fulfillment',proof);stage('fulfillment_validation',lambda:validate_setup(evidence['setup'],run_id),reference=evidence['setup'])
            verified=True;work.update(identity=proof['identity'],context=proof['context'],source_url=proof['identity']['source_url'])
            report['source_url']=work['source_url'];persist()
            ct=catalog_task(proof['context']);pointers={}
            def discover(label):
                nonlocal current,last_sources
                packet,ref=stage(label+'_catalog_get',lambda:browser.get(ct,label+'-catalog'),retry=True)
                evidence[label+'_catalog']=ref
                stage(label+'_catalog_context',lambda:validate_packet(ref,ct,proof,run_id),reference=ref)
                bootstrap=read(proof['bootstrap'],run_id)
                current=stage(label+'_catalog_parse',lambda:parse_catalog(packet['body'],proof['location'],proof['context'],
                    request_url=packet['requested_url'],recommendations=bootstrap['recommendations'],interpretation_version=CURRENT_INTERPRETATION_VERSION),reference=ref)
                last_sources=[ref]
                pointer=observations.record(output,proof['identity'],proof['context'],current,[ref],run_id=run_id,
                    phase=label,started_at=packet['started_at'],finished_at=packet['finished_at'],verified=True)
                pointers[label]=pointer;work.setdefault('observations',{})[label]=pointer;persist()
                return current
            initial=discover('initial')
            work['inventory']=save('inventory-binding',{'kind':'verified_inventory','workflow_version':2,
                'evidence':deepcopy(evidence),'observation':pointers['initial'],'started_at':report['started_at'],'max_age_hours':args.max_age_hours,
                'interpretation_version':CURRENT_INTERPRETATION_VERSION})
            current_inventory=stage('inventory_validation',lambda:lifecycle.inventory(work['inventory']))
            results,rejected=stage('receipt_scan',lambda:lifecycle.scan(work,current_inventory,max_age_hours=args.max_age_hours,clock=lifecycle.instant(now())))
            work['reuse_rejections']=rejected;work['baseline_keys']=sorted(lifecycle.successful(results));persist()
            plan=stage('batch_selection',lambda:lifecycle.select(work,current_inventory,results,requested=args.item_location_id,
                mean=args.mean_per_category,count=args.per_category,seed=args.sample_seed,clock=lifecycle.instant(now())))
            report['progress']=lifecycle.progress(current_inventory,work['selection'],results,baseline=work['baseline_keys'],usable=False)
            # The whole selection is durable before a limit, request or interruption.
            persist();completed_requests=0;report['saved_details']=0
            for key in plan['pending_keys']:
                if args.detail_limit and completed_requests>=args.detail_limit:break
                target,task=current_inventory['tasks'][key]
                report['current_task_key']=key;persist()
                packet,detail_ref=stage('item_detail_get',lambda:browser.get(task,'item-detail'),retry=True)
                stage('item_detail_context',lambda:validate_packet(detail_ref,task,proof,run_id),reference=detail_ref)
                parsed=stage('item_detail_parse',lambda:parse_item_detail(packet['body'],initial,target['item_location_id'],request_url=packet['requested_url']),reference=detail_ref)
                receipt,supported=descriptor(task,proof['context'],packet,detail_ref,parsed['coverage'],run_id)
                work['units'][key]={'run_id':run_id,'status':'success' if supported else 'partial','packet':detail_ref,
                    'receipt':receipt,'inventory':work['inventory'],'max_age_hours':args.max_age_hours}
                completed_requests+=1;report['saved_details']+=int(supported);persist()
                results[key]=lifecycle.reusable(work['units'][key],current_inventory,max_age_hours=args.max_age_hours,clock=lifecycle.instant(now()),
                    cache={work['inventory']['sha256']:current_inventory})
                report['progress']=lifecycle.progress(current_inventory,work['selection'],results,baseline=work['baseline_keys'],usable=False);persist()
            final=discover('final')
            if observations.signature(initial)!=observations.signature(final):raise SpotOnBrowserError('inventory_changed_during_capture')
            stage('cleanup',cleanup)
            run={'run_id':run_id,'started_at':report['started_at'],'finished_at':now(),'status':'success',
                 'backend':'official-camoufox','proxy_verified':True,'cleanup_verified':True}
            results,rejected=lifecycle.scan(work,current_inventory,max_age_hours=args.max_age_hours,clock=lifecycle.instant(run['finished_at']))
            work['reuse_rejections']=rejected
            result=lifecycle.publication(current_inventory,run,evidence,pointers,work['selection'],results,args.max_age_hours)
            stage('capture_validation',lambda:validate_capture(result,run_id=run_id))
            reference=save('capture',result);atomic_json(output,result)
            work['captures'].append(reference);work['status']=result['status']
            report.update(status=result['status'],complete=result['complete'],finished_at=now(),capture=reference,progress=result['completion'],
                          stop_reason='menu_complete' if result['complete'] else 'batch_complete' if result['completion']['batch_complete'] else 'batch_pending')
            persist();validate_capture(result,output=output);return result
        except BaseException as error:
            report.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',diagnostic=classify(error,phase),finished_at=now(),complete=False)
            if work is not None:work['status']=report['status']
            if browser is not None and browser.identity is not None:
                try:
                    pointer=observations.record(output,browser.identity,browser.context,current,last_sources,run_id=run_id,phase='incomplete',
                        started_at=report['started_at'],finished_at=now(),verified=verified)
                    work.setdefault('observations',{})['incomplete']=pointer
                except Exception as failed:report['observation_error_type']=type(failed).__name__
            if tab is not None and not cleanup_attempted:
                try:
                    save('failed-state',browser.state()if browser else {})
                    report['failure_screenshot']=atomic_write(output.parent/(output.stem+'-raw')/('failure-'+run_id+'.png'),client.screenshot(tab))
                except Exception as failed:report['failure_evidence_error_type']=type(failed).__name__
            persist();raise
        finally:
            if not cleanup_attempted:
                try:cleanup()
                except BaseException as failed:
                    report['cleanup_error_type']=type(failed).__name__;persist()


def parser():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('url');p.add_argument('output',type=Path)
    p.add_argument('--order-mode',default='pickup');p.add_argument('--pickup-at');p.add_argument('--item-location-id')
    p.add_argument('--expected-merchant-id');p.add_argument('--expected-location-id')
    sampling=p.add_mutually_exclusive_group()
    sampling.add_argument('--mean-per-category',type=float);sampling.add_argument('--per-category',type=int)
    p.add_argument('--sample-seed',type=int);p.add_argument('--detail-limit',type=int,default=0)
    p.add_argument('--max-age-hours',type=float,default=lifecycle.DEFAULT_MAX_AGE_HOURS)
    p.add_argument('--run-id');p.add_argument('--user');p.add_argument('--server',default='http://localhost:9377')
    p.add_argument('--proxy-kind',default=os.environ.get('CAMOUFOX_PROXY_KIND',os.environ.get('CAMOFOX_PROXY_KIND')))
    p.add_argument('--geo-mode',default=os.environ.get('CAMOUFOX_PROXY_GEO_MODE','proxy-locked'))
    p.add_argument('--latitude',type=float,default=42.214);p.add_argument('--longitude',type=float,default=-83.15);p.add_argument('--timezone',default='America/Detroit')
    p.add_argument('--request-delay',nargs=2,type=float,default=(1.,2.));p.add_argument('--retry-delay',nargs=2,type=float,default=(3.,6.))
    p.add_argument('--max-request-attempts',type=int,default=2);p.add_argument('--verbose',action='store_true')
    return p


def main():
    def interrupted(*_):raise KeyboardInterrupt
    signal.signal(signal.SIGTERM,interrupted);args=parser().parse_args()
    try:
        result=scrape(args);print({'status':result['status'],'items':len(result['result']),'completion':result['completion']});return 0
    except KeyboardInterrupt:return 130
    except Exception as error:print(classify(error,'worker'));return 1


if __name__=='__main__':raise SystemExit(main())
