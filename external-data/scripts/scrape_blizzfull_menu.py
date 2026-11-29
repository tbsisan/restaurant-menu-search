#!/usr/bin/env python3
"""Bounded Blizzfull pickup worker; shared storage/queue/history/recovery."""
import argparse,copy,json,os,signal,uuid
from pathlib import Path
import requests
from blizzfull_contract import *
from blizzfull_data import *
from blizzfull_browser import BlizzfullBrowser
from blizzfull_validation_control import ValidationControl
import blizzfull_lifecycle as life
from camoufox_rest_client import CamoufoxRestClient,ProxyVerificationError
from menu_capture_storage import atomic_json,atomic_write,capture_lock,load_checkpoint
from menu_capture_control import Pacing,run_capture
from menu_browser_interactions import InteractionError
from menu_observation_history import record_observation
from scrape_network_policy import require_capture_proxy

def classify(error,phase):
    code=getattr(error,'code',None);d={'kind':'local_worker_error','reason':code,'phase':phase,'outcome':'failure','retryable':False,'recovery_required':False,'error_type':type(error).__name__,'injected':getattr(error,'injected',False)}
    if isinstance(error,ProxyVerificationError):d['kind']='proxy_verification_error'
    elif isinstance(error,requests.RequestException):
        status=error.response.status_code if error.response is not None else None;d.update(kind='browser_transport_error',http_status=status,retryable=phase.endswith('_get') and (status is None or status>=500))
        if error.response is not None:
            try:d['browser_message']=str(error.response.json().get('error',''))[:250]
            except (ValueError,AttributeError):pass
        if status==429:d.update(kind='browser_capacity_unavailable',retryable=False)
        if status==409:
            message=d.get('browser_message','')
            known=('Unknown or stale snapshot reference','Target is not visible and enabled','Click target moved','Click target became obscured','Typing target is not editable')
            d.update(kind='interaction_unverified' if message.startswith(known) else 'browser_configuration_error',retryable=False)
    elif isinstance(error,InteractionError):d['kind']='interaction_unverified'
    elif isinstance(error,KeyboardInterrupt):d['kind']='interrupted'
    elif isinstance(error,BlizzfullError):d['kind']='unsupported_source' if code.startswith('unsupported') or code=='source_application_error' else 'fulfillment_unverified' if any(t in code for t in ('fulfillment','native_','context')) else 'source_data_rejected'
    if code=='source_http_error':
        status=getattr(error,'http_status',None);d.update(kind='source_transport_error' if status and (status>=500 or status==429) else 'source_auth_error' if status in (401,403) else 'source_data_rejected',http_status=status,retryable=bool(phase.endswith('_get') and status and (status>=500 or status==429)))
    if type(error) is ValueError:d['local_message']=str(error)[:200]
    return d

def scrape(args,client=None,*,browser_class=BlizzfullBrowser):
    require_supported(args.order_mode,pickup_at=args.pickup_at);fresh(now(),args.max_age_hours)
    if args.detail_limit<1 or args.max_source_requests<3 or args.max_request_attempts<1:raise BlizzfullError('invalid_capture_limits')
    if not args.item_ids and args.per_category is None and args.mean_per_category is None:raise BlizzfullError('explicit_selection_required')
    url=canonical_url(args.url,allow_custom=args.custom_domain_verified);output=Path(args.output);rid=args.run_id or uuid.uuid4().hex
    if not re.fullmatch('[A-Za-z0-9_-]+',rid):raise BlizzfullError('invalid_run_id')
    cp=Path(str(output)+'.checkpoint.json');attempt_file=Path(str(output)+'.attempts.json');store=life.Store(output,rid);validation=ValidationControl(args.validation_control)
    report={'schema_version':1,'platform':'blizzfull','source_url':url,'order_mode':'pickup','run_id':rid,'started_at':now(),'status':'running','complete':False}
    pacing=Pacing({'request':args.request_delay,'retry':args.retry_delay});pacing.draw('request');pacing.draw('retry')
    browser=tab=catalog=None;phase='checkpoint';cleaned=False;observation_started=None
    with capture_lock(str(output)+'.lock'):
        work=load_checkpoint(cp,schema_version=1,fields={'entries':dict,'source_url':str}) or {'schema_version':1,'platform':'blizzfull','source_url':url,'entries':{},'attempt_history':[],'stages':[]}
        if work.get('platform')!='blizzfull' or work['source_url']!=url:raise BlizzfullError('checkpoint_identity_mismatch')
        if work.get('last_attempt'):work['attempt_history'].append(work['last_attempt'])
        def persist():
            work['last_attempt']=copy.deepcopy(report);atomic_json(cp,work);atomic_json(attempt_file,report);atomic_json(store.root/rid/'attempt-report.json',report)
        def stage(name,op,retry=False):
            nonlocal phase
            phase=name;report['phase']=name
            def attempt():
                try:return {'value':op(),'diagnostic':{'outcome':'success','retryable':False,'recovery_required':False}}
                except (BlizzfullError,requests.RequestException,ProxyVerificationError,InteractionError) as e:return {'error':e,'diagnostic':classify(e,name)}
            def checkpoint(p,diagnostics):work['stages'].append({'run_id':rid,'phase':name,'attempts':diagnostics});persist()
            result=run_capture(attempt,lambda p:p['diagnostic'],checkpoint,max_attempts=args.max_request_attempts if retry else 1,pacing=pacing)
            if 'error' in result.value:raise result.value['error']
            return result.value['value']
        def cleanup():
            nonlocal cleaned
            if browser:browser.close_owned_dialog()
            if tab:client.close_tab(tab,strict=True)
            client.close_session(strict=True);cleaned=True
        def observe(cat,packet,label,complete):
            c=browser.context
            return record_observation(str(output)+'.discovery-history.json',scope={'provider':'blizzfull','restaurant_id':c['restaurant_id']+'/'+c['location_id'],'source_url':url,'order_mode':'pickup'},items=[{'item_id':i['id'],'category_ids':i['category_ids'],'fields':{'name':i['name'],'price_cents':i['price_cents'],'capture_eligible':i['capture_eligible'],'inactive':i['flags'].get('inactive'),'stock':i['flags'].get('stock')}} for i in cat['items']] if cat else [],categories={x['id']:x['name'] for x in cat['categories']} if cat else {},started_at=packet['started_at'],finished_at=packet['finished_at'],timezone=c['timezone'],context=c,complete=complete,stop_reason=label,warnings=cat['warnings'] if cat else ['incomplete_discovery'],diagnostics={'run_id':rid,'phase':label})
        persist()
        try:
            if client is None:
                client=CamoufoxRestClient(args.server,args.user);require_capture_proxy(client.proxy,'Blizzfull capture')
                if os.environ.get('CAMOUFOX_PROXY_KIND',os.environ.get('CAMOFOX_PROXY_KIND')) not in ('static','datacenter'):raise BlizzfullError('datacenter_proxy_required')
                health=requests.get(args.server.rstrip('/')+'/health',timeout=10).json()
                if health.get('backend')!='official-camoufox' or health.get('headless') is not False:raise BlizzfullError('official_headed_backend_required')
            if not client.proxy or not client.health():raise BlizzfullError('official_proxied_backend_required')
            tab=stage('browser_open',lambda:client.open_tab(url+'?orderType=take-out',42.28,-83.2,'America/Detroit'))
            if not client.route_verified:raise BlizzfullError('proxy_egress_unverified')
            runtime=store.save('runtime',{'backend':'official-camoufox','profile':args.user,'egress':client.egress_evidence})
            browser=browser_class(client,tab,url,restaurant_id=args.expected_restaurant_id,location_id=args.expected_location_id,pickup_at=args.pickup_at,pacing=pacing,save=store.save,max_requests=args.max_source_requests,custom_domain_verified=args.custom_domain_verified)
            stage('native_prepare',browser.prepare);context=browser.context;work['context']=context
            before=store.save('before-inventory',browser.observation())
            if life.read(before)['accepted'] is not True:raise BlizzfullError('fulfillment_unverified')
            observation_started=now();initial=stage('catalog_get',lambda:browser.get('catalog'),True);initial_ref=browser.last_reference;catalog=life.catalog_from_packet(initial,context);work['inventory_reference']=initial_ref;observe(catalog,initial,'initial',not catalog['warnings'])
            results,rejections=life.scan(work,catalog,context,args.max_age_hours);work['reuse_rejections']=rejections;baseline=set(results)
            plan=life.select(work,catalog,context,results,requested=args.item_ids or (),count=args.per_category,mean=args.mean_per_category,seed=args.sample_seed);report['progress']=life.progress(catalog,work['selection'],results);persist();by_id={i['id']:i for i in catalog['items']}
            for pid in plan['pending_keys'][:args.detail_limit]:
                b=store.save('before-'+pid,browser.observation())
                def detail_get():validation.before(pid);return browser.get('detail',pid)
                packet=stage('detail_get',detail_get,True);ref=browser.last_reference;packet=validation.response(packet,ref,store.save);a=store.save('after-'+pid,browser.observation())
                try:d=parse_detail(response_json(packet,detail_url(context,pid)),by_id[pid])
                except BlizzfullError as e:e.injected=packet.get('validation_injected',False);raise
                verify_fulfillment(context,life.read(b),life.read(a),started_at=packet['started_at'],finished_at=packet['finished_at'])
                r=store.save('receipt-'+pid,{'kind':'blizzfull_detail','context':context,'product_id':pid,'binding':binding(by_id[pid]),'inventory':initial_ref,'inventory_before':before,'response':ref,'before':b,'after':a,'normalized':d,'max_age_hours':args.max_age_hours,'acquisition':{'run_id':rid,'profile':args.user,'egress':client.egress_evidence}});entry=work['entries'].setdefault(pid,{'history':[]})
                if not d['supported']:
                    entry.update(status='unsupported',rejected=r);persist();raise BlizzfullError('unsupported_detail_rules')
                checked=life.receipt(r,catalog,context,args.max_age_hours)
                if entry.get('receipt'):entry['history'].append(entry['receipt'])
                entry.update(status='success',receipt=r);results[pid]=checked;report['progress']=life.progress(catalog,work['selection'],results);persist();validation.after(pid,r)
            final=stage('catalog_get',lambda:browser.get('catalog'),True);final_ref=browser.last_reference;last=life.catalog_from_packet(final,context);observe(last,final,'final',not last['warnings']);after=store.save('after-inventory',browser.observation())
            if last['inventory_signature']!=catalog['inventory_signature']:raise BlizzfullError('inventory_drift')
            verify_fulfillment(context,life.read(before),life.read(after),started_at=initial['started_at'],finished_at=final['finished_at'])
            store.save('native-final',browser.state());atomic_write(store.root/rid/'native-final.png',client.screenshot(tab));stage('cleanup',cleanup);completion=life.progress(catalog,work['selection'],results)
            cap={'schema_version':1,'platform':'blizzfull','source_url':url,'order_mode':'pickup','context':context,'run':{'run_id':rid,'started_at':report['started_at'],'finished_at':now(),'backend':'official-camoufox','proxy_verified':True,'cleanup_verified':True},'evidence':{'initial':initial_ref,'final':final_ref,'before':before,'after':after,'runtime':runtime},'selection':copy.deepcopy(work['selection']),'receipts':{k:v['reference'] for k,v in results.items()},'completion':completion,'complete':completion['served_menu_complete'],'max_age_hours':args.max_age_hours,'status':'complete' if completion['served_menu_complete'] else 'partial','new_successful':len(set(results)-baseline),**raw_menu(catalog,{k:v['normalized'] for k,v in results.items()})}
            stage('publication_validation',lambda:life.validate_publication(cap));atomic_json(output,cap);capture_ref=store.save('publication',cap);report.update(status=cap['status'],complete=cap['complete'],progress=completion,capture=capture_ref,source_requests=browser.requests,finished_at=now(),cleanup_verified=True);persist();return cap
        except BaseException as e:
            report.update(status='interrupted' if isinstance(e,KeyboardInterrupt) else 'failed',complete=False,diagnostic=classify(e,phase),finished_at=now(),source_requests=browser.requests if browser else 0)
            if browser and tab:
                try:store.save('failure-native',browser.state());atomic_write(store.root/rid/'failure-native.png',client.screenshot(tab))
                except Exception:pass
            if browser and browser.context and observation_started:
                try:observe(catalog,{'started_at':observation_started,'finished_at':now()},'incomplete',False)
                except Exception as h:report['history_error_type']=type(h).__name__
            raise
        finally:
            if not cleaned and client is not None:
                try:cleanup()
                except Exception as e:report['cleanup_error_type']=type(e).__name__
            report['cleanup_verified']=cleaned;persist()

def parser():
    p=argparse.ArgumentParser(__doc__);p.add_argument('url');p.add_argument('output',type=Path);p.add_argument('--user',required=True);p.add_argument('--run-id');p.add_argument('--expected-restaurant-id',type=identifier);p.add_argument('--expected-location-id',type=identifier);p.add_argument('--item-ids',nargs='+',type=identifier);p.add_argument('--custom-domain-verified',action='store_true');p.add_argument('--order-mode',default='pickup');p.add_argument('--pickup-at');p.add_argument('--server',default='http://localhost:9377');p.add_argument('--detail-limit',type=int,default=1);p.add_argument('--max-age-hours',type=float,default=24);p.add_argument('--max-source-requests',type=int,default=8);p.add_argument('--max-request-attempts',type=int,default=2);p.add_argument('--request-delay',type=float,nargs=2,default=(1,2));p.add_argument('--retry-delay',type=float,nargs=2,default=(3,6));p.add_argument('--per-category',type=int);p.add_argument('--mean-per-category',type=float);p.add_argument('--sample-seed',type=int);p.add_argument('--validation-control',type=Path);return p

def main():
    signal.signal(signal.SIGTERM,lambda *_:(_ for _ in ()).throw(KeyboardInterrupt()))
    try:c=scrape(parser().parse_args());print(json.dumps({'status':c['status'],'completion':c['completion']}));return 0
    except KeyboardInterrupt:return 130
    except Exception as e:print(json.dumps({'error':getattr(e,'code',type(e).__name__)}));return 2
if __name__=='__main__':raise SystemExit(main())
