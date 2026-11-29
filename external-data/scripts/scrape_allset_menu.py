#!/usr/bin/env python3
"""Bounded Allset pickup detail worker using shared runtime/storage/queues."""
import argparse,copy,json,os,signal,uuid
from pathlib import Path
import requests
from allset_contract import *
from allset_data import parse_catalog,parse_detail,binding,raw_menu,observation_items
from allset_browser import AllsetBrowser
import allset_lifecycle as life
from camoufox_rest_client import CamoufoxRestClient,ProxyVerificationError
from menu_capture_storage import atomic_json,atomic_write,capture_lock,load_checkpoint
from menu_capture_control import Pacing,run_capture
from menu_browser_interactions import InteractionError
from menu_observation_history import record_observation
from scrape_network_policy import require_capture_proxy
from allset_validation_control import ValidationControl

def classify(error,phase):
    code=getattr(error,'code',None);d={'kind':'local_worker_error','reason':code,'phase':phase,'outcome':'failure','retryable':False,'recovery_required':False,'error_type':type(error).__name__}
    if isinstance(error,ProxyVerificationError):d['kind']='proxy_verification_error'
    elif isinstance(error,requests.RequestException):
        status=error.response.status_code if error.response is not None else None
        d.update(kind='browser_transport_error',http_status=status,retryable=phase.endswith('_query') and (status is None or status>=500))
        if error.response is not None:
            try:d['browser_message']=str(error.response.json().get('error',''))[:350]
            except (ValueError,AttributeError):pass
        if status==429:d.update(kind='browser_capacity_unavailable',retryable=False)
        if status==409:
            message=d.get('browser_message','')
            known=('Unknown or stale snapshot reference','Target is not visible and enabled','Click target moved','Click target became obscured','Typing target is not editable')
            d.update(kind='interaction_unverified' if message.startswith(known) else 'browser_configuration_error',retryable=False)
    elif isinstance(error,InteractionError):d['kind']='interaction_unverified'
    elif isinstance(error,KeyboardInterrupt):d['kind']='interrupted'
    elif isinstance(error,AllsetError):d['kind']='unsupported_source' if code.startswith('unsupported') or code in ('source_graphql_error','incomplete_result_total') else 'fulfillment_unverified' if any(t in code for t in ('fulfillment','native_','context')) else 'source_data_rejected'
    if code=='source_http_error':
        status=getattr(error,'http_status',None);d.update(kind='source_transport_error' if status and (status>=500 or status==429) else 'source_auth_error' if status in (401,403) else 'source_data_rejected',http_status=status,retryable=bool(phase.endswith('_query') and status and (status>=500 or status==429)))
    d['injected']=getattr(error,'injected',False)
    return d

def scrape(args,client=None,*,browser_class=AllsetBrowser):
    require_supported(args.order_mode,pickup_at=args.pickup_at);fresh(now(),args.max_age_hours)
    if not 1<=args.detail_limit or not 1<=args.max_request_attempts or args.max_source_requests<3:raise AllsetError('invalid_capture_limits')
    if not args.item_ids and args.per_category is None and args.mean_per_category is None:raise AllsetError('explicit_selection_required')
    output=Path(args.output);rid=args.run_id or uuid.uuid4().hex
    if not __import__('re').fullmatch('[A-Za-z0-9_-]+',rid):raise AllsetError('invalid_run_id')
    validation=ValidationControl(args.validation_control)
    url=canonical_url(args.url);cp=Path(str(output)+'.checkpoint.json');attempt_file=Path(str(output)+'.attempts.json');store=life.Store(output,rid)
    report={'schema_version':1,'platform':'allset','source_url':url,'order_mode':'pickup','run_id':rid,'started_at':now(),'status':'running','complete':False}
    pacing=Pacing({'request':args.request_delay,'retry':args.retry_delay});pacing.draw('request');pacing.draw('retry')
    tab=browser=catalog=None;phase='checkpoint';cleaned=False;observation_started=None
    with capture_lock(str(output)+'.lock'):
        if (store.root/rid/'attempt-report.json').exists():raise AllsetError('duplicate_run_id')
        work=load_checkpoint(cp,schema_version=1,fields={'entries':dict,'source_url':str}) or {'schema_version':1,'platform':'allset','source_url':url,'menu_id':args.menu_id,'entries':{},'attempt_history':[],'stages':[]}
        if work.get('platform')!='allset' or work['source_url']!=url or work['menu_id']!=args.menu_id:raise AllsetError('checkpoint_identity_mismatch')
        if work.get('last_attempt'):work['attempt_history'].append(work['last_attempt'])
        def persist():
            work['last_attempt']=copy.deepcopy(report);atomic_json(cp,work);atomic_json(attempt_file,report);atomic_json(store.root/rid/'attempt-report.json',report)
        def stage(name,operation,retry=False):
            nonlocal phase
            phase=name;report['phase']=phase
            def attempt():
                try:return {'value':operation(),'diagnostic':{'outcome':'success','retryable':False,'recovery_required':False}}
                except (AllsetError,requests.RequestException,InteractionError,ProxyVerificationError) as e:return {'error':e,'diagnostic':classify(e,name)}
            def checkpoint(packet,diagnostics):work['stages'].append({'run_id':rid,'phase':name,'attempts':diagnostics});persist()
            result=run_capture(attempt,lambda p:p['diagnostic'],checkpoint,max_attempts=args.max_request_attempts if retry else 1,pacing=pacing)
            if 'error' in result.value:raise result.value['error']
            return result.value['value']
        def cleanup():
            nonlocal cleaned
            if tab:client.close_tab(tab,strict=True)
            client.close_session(strict=True);cleaned=True
        def observe(cat,packet,label,complete,evidence_ref=None):
            return record_observation(str(output)+'.discovery-history.json',scope={'provider':'allset','restaurant_id':browser.context['restaurant_id'],'source_url':url,'order_mode':'pickup'},
                items=observation_items(cat) if cat else [],categories={c['id']:c['name'] for c in cat['categories']} if cat else {},started_at=packet['started_at'],finished_at=packet['finished_at'],timezone=browser.context['timezone'],context=browser.context,complete=complete,stop_reason=label,warnings=[] if complete else ['incomplete_discovery'],diagnostics={'run_id':rid,'phase':label,'inventory_evidence':evidence_ref})
        persist()
        try:
            if client is None:
                client=CamoufoxRestClient(args.server,args.user);require_capture_proxy(client.proxy,'Allset capture')
                if os.environ.get('CAMOUFOX_PROXY_KIND',os.environ.get('CAMOFOX_PROXY_KIND')) not in ('static','datacenter'):raise AllsetError('proxy_configuration_datacenter_required')
                health=requests.get(args.server.rstrip('/')+'/health',timeout=10).json()
                if health.get('backend')!='official-camoufox' or health.get('headless') is not False:raise AllsetError('headed_official_backend_required')
            if not client.proxy or not client.health():raise AllsetError('official_proxied_backend_required')
            tab=stage('browser_open',lambda:client.open_tab(url,42.28,-83.2,'America/Detroit'))
            if not client.route_verified:raise AllsetError('proxy_egress_unverified')
            runtime=store.save('runtime',{'backend':'official-camoufox','egress':client.egress_evidence,'profile':args.user})
            browser=browser_class(client,tab,url,restaurant_id=args.expected_restaurant_id,menu_id=args.menu_id,pickup_at=args.pickup_at,pacing=pacing,save=store.save,max_requests=args.max_source_requests)
            browser.query_runner=lambda operation,ident:stage('bootstrap_query',lambda:browser.query(operation,ident),True)
            stage('native_prepare',browser.prepare);context=browser.context;work['context']=context
            before=store.save('before-inventory',stage('fulfillment_before',browser.observation))
            if life.read(before)['accepted'] is not True:raise AllsetError('fulfillment_unverified')
            observation_started=now()
            initial=stage('catalog_query',lambda:browser.query('GetMenusByRestaurantId',context['restaurant_id']),True);initial_ref=browser.last_reference
            catalog=parse_catalog(response_body(initial,'GetMenusByRestaurantId',context['restaurant_id']),context['restaurant_id'],context['menu_id']);browser.catalog=catalog
            initial_after=store.save('after-initial-inventory',browser.observation())
            verify_fulfillment(context,life.read(before),life.read(initial_after),started_at=initial['started_at'],finished_at=initial['finished_at'])
            work['inventory_reference']=initial_ref;observe(catalog,initial,'initial',True,initial_ref)
            results,rejected=life.scan(work,catalog,context,args.max_age_hours);work['reuse_rejections']=rejected;baseline=set(results)
            plan=life.select(work,catalog,context,results,requested=args.item_ids or (),count=args.per_category,mean=args.mean_per_category,seed=args.sample_seed)
            report['progress']=life.progress(catalog,work['selection'],results);persist()
            by_id={i['id']:i for i in catalog['items']}
            for pid in plan['pending_keys'][:args.detail_limit]:
                def detail_query():
                    validation.before_detail(pid)
                    return browser.query('GetProductById',pid)
                b=store.save('before-'+pid,browser.observation());packet=stage('detail_query',detail_query,True);ref=browser.last_reference
                packet=validation.response(packet,ref,store.save)
                a=store.save('after-'+pid,browser.observation())
                try:d=parse_detail(response_body(packet,'GetProductById',pid),by_id[pid])
                except AllsetError as error:
                    error.injected=packet.get('validation_injected',False);raise
                verify_fulfillment(context,life.read(b),life.read(a),started_at=packet['started_at'],finished_at=packet['finished_at'])
                r=store.save('receipt-'+pid,{'kind':'allset_detail','context':context,'product_id':pid,'binding':binding(by_id[pid]),'inventory':initial_ref,'inventory_before':before,'response':ref,'before':b,'after':a,'normalized':d,'max_age_hours':args.max_age_hours,'acquisition':{'run_id':rid,'profile':args.user,'egress':client.egress_evidence}})
                entry=work['entries'].setdefault(pid,{'history':[]})
                if not d['supported']:
                    entry.update(status='unsupported',rejected=r);persist();raise AllsetError('unsupported_detail_rules')
                checked=life.receipt(r,catalog,context,args.max_age_hours)
                if entry.get('receipt'):entry['history'].append(entry['receipt'])
                entry.update(status='success',receipt=r);results[pid]=checked;report['progress']=life.progress(catalog,work['selection'],results);persist();validation.after_receipt(pid,r)
            final=stage('catalog_query',lambda:browser.query('GetMenusByRestaurantId',context['restaurant_id']),True);final_ref=browser.last_reference
            final_cat=parse_catalog(response_body(final,'GetMenusByRestaurantId',context['restaurant_id']),context['restaurant_id'],context['menu_id'])
            after=store.save('after-inventory',browser.observation())
            if final_cat['inventory_signature']!=catalog['inventory_signature']:raise AllsetError('inventory_drift')
            verify_fulfillment(context,life.read(before),life.read(after),started_at=initial['started_at'],finished_at=final['finished_at'])
            observe(final_cat,final,'final',True,final_ref)
            store.save('native-final',browser.state());atomic_write(store.root/rid/'native-final.png',client.screenshot(tab));stage('cleanup',cleanup)
            progress=life.progress(catalog,work['selection'],results)
            capture={'schema_version':1,'platform':'allset','source_url':url,'order_mode':'pickup','context':context,'restaurant':life.read(before)['native']['restaurant'],'run':{'run_id':rid,'started_at':report['started_at'],'finished_at':now(),'backend':'official-camoufox','proxy_verified':True,'cleanup_verified':True},'evidence':{'initial':initial_ref,'final':final_ref,'before':before,'after':after,'runtime':runtime},'selection':copy.deepcopy(work['selection']),'receipts':{k:v['reference'] for k,v in results.items()},'completion':progress,'complete':progress['served_menu_complete'],'status':'complete' if progress['served_menu_complete'] else 'partial','max_age_hours':args.max_age_hours,'new_successful':len(set(results)-baseline),**raw_menu(catalog,{k:v['normalized'] for k,v in results.items()})}
            stage('publication_validation',lambda:life.validate_publication(capture));atomic_json(output,capture);capture_ref=store.save('publication',capture)
            report.update(status=capture['status'],complete=capture['complete'],capture=capture_ref,progress=progress,source_requests=browser.requests,finished_at=now(),cleanup_verified=True);persist();return capture
        except BaseException as e:
            d=classify(e,phase);report.update(status='interrupted' if isinstance(e,KeyboardInterrupt) else 'failed',complete=False,diagnostic=d,finished_at=now(),source_requests=browser.requests if browser else 0)
            if browser and tab:
                try:
                    store.save('failure-native',browser.state());atomic_write(store.root/rid/'failure-native.png',client.screenshot(tab))
                except Exception:pass
            if browser and browser.context:
                try:observe(catalog or browser.catalog,{'started_at':observation_started or report['started_at'],'finished_at':now()},'incomplete',False,work.get('inventory_reference'))
                except Exception as history_error:report['history_error_type']=type(history_error).__name__
            raise
        finally:
            if not cleaned and client is not None:
                try:cleanup()
                except Exception as e:report['cleanup_error_type']=type(e).__name__
            report['cleanup_verified']=cleaned;persist()

def parser():
    p=argparse.ArgumentParser(__doc__);p.add_argument('url');p.add_argument('output',type=Path)
    p.add_argument('--user',required=True);p.add_argument('--menu-id',required=True,type=identifier);p.add_argument('--expected-restaurant-id',type=identifier);p.add_argument('--item-ids',nargs='+',type=identifier)
    p.add_argument('--validation-control',type=Path);p.add_argument('--order-mode',default='pickup');p.add_argument('--pickup-at');p.add_argument('--server',default='http://localhost:9377');p.add_argument('--run-id')
    p.add_argument('--detail-limit',type=int,default=1);p.add_argument('--max-age-hours',type=float,default=24);p.add_argument('--max-source-requests',type=int,default=8);p.add_argument('--max-request-attempts',type=int,default=2)
    p.add_argument('--request-delay',type=float,nargs=2,default=(1,2));p.add_argument('--retry-delay',type=float,nargs=2,default=(3,6));p.add_argument('--per-category',type=int);p.add_argument('--mean-per-category',type=float);p.add_argument('--sample-seed',type=int)
    return p

def main():
    signal.signal(signal.SIGTERM,lambda *_:(_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        c=scrape(parser().parse_args());print(json.dumps({'status':c['status'],'completion':c['completion']}));return 0
    except KeyboardInterrupt:return 130
    except Exception as e:print(json.dumps({'error':getattr(e,'code',type(e).__name__)}));return 2
if __name__=='__main__':raise SystemExit(main())
