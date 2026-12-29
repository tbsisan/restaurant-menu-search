#!/usr/bin/env python3
"""Verified pickup, resumable detail batches and proven mode-scoped output."""
import argparse
import copy
from datetime import datetime
import os
from pathlib import Path
import re
import signal
import uuid

import requests

from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing, run_capture
from menu_ratings import menufy_approval
from menu_capture_storage import atomic_json, capture_lock, CheckpointError, CaptureLockedError
from scrape_network_policy import require_capture_proxy
from menufy_contract import MenufyContractError, canonical_url, stable_id, require_supported, detail_task
from menufy_browser import MenufyBrowser, MenufyBrowserError, BrowserRequestError
from menufy_data import parse_catalog, parse_options, validate_rendered, combine_size_states
from menufy_capture_storage import artifact, now, load_work, validate_capture
import menufy_observation_history as observations
import menufy_lifecycle as lifecycle


def classify(error,phase):
    diagnostic={'outcome':'failure','retryable':False,'recovery_required':False,
                'phase':phase,'error_type':type(error).__name__}
    if isinstance(error,ProxyVerificationError):diagnostic['kind']='proxy_verification_error'
    elif isinstance(error,InteractionError):
        diagnostic['kind']='interaction_unverified'
        cause=error.__cause__
        if isinstance(cause,requests.HTTPError) and cause.response is not None:
            diagnostic['native_http_status']=cause.response.status_code
    elif isinstance(error,(BrowserRequestError,requests.RequestException)):
        status=getattr(error,'status',None)
        if isinstance(error,requests.RequestException) and error.response is not None:status=error.response.status_code
        diagnostic.update(kind='browser_transport_error',http_status=status)
        if status in (401,403):diagnostic['kind']='browser_access_denied'
        elif status==429:diagnostic['kind']='browser_rate_limited'
        diagnostic['retryable']=phase.endswith('_get') and (status is None or type(status) is int and 500<=status<600)
    elif isinstance(error,MenufyContractError):
        code=error.code;diagnostic['reason']=code
        diagnostic['kind']=('route_configuration_error' if code.startswith('proxy_configuration') else
            'proxy_verification_error' if code=='proxy_egress_unverified' else
            'backend_unavailable' if code=='official_backend_unavailable' else
            'browser_access_denied' if code=='browser_access_blocked' else
            'browser_loading_error' if code in ('restaurant_not_ready','native_inventory_not_ready') else
            'ordering_unavailable' if code=='ordering_unavailable' else
            'unsupported_menu_structure' if code.startswith(('unsupported_','unverified_optionless')) else
            'fulfillment_unverified' if any(w in code for w in ('pickup','fulfillment','schedule','timezone')) else 'data_rejected')
    elif isinstance(error,(CheckpointError,CaptureLockedError,OSError)):diagnostic['kind']='local_storage_error'
    elif isinstance(error,KeyboardInterrupt):diagnostic['kind']='interrupted'
    else:diagnostic['kind']='worker_error'
    if getattr(error,'reference',None):diagnostic['artifact']=error.reference
    return diagnostic


def pickup_path(path):
    path=Path(path)
    if path.parent.name=='delivery':raise MenufyContractError('unsupported_order_mode')
    return path if path.parent.name=='pickup' else path.parent/'pickup'/path.name


def scrape(args,client=None,*,browser_class=MenufyBrowser):
    require_supported(order_mode=args.order_mode)
    url=canonical_url(args.url);output=pickup_path(args.output)
    for value in (args.item_id,args.section_id,args.expected_location_id):
        if value is not None:stable_id(value)
    for value in args.item_ids or []:stable_id(value)
    lifecycle.validate_age(args.max_age_hours)
    lifecycle.validate_policy(args.mean_per_category,args.per_category,args.sample_seed)
    if type(args.detail_limit) is not int or args.detail_limit<0:raise ValueError('Invalid detail limit')
    if args.section_id and not args.item_id:raise ValueError('A category restriction requires an item ID')
    if type(args.max_request_attempts) is not int or args.max_request_attempts<1:raise ValueError('Request attempts must be positive')
    if args.pickup_at and args.pickup_at!='asap':
        stamp=datetime.fromisoformat(args.pickup_at)
        if stamp.utcoffset() is None:raise ValueError('Requested pickup time requires a UTC offset')
    run_id=args.run_id or uuid.uuid4().hex
    if not isinstance(run_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]+',run_id):raise ValueError('Invalid run ID')
    pacing=Pacing({'request':args.request_delay,'retry':args.retry_delay})
    pacing.draw('request');pacing.draw('retry')
    report={'schema_version':1,'platform':'menufy','run_id':run_id,'source_url':url,
            'order_mode':'pickup','status':'running','started_at':now(),'complete':False}
    checkpoint=Path(str(output)+'.checkpoint.json');report_path=Path(str(output)+'.attempts.json')
    work=browser=tab=catalog=None;catalog_ref=None;phase='checkpoint';cleanup_attempted=False;discovery_started=False;discovery=None
    with capture_lock(str(output)+'.lock'):
        def save(label,value):
            reference=artifact(output,label,value,run_id)
            if work is not None:work.setdefault('artifacts',[]).append({'run_id':run_id,'label':label,'reference':reference})
            return reference
        def persist():
            if work is not None:
                work['last_attempt']=copy.deepcopy(report)
                atomic_json(checkpoint,work)
            atomic_json(report_path,report)
        def stage(name,operation,*,retry=False):
            nonlocal phase
            phase=name;report['current_phase']=name
            entry={'run_id':run_id,'phase':name,'status':'running','attempts':[]}
            work['stages'].append(entry);persist()
            def attempt():
                try:return {'value':operation(),'diagnostic':{'outcome':'success','retryable':False}}
                except (BrowserRequestError,requests.RequestException,MenufyContractError,InteractionError,ProxyVerificationError) as error:
                    diagnostic=classify(error,name);diagnostic['recovery_required']=bool(retry and diagnostic['retryable'])
                    return {'error':error,'diagnostic':diagnostic}
            def record(packet,attempts):
                entry.update(attempts=attempts,status='success' if 'value' in packet else 'retrying' if attempts[-1]['retry_planned'] else 'failed')
                persist()
            try:
                result=run_capture(attempt,lambda p:p['diagnostic'],record,max_attempts=args.max_request_attempts if retry else 1,
                    pacing=pacing,recover=lambda _:bool(browser.checked_state()))
                entry['stop_reason']=result.stop_reason;persist()
                if 'error' in result.value:raise result.value['error']
                return result.value['value']
            except BaseException as error:
                entry.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',diagnostic=classify(error,name));persist();raise
        def cleanup():
            nonlocal cleanup_attempted
            cleanup_attempted=True
            opened=work is not None and any(s.get('run_id')==run_id and s.get('phase')=='open' for s in work['stages'])
            try:
                if tab is not None:client.close_tab(tab,strict=True)
            finally:
                # An early preflight failure never created a session. A failed
                # open may have partially created one; release it best-effort.
                if client is not None and args.user is None and opened:client.close_session(strict=tab is not None)
        try:
            work=load_work(output,url);work.update(run_id=run_id,status='running');persist()
            client=client or CamoufoxRestClient(args.server,args.user or 'menufy-'+run_id)
            def preflight():
                try:require_capture_proxy(client.proxy,'Menufy website/options capture')
                except RuntimeError:raise MenufyBrowserError('proxy_configuration_required') from None
                if args.proxy_kind not in ('static','datacenter'):raise MenufyBrowserError('proxy_configuration_datacenter_required')
                if not client.health():raise MenufyBrowserError('official_backend_unavailable')
                return save('backend',{'backend':'official-camoufox','verified':True,'verified_at':now()})
            backend_ref=stage('backend',preflight)
            tab=stage('open',lambda:client.open_tab(url,args.latitude,args.longitude,args.timezone))
            if client.route_verified is not True or not isinstance(client.egress_evidence,dict):raise MenufyBrowserError('proxy_egress_unverified')
            egress_ref=save('egress',client.egress_evidence)
            browser=browser_class(client,tab,save,pacing,expected_location_id=args.expected_location_id)
            prepared=stage('fulfillment',lambda:browser.prepare_pickup(args.pickup_at));context=browser.context
            state=browser.state()
            identity_ref=save('identity-confirmed',state);fulfillment_ref=save('fulfillment',prepared)
            evidence={'backend':backend_ref,'egress':egress_ref,'identity':identity_ref,'fulfillment':fulfillment_ref}
            pointers={}
            def discover(label):
                nonlocal discovery_started,discovery
                discovery_started=True
                discovery={'started_at':now(),'catalog':None,'source':None}
                packet,reference=stage(label+'_catalog_get',lambda:browser.get('catalog' if label=='initial' else 'final-catalog'),retry=True)
                discovery['source']=reference
                parsed=stage(label+'_catalog_parse',lambda:parse_catalog(packet['body'],browser.identity,expected_location_id=context['location_id']))
                discovery['catalog']=parsed
                rendered,rendered_ref=stage(label+'_inventory',browser.inventory)
                stage(label+'_inventory_validation',lambda:validate_rendered(parsed,rendered['snapshot'],context=context,
                    observed_at=rendered['context_before']['observed_at']))
                pointer=observations.record(output,browser.identity,context,parsed,reference,run_id=run_id,phase=label,
                    started_at=packet['started_at'],finished_at=rendered['finished_at'],complete=True)
                discovery=None
                return parsed,reference,rendered_ref,pointer
            catalog,catalog_ref,rendered_ref,pointers['initial']=discover('initial')
            evidence.update(initial_catalog=catalog_ref,initial_rendered=rendered_ref)
            work['observations']=copy.deepcopy(pointers);persist()
            from menufy_capture_storage import read
            inventory_ref=save('inventory-proof',{'kind':'verified_inventory','context':context,'include_ratings':True,'started_at':report['started_at'],
                'observation':pointers['initial'],'evidence':{**{k:evidence[k] for k in ('backend','egress','identity','fulfillment')},
                    'catalog':catalog_ref,'rendered':rendered_ref}})
            work.update(workflow_version=2,context=context,inventory=inventory_ref,inventory_reference=catalog_ref,max_age_hours=args.max_age_hours)
            tasks=lifecycle.task_rows(catalog,context)
            visible={(s['section_id'],i['item_id']) for s in read(rendered_ref,run_id)['snapshot']['sections'] for i in s['items']
                     if args.section_id is None or s['section_id']==args.section_id}
            requested=list(dict.fromkeys(([args.item_id] if args.item_id else [])+(args.item_ids or [])))
            if args.item_id and args.section_id is None and sum(row['item_id']==args.item_id for row,_ in tasks.values())>1:
                raise MenufyBrowserError('ambiguous_item_category_pair')
            results,rejected=lifecycle.scan(work,catalog,context,max_age_hours=args.max_age_hours,clock=lifecycle.instant(now()))
            for row in rejected:work['entries'][row['key']].update(status='invalidated',reuse_rejected=row['reason'])
            baseline=set(results)
            plan=lifecycle.select(work,tasks,visible,results,context=context,inventory_reference=inventory_ref,requested=requested,
                mean=args.mean_per_category,count=args.per_category,seed=args.sample_seed,clock=lifecycle.instant(now()))
            pending=plan['pending_keys'][:args.detail_limit] if args.detail_limit else plan['pending_keys']
            report.update(batch_id=work['selection']['batch_id'],resumed=plan['resumed'],run_selected_keys=pending)
            persist()  # Commit the whole batch BEFORE the first detail request.
            for key in pending:
                item,section=tasks[key];task=detail_task(item,section,context)
                work['selected_task']=task
                active=work['entries'].setdefault(key,{'history':[]})
                active.update(status='capturing',run_id=run_id);persist()
                packet,response_ref=stage('options_get',lambda:browser.get('options',item=item),retry=True)
                detailed=stage('options_parse',lambda:parse_options(packet['body'],item,section,location_id=context['location_id']))
                native,native_ref=stage('native_item',lambda:browser.native_item(item))
                stage('native_options_parse',lambda:parse_options(native['html'],item,section,location_id=context['location_id']))
                size_states=[parse_options(read(ref,run_id)['html'],item,section,location_id=context['location_id']) for ref in native.get('size_states',[])]
                detailed=stage('size_coverage',lambda:combine_size_states(detailed,size_states))
                receipt=save('detail-receipt',{'context':context,'task':task,'inventory':inventory_ref,
                    'response':response_ref,'native':native_ref,'normalized':detailed})
                value=stage('detail_validation',lambda:lifecycle.reusable(receipt,catalog,context,
                    max_age_hours=args.max_age_hours,clock=lifecycle.instant(now())))
                if active.get('receipt'):active['history'].append(active['receipt'])
                active.pop('origin',None);active.update(status='success',receipt=receipt)
                results[key]=value
                work['progress']=lifecycle.progress(catalog,context,work['selection'],results,baseline)
                report['progress']=copy.deepcopy(work['progress']);persist()
            final_catalog,final_ref,rendered_ref,pointers['final']=discover('final')
            evidence.update(final_catalog=final_ref,final_rendered=rendered_ref)
            work['observations']=copy.deepcopy(pointers);persist()
            if not observations.same_inventory(catalog,final_catalog):raise MenufyBrowserError('inventory_changed_during_capture')
            results,rejected=lifecycle.scan(work,catalog,context,max_age_hours=args.max_age_hours,clock=lifecycle.instant(now()))
            for row in rejected:work['entries'][row['key']].update(status='invalidated',reuse_rejected=row['reason'])
            baseline &= set(results)
            stage('cleanup',cleanup)
            run={'run_id':run_id,'started_at':report['started_at'],'finished_at':now(),'status':'success',
                 'backend':'official-camoufox','proxy_verified':True,'cleanup_verified':True}
            capture=lifecycle.publication(catalog,context,run,evidence,pointers,inventory_ref,work['selection'],results,
                                          baseline,args.max_age_hours,approval=menufy_approval(state))
            stage('capture_validation',lambda:validate_capture(capture,run_id=run_id))
            immutable=save('capture',capture);atomic_json(output,capture)
            work['captures'].append(immutable);work['status']=capture['status']
            work['progress']=capture['completion']
            report.update(status=capture['status'],stop_reason='batch_complete' if capture['completion']['batch_complete'] else 'detail_limit',
                capture=immutable,finished_at=now(),complete=capture['complete'],progress=capture['completion'])
            persist();return capture
        except BaseException as error:
            status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed'
            report.update(status=status,diagnostic=classify(error,phase),finished_at=now(),complete=False)
            if work is not None:
                work['status']=status
                for entry in work['entries'].values():
                    if entry.get('run_id')==run_id and entry.get('status')=='capturing':entry['status']=status
            if discovery_started and browser is not None and browser.identity is not None:
                try:
                    partial=discovery or {'started_at':now(),'catalog':None,'source':None}
                    pointer=observations.record(output,browser.identity,browser.context,partial['catalog'],partial['source'],run_id=run_id,phase='incomplete',
                        started_at=partial['started_at'],finished_at=now(),complete=False,verified=partial['catalog'] is not None)
                    work.setdefault('observations',{})['incomplete']=pointer
                except Exception as failed:report['observation_error_type']=type(failed).__name__
            if tab is not None and not cleanup_attempted:
                try:
                    save('failed-browser-state',browser.state() if browser else {})
                    from menu_capture_storage import atomic_write
                    report['failure_screenshot']=atomic_write(output.parent/(output.stem+'-raw')/('failure-'+run_id+'.png'),client.screenshot(tab))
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
    p.add_argument('url');p.add_argument('output',type=Path)
    p.add_argument('--item-id');p.add_argument('--section-id');p.add_argument('--expected-location-id')
    p.add_argument('--item-ids',nargs='+')
    p.add_argument('--detail-limit',type=int,default=1,help='New details per invocation; 0 processes the committed batch')
    p.add_argument('--max-age-hours',type=float,default=lifecycle.DEFAULT_MAX_AGE_HOURS)
    p.add_argument('--mean-per-category',type=float);p.add_argument('--per-category',type=int);p.add_argument('--sample-seed',type=int)
    p.add_argument('--order-mode',default='pickup',choices=('pickup',))
    p.add_argument('--pickup-at',help='asap or an offset-aware ISO time; default ASAP if offered, otherwise first future native slot')
    p.add_argument('--server',default='http://localhost:9377');p.add_argument('--user');p.add_argument('--run-id')
    p.add_argument('--proxy-kind',default=os.environ.get('CAMOUFOX_PROXY_KIND',os.environ.get('CAMOFOX_PROXY_KIND')),
                   help='configured route class; initial worker supports static/datacenter only')
    p.add_argument('--latitude',type=float,default=42.22);p.add_argument('--longitude',type=float,default=-83.27)
    p.add_argument('--timezone',default='America/Detroit')
    p.add_argument('--request-delay',type=float,nargs=2,default=(4.,7.))
    p.add_argument('--retry-delay',type=float,nargs=2,default=(4.,7.));p.add_argument('--max-request-attempts',type=int,default=2)
    return p


def main():
    def interrupted(*_):raise KeyboardInterrupt
    signal.signal(signal.SIGTERM,interrupted)
    args=parser().parse_args()
    try:
        result=scrape(args)
        print({'status':result['status'],'captured_pairs':result['completion']['successful_tasks'],
            'inventory_pairs':result['completion']['inventory_tasks'],'complete':result['complete']})
    except KeyboardInterrupt:raise SystemExit(130)
    except Exception as error:
        print({'status':'failed',**classify(error,'worker')});raise SystemExit(1)


if __name__=='__main__':main()
