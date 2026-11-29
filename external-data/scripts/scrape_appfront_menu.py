#!/usr/bin/env python3
"""Bounded AppFront Gatsby pickup worker with authenticated partial/preview output."""
from copy import deepcopy
import argparse
import json
import os
from pathlib import Path
import signal
import uuid
from urllib.parse import urlencode

import requests

from appfront_contract import AppFrontError, SOURCE_SCHEMA, completion, detail_task, origin, require_supported
from appfront_data import INTERPRETATION_VERSION,parse_directory, parse_catalog, parse_detail
from appfront_browser import AppFrontBrowser, AppFrontRequestError
from appfront_capture_storage import artifact, now, read,observe, validate_packet, validate_publication
from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, atomic_write, capture_lock, load_checkpoint
from scrape_network_policy import require_capture_proxy


def classify(error,phase):
    result={'outcome':'failure','phase':phase,'retryable':False,'error_type':type(error).__name__,'profile_health_effect':'neutral'}
    if isinstance(error,ProxyVerificationError):result['kind']='proxy_verification_error'
    elif isinstance(error,AppFrontRequestError):
        result.update(kind='source_rate_limited'if error.status==429 else'source_transport_error'if error.status>=500 else'source_application_error',
                      http_status=error.status,retryable=phase.endswith('_get')and error.status>=500,artifact=error.reference)
    elif isinstance(error,requests.RequestException):
        status=error.response.status_code if error.response is not None else None
        result.update(kind='browser_transport_error',http_status=status,retryable=phase.endswith('_get')and(status is None or 500<=status<600))
    elif isinstance(error,AppFrontError):
        result.update(kind='source_or_context_error',reason=error.code)
        if error.code in ('source_transport_error','source_rate_limited'):result.update(kind=error.code,retryable=phase.endswith('_get')and error.code=='source_transport_error')
    elif isinstance(error,KeyboardInterrupt):result['kind']='interrupted'
    else:result['kind']='worker_or_storage_error'
    return result


def scrape(args,client=None,*,browser_class=AppFrontBrowser):
    require_supported(order_mode=args.order_mode,scope=args.scope)
    if getattr(args,'batch',False):
        from appfront_batch_capture import capture
        return capture(args,client,browser_class=browser_class)
    if not args.item_id:raise AppFrontError('explicit_item_required_before_inventory_validation')
    if args.max_request_attempts<1:raise ValueError('Attempts must be positive')
    run_id=args.run_id or uuid.uuid4().hex;output=Path(args.output);phase='checkpoint';work=None;tab=None;browser=None;current=None
    pacing=Pacing({'request':args.request_delay,'retry':args.retry_delay});pacing.draw('request');pacing.draw('retry')
    report={'schema_version':1,'platform':'appfront','source_url':origin(args.url),'branch_id':args.branch_id,'order_mode':'pickup',
            'run_id':run_id,'started_at':now(),'status':'running','complete':False,'progress':{'successful':0}}
    evidence={'details':{}};cleanup=False;opened=False;current_reference=None;current_packet=None
    with capture_lock(str(output)+'.lock'):
        save=lambda label,value:artifact(output,label,value,run_id)
        def persist():
            if work is not None:
                work.update(last_attempt=deepcopy(report),current_evidence=deepcopy(evidence));atomic_json(str(output)+'.checkpoint.json',work)
            atomic_json(str(output)+'.attempts.json',report)
        def stage(name,operation,*,retry=False):
            nonlocal phase
            phase=name;report['phase']=phase;persist()
            def attempt():
                try:return {'value':operation(),'diagnostic':{'outcome':'success','retryable':False}}
                except (AppFrontError,requests.RequestException,ProxyVerificationError)as error:return {'error':error,'diagnostic':classify(error,name)}
            def record(packet,diagnostics):
                work.setdefault('stages',[]).append({'run_id':run_id,'phase':name,'attempts':diagnostics});persist()
            result=run_capture(attempt,lambda p:p['diagnostic'],record,max_attempts=args.max_request_attempts if retry else 1,pacing=pacing)
            if 'error'in result.value:raise result.value['error']
            return result.value['value']
        try:
            work=load_checkpoint(str(output)+'.checkpoint.json',schema_version=1)or{'schema_version':1,'platform':'appfront','source_url':origin(args.url),'branch_id':args.branch_id,'units':{},'captures':[],'stages':[]}
            if work.get('platform')!='appfront'or work.get('source_url')!=origin(args.url)or work.get('branch_id')!=args.branch_id:raise AppFrontError('checkpoint_identity_mismatch')
            if any(s.get('run_id')==run_id for s in work['stages']):raise AppFrontError('run_id_reused')
            persist();client=client or CamoufoxRestClient(args.server,args.user or 'appfront-'+run_id,geo_mode=args.geo_mode)
            require_capture_proxy(client.proxy,'AppFront website capture')
            if args.proxy_kind not in ('static','datacenter'):raise AppFrontError('datacenter_route_required')
            health=requests.get(args.server.rstrip('/')+'/health',timeout=10).json() if not getattr(client,'test_health',None) else client.test_health
            if health.get('backend')!='official-camoufox'or health.get('headless')is not False:raise AppFrontError('official_headed_backend_required')
            target_url=origin(args.url)+'/order/?'+urlencode({'branchId':args.branch_id,'branchName':args.branch_name or '', 'servingOptionType':'pickup'})
            opened=True;tab=stage('open',lambda:client.open_tab(target_url,args.latitude,args.longitude,args.timezone))
            if client.route_verified is not True or not client.egress_evidence:raise AppFrontError('proxy_egress_unverified')
            evidence['runtime']=save('runtime',{'backend':'official-camoufox','headless':False,'egress':client.egress_evidence})
            browser=browser_class(client,tab,save,pacing,source_url=args.url);stage('native_ready',browser.wait)
            directory=stage('directory_get',lambda:browser.get(origin(args.url)+'/shared-data.json',None,{}),retry=True)
            evidence['directory']=save('directory',directory);validate_packet(directory)
            identity=parse_directory(directory['body'],source_url=args.url,branch_id=args.branch_id,expected_name=args.branch_name,expected_address=args.branch_address)
            if work.get('identity')and any(work['identity'].get(k)!=identity.get(k)for k in ('source_origin','business_id','branch_id','address','pos_inner_menu_id','serving_option_id')):
                raise AppFrontError('checkpoint_identity_changed')
            schedule,native=stage('native_pickup',lambda:browser.prepare(identity,requested=args.pickup_at))
            context={k:identity[k]for k in ('source_origin','business_id','branch_id','pos_inner_menu_id','serving_option_id','timezone')}
            context.update(source_schema=SOURCE_SCHEMA,order_mode='pickup',scope=args.scope,schedule=schedule)
            evidence['setup']=save('setup',{'identity':identity,'context':context,'native':native,'actions':browser.actions})
            work.update(identity=identity,context=context);report.update(context=context,context_verified=schedule['kind']!='preview');persist()
            def catalog_read(label):
                nonlocal current,current_reference,current_packet
                packet=stage(label+'_catalog_get',lambda:browser.get(browser.url(identity),identity,schedule),retry=True)
                reference=save(label+'-catalog',packet);evidence[label+'_catalog']=reference
                validate_packet(packet,context,allow_preview=True);current=parse_catalog(packet['body'],context,request_url=packet['requested_url'])
                current_reference=reference;current_packet=packet
                pointer=observe(output,current,reference,packet,run_id,label)
                work.setdefault('observations',{})[label]=pointer;persist();return current
            initial=catalog_read('initial')
            if args.item_id not in initial['ordinary_item_ids'] and args.item_id not in initial['hidden_item_ids']:raise AppFrontError('selected_item_not_in_branch')
            task=detail_task(args.item_id,context)
            work['selection']={'context_key':task['context_key'],'selected_item_ids':[args.item_id],'task_keys':[task['key']], 'committed_at':now()};persist()
            packet=stage('item_detail_get',lambda:browser.get(browser.url(identity,args.item_id),identity,schedule),retry=True)
            reference=save('item-detail',packet);evidence['details'][args.item_id]=reference;validate_packet(packet,context,args.item_id,allow_preview=True)
            detail=parse_detail(packet['body'],initial,args.item_id,request_url=packet['requested_url'])
            work['units'][task['key']]={'run_id':run_id,'context':context,'task':task,'packet':reference,'status':'success'if detail['detail_supported']and schedule['kind']!='preview'else'partial',
                                      'acquired_at':packet['finished_at'],'inventory_version':initial['inventory_version']};persist()
            final=catalog_read('final')
            if initial['inventory_version']!=final['inventory_version']:raise AppFrontError('inventory_changed_during_capture')
            state=browser.state();evidence['native_final']=save('native-final',state)
            atomic_write(str(output)+'.png',client.screenshot(tab));atomic_write(str(output)+'.txt',state.get('text','').encode())
            client.close_tab(tab,strict=True);tab=None;client.close_session(strict=True);cleanup=True
            succeeded=[args.item_id]if detail['detail_supported']and schedule['kind']!='preview'else[]
            summary=completion(ordinary_ids=initial['ordinary_item_ids'],promotional_ids=[],selected_ids=[args.item_id],successful_ids=succeeded,
                               context_verified=schedule['kind']!='preview',latest_attempt_valid=True)
            value={'schema_version':1,'platform':'appfront','source_url':origin(args.url),'context':context,'identity':identity,
                   'interpretation_version':INTERPRETATION_VERSION,
                   'inventory_version':initial['inventory_version'],'products':initial['products'],'result':initial['result'],'offers':initial['offers'],
                   'details':{args.item_id:detail},'coverage':initial['coverage'],'completion':summary,'complete':False,
                   'status':'preview'if schedule['kind']=='preview'else'partial','evidence':evidence,'capture_run':{'run_id':run_id,
                   'started_at':report['started_at'],'finished_at':now(),'backend':'official-camoufox','proxy_verified':True,'cleanup_verified':True}}
            validate_publication(value,run_id=run_id);atomic_json(output,value)
            report.update(status=value['status'],complete=False,progress={'successful':len(succeeded),'saved_details':1},finished_at=now(),cleanup_verified=True)
            work['captures'].append({'run_id':run_id,'output':str(output),'status':report['status']});persist()
            return value
        except BaseException as error:
            report.update(status='interrupted'if isinstance(error,KeyboardInterrupt)else'failed',finished_at=now(),diagnostic=classify(error,phase));persist()
            if current is not None and current_reference is not None:
                observe(output,current,current_reference,current_packet,run_id,'incomplete',warning=report['diagnostic']['kind'],failed_at=report['finished_at'])
            raise
        finally:
            if opened and not cleanup:
                try:
                    if tab is not None:client.close_tab(tab,strict=True)
                    client.close_session(strict=True);report['cleanup_verified']=True
                except Exception:report['cleanup_verified']=False
                persist()


def parser():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('url');p.add_argument('output',type=Path)
    p.add_argument('--branch-id',required=True);p.add_argument('--branch-name');p.add_argument('--branch-address');p.add_argument('--item-id')
    p.add_argument('--item-ids',nargs='+');p.add_argument('--batch',action='store_true')
    selection=p.add_mutually_exclusive_group();selection.add_argument('--mean-per-category',type=float);selection.add_argument('--per-category',type=int)
    p.add_argument('--sample-seed',type=int);p.add_argument('--detail-limit',type=int,default=0);p.add_argument('--max-age-hours',type=float,default=24)
    p.add_argument('--order-mode',default='pickup');p.add_argument('--scope',default='explicit_items');p.add_argument('--pickup-at',default='asap')
    p.add_argument('--user');p.add_argument('--run-id');p.add_argument('--server',default='http://localhost:9377')
    p.add_argument('--proxy-kind',default=os.environ.get('CAMOUFOX_PROXY_KIND',os.environ.get('CAMOFOX_PROXY_KIND')))
    p.add_argument('--geo-mode',default='proxy-locked');p.add_argument('--latitude',type=float,default=42.1781199);p.add_argument('--longitude',type=float,default=-83.1898938)
    p.add_argument('--timezone',default='America/Detroit');p.add_argument('--request-delay',nargs=2,type=float,default=(1,2))
    p.add_argument('--retry-delay',nargs=2,type=float,default=(3,6));p.add_argument('--max-request-attempts',type=int,default=2)
    return p


def main():
    signal.signal(signal.SIGTERM,lambda *_:(_ for _ in ()).throw(KeyboardInterrupt()))
    args=parser().parse_args()
    try:
        value=scrape(args);print(json.dumps({'status':value['status'],'completion':value['completion']}));return 0
    except Exception as error:print(json.dumps({'error':type(error).__name__,'reason':getattr(error,'code',None)}));return 2


if __name__=='__main__':raise SystemExit(main())
