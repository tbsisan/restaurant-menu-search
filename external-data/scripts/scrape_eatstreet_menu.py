#!/usr/bin/env python3
"""Opt-in EatStreet pickup capture with persistent restaurant-scoped details."""
from __future__ import annotations
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import signal
import uuid
import requests
from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_browser_interactions import InteractionError
from menu_capture_storage import atomic_json,atomic_write,capture_lock,load_checkpoint
from menu_capture_control import run_capture,Pacing
from menu_observation_history import record_observation
from scrape_network_policy import require_capture_proxy
from eatstreet_contract import *
from eatstreet_data import *
from eatstreet_browser import EatStreetBrowser
import eatstreet_lifecycle as lifecycle
from eatstreet_run_budget import EatStreetRunBudget
from eatstreet_validation_control import ValidationControl

def classify(error,phase):
    code=getattr(error,'code',None)
    out={'outcome':'failure','retryable':False,'recovery_required':False,'phase':phase,'reason':code,'error_type':type(error).__name__}
    if isinstance(error,ProxyVerificationError):out['kind']='proxy_verification_error'
    elif isinstance(error,requests.RequestException):
        status=error.response.status_code if error.response is not None else None
        out.update(kind='browser_transport_error',http_status=status,retryable=phase.endswith('_get') and (status is None or status>=500))
        if status==409:
            try:message=str(error.response.json().get('error',''))
            except (ValueError,AttributeError):message=''
            out['browser_error_message']=message[:240]
            if message.startswith(('Unknown or stale snapshot reference','Target is not visible and enabled','Click target moved','Click target became obscured','Typing target is not editable')):
                out.update(kind='interaction_unverified',retryable=False)
    elif isinstance(error,InteractionError):out['kind']='interaction_unverified'
    elif isinstance(error,KeyboardInterrupt):out['kind']='interrupted'
    elif isinstance(error,EatStreetError):
        out['kind']=('source_auth_error' if code=='source_http_error' else 'unsupported_source' if code.startswith('unsupported') else
                     'fulfillment_unverified' if any(x in code for x in ('fulfillment','pickup','schedule','context')) else
                     'evidence_invalid' if any(x in code for x in ('damaged','receipt','expired')) else 'source_data_rejected')
    else:out['kind']='local_worker_error'
    return out

def scrape(args,client=None,*,browser_class=EatStreetBrowser):
    require_supported(args.order_mode);url=canonical_url(args.url);lifecycle.validate_age(args.max_age_hours)
    if args.detail_limit<1 or args.max_request_attempts<1:raise ValueError('Positive bounded detail limit/attempts required')
    output=Path(args.output)
    if output.parent.name!='pickup':output=output.parent/'pickup'/output.name
    run_id=args.run_id or uuid.uuid4().hex
    if not __import__('re').fullmatch(r'[A-Za-z0-9_-]+',run_id):raise ValueError('Invalid run ID')
    run_directory=output.parent/(output.stem+'-raw')/run_id
    report={'schema_version':1,'platform':'eatstreet','run_id':run_id,'source_url':url,'order_mode':'pickup',
            'requested_schedule':requested_schedule(args.pickup_at),'started_at':lifecycle.now(),'status':'running','complete':False}
    checkpoint=Path(str(output)+'.checkpoint.json');attempt_path=Path(str(output)+'.attempts.json')
    phase='checkpoint';browser=tab=catalog=None;cleaned=False;discovery_started=False;discovery=None
    pacing=Pacing({'request':args.request_delay,'retry':args.retry_delay})
    budget=EatStreetRunBudget(args.budget_file) if args.budget_file else None
    validation=ValidationControl(args)
    if args.context_probe_coleslaw and budget is None:raise EatStreetError('context_probe_requires_bounded_run')
    pacing.draw('request');pacing.draw('retry')
    with capture_lock(str(output)+'.lock'):
        if (run_directory/'attempt-report.json').exists():raise EatStreetError('duplicate_run_id')
        work=load_checkpoint(checkpoint,schema_version=1,fields={'entries':dict,'source_url':str}) or {
            'schema_version':1,'platform':'eatstreet','source_url':url,'order_mode':'pickup','entries':{},'attempt_history':[],'stages':[]}
        if work['source_url']!=url or work.get('order_mode')!='pickup':raise EatStreetError('checkpoint_identity_mismatch')
        # Upgrade legacy selection scopes from their ORIGINAL checkpoint
        # context before replacing the active context for a new request.
        if isinstance(work.get('selection',{}).get('context'),str) and work.get('context'):
            work['selection']['context']=copy.deepcopy(work['context'])
        if work.get('last_attempt'):work['attempt_history'].append(work['last_attempt'])
        def body_reference(body):
            content=body.encode('utf-8');checksum=hashlib.sha256(content).hexdigest()
            path=output.parent/(output.stem+'-raw')/'bodies'/(checksum+'.json')
            if path.exists():
                if path.read_bytes()!=content:raise EatStreetError('damaged_content_addressed_body')
                return {'path':str(path.resolve()),'sha256':checksum}
            return atomic_write(path,content)
        def save(label,value):
            if isinstance(value,dict) and isinstance(value.get('requested_url'),str) and isinstance(value.get('body'),str):
                value=copy.deepcopy(value);body=value.pop('body');reference=body_reference(body)
                value.update(source_body=reference,body_sha256=reference['sha256'],body_storage='content_addressed_utf8')
            return atomic_json(output.parent/(output.stem+'-raw')/run_id/(label+'-'+uuid.uuid4().hex[:8]+'.json'),value)
        def persist():
            work['last_attempt']=copy.deepcopy(report);atomic_json(checkpoint,work);atomic_json(attempt_path,report)
            atomic_json(run_directory/'attempt-report.json',report)
        def stage(name,operation,*,retry=False):
            nonlocal phase
            phase=name;report['phase']=name
            def attempt():
                try:return {'value':operation(),'diagnostic':{'outcome':'success','retryable':False,'recovery_required':False}}
                except (EatStreetError,requests.RequestException,InteractionError,ProxyVerificationError) as e:
                    d=classify(e,name);d['recovery_required']=bool(retry and d['retryable']);return {'error':e,'diagnostic':d}
            def record(packet,attempts):
                work['stages'].append({'run_id':run_id,'phase':name,'attempts':attempts});persist()
            result=run_capture(attempt,lambda x:x['diagnostic'],record,max_attempts=args.max_request_attempts if retry else 1,
                               pacing=pacing,recover=lambda _:browser is not None and browser.recover())
            if 'error' in result.value:raise result.value['error']
            return result.value['value']
        def cleanup():
            nonlocal cleaned
            try:
                if browser is not None and hasattr(browser,'cleanup_probe'):browser.cleanup_probe()
                if tab:client.close_tab(tab,strict=True)
            finally:client.close_session(strict=True)
            cleaned=True
        def observation(c,packet,phase_name,complete,reference,*,diagnostics=None):
            context=browser.context
            history=record_observation(str(output)+'.discovery-history.json',scope={'provider':'eatstreet','restaurant_id':context['restaurant_id'],
                'source_url':url,'order_mode':'pickup'},items=[{'item_id':i['id'],'category_ids':i['category_ids'],
                'fields':{'name':i['name'],'price_cents':i['price_cents']}} for i in c['items']] if c else [],
                categories={c['id']:c['name'] for c in c['categories']} if c else {},started_at=packet['started_at'],
                finished_at=packet['finished_at'],timezone=context['timezone'],context=context,complete=complete,
                stop_reason=phase_name,warnings=[] if complete else ['incomplete_or_unverified_context'],
                diagnostics={'run_id':run_id,'phase':phase_name,'evidence':reference,**(diagnostics or {})})
            return history['snapshots'][-1]['observation_id']
        persist()
        try:
            if client is None:
                client=CamoufoxRestClient(args.server,args.user,geo_mode=args.geo_mode)
                require_capture_proxy(client.proxy,'EatStreet capture')
                if os.environ.get('CAMOUFOX_PROXY_KIND',os.environ.get('CAMOFOX_PROXY_KIND')) not in ('static','datacenter'):
                    raise EatStreetError('proxy_configuration_datacenter_required')
                health=requests.get(args.server.rstrip('/')+'/health',timeout=10).json()
                if health.get('backend')!='official-camoufox' or health.get('headless') is not False:
                    raise EatStreetError('headed_official_backend_required')
            if not client.proxy:raise EatStreetError('proxy_configuration_required')
            if not client.health():raise EatStreetError('official_backend_unavailable')
            tab=stage('browser_open',lambda:client.open_tab(url,args.latitude,args.longitude,args.timezone))
            if not client.route_verified:raise EatStreetError('proxy_egress_unverified')
            backend=save('runtime',{'backend':'official-camoufox','egress':client.egress_evidence,'profile':args.user,'geo_mode':args.geo_mode})
            browser=browser_class(client,tab,url,expected_id=args.expected_restaurant_id,pickup_at=args.pickup_at,pacing=pacing,
                budget=budget,run_id=run_id,context_probe_coleslaw=args.context_probe_coleslaw,evidence=save)
            restaurant_packet=stage('restaurant_get',browser.prepare);restaurant_ref=save('restaurant',restaurant_packet)
            context=copy.deepcopy(browser.context);work['context']=context
            before=save('context-before',browser.observation())
            verified=lifecycle.read(before)['accepted'] is True
            if args.require_accepted or verified:
                stage('fulfillment_check',lambda:verify_fulfillment(context,lifecycle.read(before),lifecycle.read(before),
                      started_at=lifecycle.read(before)['observed_at'],finished_at=lifecycle.read(before)['observed_at']))
            work['fulfillment_verified']=verified
            discovery_started=True
            menu_packet=stage('menu_get',lambda:browser.get('menu'),retry=True);menu_ref=save('initial-menu',menu_packet)
            catalog=stage('catalog_parse',lambda:parse_catalog(response_body(menu_packet,endpoint(context,'menu'),'menu'),browser.restaurant))
            discovery=(catalog,menu_packet,menu_ref)
            work.update(inventory_reference=menu_ref,restaurant_reference=restaurant_ref)
            work['initial_observation']=observation(catalog,menu_packet,'initial' if verified else 'initial_preview',verified,menu_ref)
            results,rejected=lifecycle.scan(work,catalog,context,max_age_hours=args.max_age_hours) if verified else ({},[])
            work['reuse_rejections']=rejected;baseline=set(results)
            preview_details={}
            plan=lifecycle.select(work,catalog,results,requested=args.item_ids or [],count=args.per_category,mean=args.mean_per_category,seed=args.sample_seed,context=context)
            report['selected_keys']=plan['selected_keys'];persist() # committed before any option request
            by_id={i['id']:i for i in catalog['items']}
            for pid in plan['pending_keys'][:args.detail_limit]:
                active=work['entries'].setdefault(pid,{'history':[]});active.update(status='capturing',run_id=run_id);persist()
                b=save('detail-before',browser.observation())
                def selected_get():
                    validation.before_options()
                    return validation.options_packet(browser.get('options',pid),save)
                packet=stage('options_get',selected_get,retry=True);ref=save('options-'+pid,packet)
                a=save('detail-after',browser.observation())
                body=response_body(packet,endpoint(context,'options',pid),'options')
                normalized=stage('options_parse',lambda:parse_options(body,by_id[pid]))
                body_ref=body_reference(packet['body'])
                r=save('receipt-'+pid,{'kind':'eatstreet_detail','context':context,'product_id':pid,'binding':lifecycle.binding(by_id[pid]),
                    'restaurant':restaurant_ref,'inventory':menu_ref,'inventory_before':before,
                    'response':ref,'body':body_ref,'body_sha256':body_ref['sha256'],'before':b,'after':a,'normalized':normalized,
                    'acquisition':{'run_id':run_id,'profile':args.user,'egress':client.egress_evidence}})
                if not verified:
                    preview_details[pid]=r;active.update(status='preview',preview_receipt=r)
                    report['preview_supported_details']=sum(lifecycle.read(x)['normalized']['supported'] for x in preview_details.values());persist()
                    continue
                value=stage('receipt_validation',lambda:lifecycle.receipt(r,catalog,context,max_age_hours=args.max_age_hours))
                if active.get('receipt'):active['history'].append(active['receipt'])
                active.update(status='success',receipt=r);results[pid]=value;report['progress']=lifecycle.progress(catalog,work['selection'],results);persist()
                validation.after_receipt(pid)
            final=stage('menu_get',lambda:browser.get('menu'),retry=True);final_ref=save('final-menu',final)
            final_catalog=parse_catalog(response_body(final,endpoint(context,'menu'),'menu'),browser.restaurant)
            discovery=(final_catalog,final,final_ref)
            work['final_observation']=observation(final_catalog,final,'final' if verified else 'final_preview',verified,final_ref)
            after=save('context-after',browser.observation())
            if catalog['inventory_signature']!=final_catalog['inventory_signature']:raise EatStreetError('inventory_drift')
            if verified:verify_fulfillment(context,lifecycle.read(before),lifecycle.read(after),started_at=menu_packet['started_at'],finished_at=final['finished_at'])
            save('native-final',browser.state());atomic_write(output.parent/(output.stem+'-raw')/run_id/'native-final.png',client.screenshot(tab))
            stage('cleanup',cleanup)
            completion=lifecycle.progress(catalog,work['selection'],results)
            capture={'schema_version':1,'platform':'eatstreet','source_url':url,'order_mode':'pickup','context':context,
                'run':{'run_id':run_id,'started_at':report['started_at'],'finished_at':lifecycle.now(),'backend':'official-camoufox','proxy_verified':True,'cleanup_verified':True},
                'evidence':{'restaurant':restaurant_ref,'initial_menu':menu_ref,'final_menu':final_ref,'before':before,'after':after,'runtime':backend},
                'selection':copy.deepcopy(work['selection']),'receipts':{k:v['reference'] for k,v in results.items()},
                'preview_details':preview_details,'fulfillment_verified':verified,
                'completion':completion,'complete':completion['served_menu_complete'],'max_age_hours':args.max_age_hours,
                'status':'preview' if not verified else 'complete' if completion['served_menu_complete'] else 'partial','source_scope':'served_bulk_catalog','restaurant_coverage':False,
                'new_successful':len(set(results)-baseline)}
            normalized={k:v['normalized'] for k,v in results.items()} if verified else {k:lifecycle.read(v)['normalized'] for k,v in preview_details.items()}
            capture.update(raw_menu(catalog,normalized,fulfillment_verified=verified))
            stage('publication_validation',lambda:lifecycle.validate_publication(capture,run_id=run_id))
            immutable=save('publication',capture);atomic_json(output,capture)
            report.update(status=capture['status'],complete=capture['complete'],capture=immutable,progress=completion,finished_at=lifecycle.now())
            work['status']=report['status'];persist();return capture
        except BaseException as error:
            report.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',diagnostic=classify(error,phase),finished_at=lifecycle.now(),complete=False)
            work['status']=report['status']
            if browser:
                try:
                    if getattr(browser,'last_response',None) is not None:
                        report['failed_attempt_response']=save('failed-attempt-source-response',browser.last_response)
                    ref=save('failed-native',browser.state());report['native_evidence']=ref
                    atomic_write(output.parent/(output.stem+'-raw')/run_id/'failure.png',client.screenshot(tab))
                    if browser.context and discovery is not None:
                        observed,packet,source=discovery
                        observation(observed,packet,'incomplete',False,source,
                            diagnostics={'failed_at':report['finished_at'],'failed_phase':phase,'failed_native':ref})
                except Exception as e:report['failure_evidence_error']=type(e).__name__
            for e in work['entries'].values():
                if e.get('run_id')==run_id and e.get('status')=='capturing':e['status']=report['status']
            persist();raise
        finally:
            if not cleaned and client is not None:
                try:cleanup();report['cleanup_verified']=True
                except Exception as error:report['cleanup_error']=type(error).__name__
                persist()

def parser():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('url');p.add_argument('output',type=Path)
    p.add_argument('--user',required=True);p.add_argument('--run-id');p.add_argument('--order-mode',default='pickup')
    p.add_argument('--expected-restaurant-id');p.add_argument('--pickup-at');p.add_argument('--item-ids',nargs='+')
    p.add_argument('--require-accepted',action='store_true',help='fail instead of preserving a clearly unverified preview')
    p.add_argument('--budget-file',type=Path);p.add_argument('--context-probe-coleslaw',action='store_true',help='explicit bounded-run-only temporary anonymous context probe; not default')
    p.add_argument('--detail-limit',type=int,default=1);p.add_argument('--per-category',type=int);p.add_argument('--mean-per-category',type=float);p.add_argument('--sample-seed',type=int)
    p.add_argument('--max-age-hours',type=float,default=24);p.add_argument('--max-request-attempts',type=int,default=2);p.add_argument('--retry-delay',type=float,nargs=2,default=(3,6))
    p.add_argument('--request-delay',type=float,nargs=2,default=(1,2))
    p.add_argument('--server',default='http://localhost:9377');p.add_argument('--geo-mode',choices=('proxy-locked','explicit-wins'),default='proxy-locked')
    p.add_argument('--latitude',type=float,default=42.2703);p.add_argument('--longitude',type=float,default=-83.1608);p.add_argument('--timezone',default='America/Detroit')
    return p

def main():
    signal.signal(signal.SIGTERM,lambda *_:(_ for _ in ()).throw(KeyboardInterrupt()))
    try:scrape(parser().parse_args())
    except KeyboardInterrupt:return 130
    except (ValueError,RuntimeError,OSError,requests.RequestException) as e:print(type(e).__name__+': '+str(getattr(e,'code','capture_failed')));return 2
    return 0

if __name__=='__main__':raise SystemExit(main())
