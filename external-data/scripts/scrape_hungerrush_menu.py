#!/usr/bin/env python3
"""Bounded, resumable HungerRush partial-capability capture, pickup preview only."""
from copy import deepcopy
from datetime import datetime,timezone
import argparse
import json
import os
import re
import random
import math
from pathlib import Path
import signal
import uuid
import requests
from camoufox_rest_client import CamoufoxRestClient,ProxyVerificationError
from scrape_network_policy import require_capture_proxy
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing,run_capture
from menu_capture_storage import atomic_json,atomic_write,capture_lock,load_checkpoint
from menu_detail_queue import plan_batch,sample_categories,resume_batch
from hungerrush_contract import *
from hungerrush_data import parse_category,parse_detail
from hungerrush_browser import HungerRushBrowser,scrub
import hungerrush_capture_storage as storage
import hungerrush_category_acquisition as category_acquisition

def classify(error,phase):
    kind=getattr(error,'code',type(error).__name__);status=getattr(error,'status',None)
    if isinstance(error,requests.RequestException)and error.response is not None:status=error.response.status_code
    if isinstance(error,requests.HTTPError)and getattr(error,'native_action',False):kind='native_action_unverified'
    retry=phase.endswith('_get')and (kind=='source_http_error'and status is not None and 500<=status<600 or isinstance(error,requests.RequestException)and(error.response is None or 500<=error.response.status_code<600))
    return {'outcome':'failure','kind':kind,'phase':phase,'retryable':bool(retry),'recovery_required':False,'http_status':status,'error_type':type(error).__name__}

def scrape(args,client=None,*,browser_class=HungerRushBrowser):
    require_supported(mode=args.order_mode,capability=args.capability);canonical_url(args.url);storage.validate_age(args.max_age_hours)
    if not args.category or args.category_limit<1 or len(args.category)>args.category_limit:raise HungerRushError('explicit_category_bounds_required')
    if args.get_limit<0:raise HungerRushError('invalid_source_get_budget')
    if args.mean_per_category is not None and args.per_category is not None:raise HungerRushError('ambiguous_sampling_policy')
    if args.mean_per_category is not None and(not math.isfinite(args.mean_per_category)or args.mean_per_category<=0):raise HungerRushError('invalid_sampling_mean')
    if args.per_category is not None and args.per_category<1:raise HungerRushError('invalid_sampling_count')
    if args.detail_limit<1 or args.max_request_attempts<1:raise HungerRushError('positive_detail_and_attempt_limits_required')
    output=Path(args.output);output.parent.mkdir(parents=True,exist_ok=True)
    if output.parent.name=='delivery':raise HungerRushError('unsupported_order_mode')
    run_id=args.run_id or uuid.uuid4().hex
    if not isinstance(run_id,str)or not re.fullmatch(r'[A-Za-z0-9_-]+',run_id):raise HungerRushError('invalid_run_id')
    checkpoint=str(output)+'.checkpoint.json';attempts=str(output)+'.attempts.json'
    report={'schema_version':1,'platform':'hungerrush','run_id':run_id,'source_url':canonical_url(args.url),'order_mode':'pickup','requested_time':args.pickup_at,'started_at':storage.now(),'status':'running','complete':False}
    pacing=Pacing({'request':args.request_delay,'retry':args.retry_delay});pacing.draw('request');pacing.draw('retry')
    tab=browser=work=None;cleaned=False;phase='checkpoint';items=[];initial={};evidence={};ctx=None;owned=client is None
    with capture_lock(str(output)+'.lock'):
        def persist():
            if work is not None:work['last_attempt']=deepcopy(report);atomic_json(checkpoint,work)
            atomic_json(attempts,report)
        def save(label,value):return storage.artifact(output,label,scrub(value),run_id)
        def stage(name,operation,retry=False):
            nonlocal phase
            phase=name;report['phase']=name;persist()
            def attempt():
                try:return {'value':operation(),'diagnostic':{'outcome':'success','retryable':False,'recovery_required':False}}
                except (ValueError,requests.RequestException,InteractionError,ProxyVerificationError)as e:return {'error':e,'diagnostic':classify(e,name)}
            def record(v,diagnostics):work.setdefault('stages',[]).append({'run_id':run_id,'phase':name,'diagnostics':diagnostics});persist()
            result=run_capture(attempt,lambda v:v['diagnostic'],record,max_attempts=args.max_request_attempts if retry else 1,pacing=pacing)
            if 'error'in result.value:raise result.value['error']
            return result.value['value']
        def cleanup():
            nonlocal cleaned
            errors=[]
            if tab is not None:
                try:client.close_tab(tab,strict=True)
                except Exception as e:errors.append(type(e).__name__)
            if client is not None:
                try:client.close_session(strict=True)
                except Exception as e:errors.append(type(e).__name__)
            cleaned=True
            report['cleanup_verified']=not errors
            if errors:report['cleanup_errors']=errors;raise HungerRushError('cleanup_failed')
        try:
            work=load_checkpoint(checkpoint)or {'schema_version':1,'platform':'hungerrush','source_url':canonical_url(args.url),'units':{},'selection':{},'stages':[]}
            if work.get('platform')!='hungerrush'or work['source_url']!=canonical_url(args.url):raise HungerRushError('checkpoint_identity_mismatch')
            persist();client=client or CamoufoxRestClient(args.server,args.user or'hungerrush-'+run_id,geo_mode=args.geo_mode)
            def preflight():
                require_capture_proxy(client.proxy,'HungerRush website capture')
                if args.proxy_kind not in ('static','datacenter'):raise HungerRushError('datacenter_route_required')
                h=requests.get(args.server.rstrip('/')+'/health',timeout=10).json()if owned else {'backend':'official-camoufox','headless':False}
                if h.get('backend')!='official-camoufox'or h.get('headless')is not False:raise HungerRushError('headed_official_backend_required')
                return save('backend',h)
            evidence['backend']=stage('backend',preflight)
            tab=stage('open',lambda:client.open_tab(args.url,args.latitude,args.longitude,args.timezone))
            if not client.route_verified or not client.egress_evidence:raise HungerRushError('proxy_egress_unverified')
            evidence['egress']=save('egress',client.egress_evidence)
            browser=browser_class(client,tab,save,pacing);browser.get_limit=args.get_limit or(1+2*args.category_limit*args.max_request_attempts+args.detail_limit*args.max_request_attempts);proof=stage('carryout',lambda:browser.prepare(args.pickup_at));ctx=proof['context'];identity=proof['identity']
            if work.get('identity')and any(work['identity'][k]!=identity[k]for k in ('site_id','business_id','store_id','source_schema')):raise HungerRushError('source_identity_changed')
            for key in ('site_id','business_id','store_id'):
                if (expected:=getattr(args,'expected_'+key))is not None and expected!=identity[key]:raise HungerRushError('target_identity_mismatch')
            if args.expected_city and args.expected_city.lower()not in identity['native_location']['city_state_postal'].lower():raise HungerRushError('target_city_mismatch')
            work.update(identity=identity,context=ctx);evidence['setup']=save('setup',proof);persist()
            categories=[]
            shell=proof['native'];from hungerrush_data import parse_shell
            roster=parse_shell(shell['html'],shell['url'])['categories']
            for label in args.category:
                matches=[r for r in roster if r['label'].casefold()==label.casefold()or r['url']==label]
                if len(matches)!=1:raise HungerRushError('category_not_found')
                if 'Name='not in matches[0]['url']:raise HungerRushError('unsupported_category_roster_as_inventory')
                categories.append(matches[0]['url'])
            categories=list(dict.fromkeys(categories));work['category_scope']=categories
            roster_sig=storage.roster_signature(roster);acq=work.get('category_acquisition')
            if not(acq and acq.get('state')=='incomplete'and acq.get('context')==ctx and acq.get('roster_signature')==roster_sig and acq.get('categories')==categories):
                acq={'state':'incomplete','context':deepcopy(ctx),'roster_signature':roster_sig,'categories':categories,'phases':{'initial':{},'final':{}},'generation_id':run_id}
            work['category_acquisition']=acq;work['category_acquisitions']=acq['phases'];evidence['category_receipts']={};persist()
            def acquire(label):
                packets={};refs={};evidence[label]=refs;rows=acq['phases'][label];persist()
                for url in categories:
                    row=rows.get(url);packet=None
                    if row:
                        try:
                            packet,_=category_acquisition.validate(row,url=url,ctx=ctx,roster_signature=roster_sig,max_age_hours=args.max_age_hours,require_runtime=True)
                            report['reused_category_fragments']=report.get('reused_category_fragments',0)+1
                        except (OSError,ValueError,KeyError,TypeError)as rejected:
                            work.setdefault('category_reuse_rejections',[]).append({'url':url,'phase':label,'reason':getattr(rejected,'code',type(rejected).__name__)})
                    if packet is None:
                        packet,ref=stage(label+'_category_get',lambda:browser.get(url,'category'),True)
                        stage(label+'_category_parse',lambda:parse_category(packet,identity,url))
                        oid=category_acquisition.record_fragment(output,identity,ctx,url,packet,run_id,label)
                        row=category_acquisition.receipt(source=ref,url=url,ctx=ctx,run_id=run_id,phase=label,roster_signature=roster_sig,max_age_hours=args.max_age_hours,observation_id=oid,runtime_evidence={k:evidence[k]for k in ('backend','egress','setup')})
                        row['validated']=True;rows[url]=row;persist()
                    packets[url]=packet;refs[url]=row['source']
                current=storage.inventory(packets,identity);evidence['category_receipts'][label]=deepcopy(rows)
                evidence[label]=refs;persist();return current,packets
            items,initial=acquire('initial');work['inventory']={'items':items,'sources':deepcopy(evidence['initial']),'roster':roster};persist()
            good,rejected=storage.scan(work,items,ctx,max_age_hours=args.max_age_hours,clock=datetime.now(timezone.utc));work['reuse_rejections']=rejected
            tasks={detail_task(i,ctx)['key']:i for i in items}
            if args.item_id and not any(i['item_id']==args.item_id for i in items):raise HungerRushError('requested_item_not_found')
            if args.item_id and any(i['item_id']==args.item_id and not i['has_options']for i in items):raise HungerRushError('unsupported_safe_detail_for_optionless_item')
            candidates=[k for k,i in tasks.items()if i['has_options']and(not args.item_id or i['item_id']==args.item_id)]
            old_selection=work.get('selection',{});scope_key=category_acquisition.selection_scope(categories,args.item_id)
            previous=category_acquisition.compatible_selection(old_selection,scope_key,candidates)
            seed=args.sample_seed if args.sample_seed is not None else int(digest(run_id)[:16],16)
            def sample():
                if args.item_id or args.mean_per_category is None and args.per_category is None:return candidates
                groups={u:[k for k in candidates if u in tasks[k]['memberships']]for u in categories}
                return sample_categories(groups,good,mean=args.mean_per_category,count=args.per_category,rng=random.Random(seed))[0]
            selection=({'resumed':bool(previous),'previous_deferred_keys':previous.get('deferred_keys',[]),**resume_batch(candidates,tasks,good)}if args.item_id else plan_batch(tasks,good,sample,selected_keys=previous.get('selected_keys',[]),deferred_keys=previous.get('deferred_keys',[])))
            selection.update(scope_key=scope_key,mean_per_category=previous.get('mean_per_category',args.mean_per_category)if selection['resumed']else args.mean_per_category,per_category=previous.get('per_category',args.per_category)if selection['resumed']else args.per_category,sample_seed=previous.get('sample_seed',seed)if selection['resumed']else seed)
            work['selection']={**selection,'deferred_keys':previous.get('deferred_keys',[]),'pending_deferrals':selection['deferred_keys']};report['selected_keys']=selection['selected_keys'];persist() # Commit full selection before detail requests.
            if args.native_compare and candidates:
                native_key=selection['pending_keys'][0]if selection['pending_keys']else candidates[0]
                native_item=tasks[native_key]
                stage('native_item',lambda:browser.confirm_item(native_item));save('native-item-screenshot',{'image':atomic_write(Path(str(output)+'.raw')/('native-'+run_id+'.png'),client.screenshot(tab))})
            saved=0
            for key in selection['pending_keys']:
                if saved>=args.detail_limit:break
                item=tasks[key];report['task_key']=key;persist()
                if not item['has_options']:continue
                packet,ref=stage('detail_get',lambda:browser.get(browser.detail_url(item),'detail',item['item_id']),True)
                evidence.setdefault('detail_acquisitions',[]).append(ref);persist()
                parsed=stage('detail_parse',lambda:parse_detail(packet,identity,item))
                work['units'][key]={'source':ref,'task':detail_task(item,ctx),'context':deepcopy(ctx),'parser_version':PARSER_VERSION,'detail':parsed,'acquired_run_id':run_id,'max_age_hours':args.max_age_hours,'item_binding':deepcopy(item),'acquisition_inventory':deepcopy(evidence['initial']),'acquisition_category_receipts':deepcopy(evidence['category_receipts']['initial']),'acquisition_roster_signature':roster_sig}
                if parsed['coverage']['observed_controls']:good[key]=parsed
                else:report.setdefault('capability_limits',[]).append({'kind':'unsupported_controls','task_key':key})
                saved+=1;report['saved_details']=saved;persist()
            cutoff=max([storage.instant(p['finished_at'])for p in initial.values()]+[storage.instant(storage.read(u['source'])['finished_at'])for k,u in work['units'].items()if k in good or u.get('acquired_run_id')==run_id])
            for url,row in list(acq['phases']['final'].items()):
                if storage.instant(storage.read(row['source'])['started_at'])<cutoff:
                    del acq['phases']['final'][url];report['discarded_preceding_final_fragments']=report.get('discarded_preceding_final_fragments',0)+1
            persist()
            final,final_packets=acquire('final')
            final_native=browser.checked_state();evidence['final_setup']=save('final-setup',final_native)
            current_roster=parse_shell(final_native['html'],identity['source_url'])['categories']
            if storage.signature(items)!=storage.signature(final)or storage.roster_signature(roster)!=storage.roster_signature(current_roster):raise HungerRushError('inventory_drift')
            if old_selection.get('selected_keys')and not previous:
                work.setdefault('batch_history',[]).append({'selection':old_selection,'retired_at':storage.now(),'reason':'requested_scope_changed','completed':False,'run_id':run_id})
            if not selection['resumed']and previous.get('selected_keys'):
                work.setdefault('batch_history',[]).append({'selection':previous,'retired_at':storage.now(),'deferred_keys':selection['previous_deferred_keys'],'run_id':run_id})
            work['selection']=selection;work['inventory']['bookends_validated']=True;acq['state']='validated';persist()
            stage('cleanup',cleanup)
            good,rejected=storage.scan(work,items,ctx,max_age_hours=args.max_age_hours,clock=datetime.now(timezone.utc));work['reuse_rejections']=rejected
            completion=completion_summary(catalog_complete=True,inventory_keys=[k for k,i in tasks.items()if i['has_options']],successful_keys=list(good),latest_attempt_valid=True,context_verified=False,selected_keys=selection['selected_keys'],deferred_keys=selection['deferred_keys'])
            run={'run_id':run_id,'started_at':report['started_at'],'finished_at':storage.now(),'backend_verified':True,'egress_verified':True,'cleanup_verified':True,'profile':client.user_id}
            value={'schema_version':1,'platform':'hungerrush','source_schema':SOURCE_SCHEMA,'parser_version':PARSER_VERSION,'source_url':identity['source_url'],'context':ctx,
                   'request_scope':{'categories':sorted(args.category),'item_id':args.item_id},'capability':PARTIAL_CAPABILITY,'category_scope':categories,'bounded_scope':True,'status':'complete'if completion['complete']else'partial','complete':completion['complete'],
                   'result':items,'units':{k:work['units'][k]for k in good},'selected_keys':selection['selected_keys'],'deferred_keys':selection['deferred_keys'],'completion':completion,'capture_run':run,'evidence':evidence,
                   'sampling_policy':{k:selection[k]for k in ('mean_per_category','per_category','sample_seed')},'reused_category_fragments':report.get('reused_category_fragments',0),'catalog_only_item_ids':[i['item_id']for i in items if not i['has_options']],'max_age_hours':args.max_age_hours,'limits':['pickup_preview_no_accepted_time','numeric_additive_charges_unsupported','broader_rules_uninterpreted','bounded_category_scope']}
            storage.validate_publication(value,max_age_hours=args.max_age_hours,requested_time=args.pickup_at)
            reference=save('publication',value);atomic_json(output,value);work.setdefault('captures',[]).append(reference)
            report.update(status=value['status'],complete=value['complete'],finished_at=storage.now(),publication=reference,progress=completion);work['status']=value['status'];persist()
            storage.validate_publication(value,output=output,max_age_hours=args.max_age_hours,requested_time=args.pickup_at)
            return value
        except BaseException as e:
            if work is not None and getattr(e,'code',None)in ('inventory_drift','category_roster_drift'):work.get('category_acquisition',{})['state']='invalidated'
            report.update(status='interrupted'if isinstance(e,KeyboardInterrupt)else'failed',complete=False,finished_at=storage.now(),diagnostic=classify(e,phase))
            if browser is not None and ctx is not None:
                try:
                    observed={u:storage.read(r['source'])for phase_rows in work.get('category_acquisitions',{}).values()for u,r in phase_rows.items()if r.get('validated')and r.get('run_id')==run_id}
                    observed_items=storage.inventory(observed,ctx['identity'])if observed else items
                    storage.record(output,ctx['identity'],ctx,observed_items,observed or initial,run_id,'incomplete')
                except Exception as h:report['history_error']=type(h).__name__
            if browser is not None:
                try:save('failed-native',browser.state());report['screenshot']=atomic_write(Path(str(output)+'.raw')/('failed-'+run_id+'.png'),client.screenshot(tab))
                except Exception as h:report['failure_evidence_error']=type(h).__name__
            persist();raise
        finally:
            if not cleaned and client is not None:
                try:cleanup()
                except Exception as e:report['cleanup_error']=type(e).__name__
                persist()

def parser():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('url');p.add_argument('output',type=Path)
    p.add_argument('--mean-per-category',type=float);p.add_argument('--per-category',type=int);p.add_argument('--sample-seed',type=int);p.add_argument('--category',action='append',required=True);p.add_argument('--category-limit',type=int,default=1);p.add_argument('--detail-limit',type=int,default=1);p.add_argument('--item-id')
    p.add_argument('--expected-site-id');p.add_argument('--expected-business-id');p.add_argument('--expected-store-id');p.add_argument('--expected-city');p.add_argument('--capability',default=PARTIAL_CAPABILITY);p.add_argument('--order-mode',default='pickup');p.add_argument('--pickup-at');p.add_argument('--native-compare',action='store_true')
    p.add_argument('--get-limit',type=int,default=0,help='explicit safe source GET budget; zero derives a bounded maximum from category/detail/attempt limits');p.add_argument('--max-age-hours',type=float,default=24);p.add_argument('--max-request-attempts',type=int,default=2)
    p.add_argument('--request-delay',nargs=2,type=float,default=(1.,2.));p.add_argument('--retry-delay',nargs=2,type=float,default=(3.,6.))
    p.add_argument('--server',default='http://localhost:9377');p.add_argument('--user');p.add_argument('--run-id');p.add_argument('--geo-mode',default='proxy-locked')
    p.add_argument('--proxy-kind',default=os.environ.get('CAMOUFOX_PROXY_KIND',os.environ.get('CAMOFOX_PROXY_KIND')))
    p.add_argument('--latitude',type=float,default=42.21);p.add_argument('--longitude',type=float,default=-83.15);p.add_argument('--timezone',default='America/Detroit');return p

def main():
    def interrupted(*_):raise KeyboardInterrupt
    signal.signal(signal.SIGTERM,interrupted)
    try:scrape(parser().parse_args());return 0
    except KeyboardInterrupt:return 130
    except Exception as e:print(json.dumps({'error':getattr(e,'code',type(e).__name__)}),flush=True);return 1
if __name__=='__main__':raise SystemExit(main())
