"""Shared-runtime persistent AppFront acquisition after validated inventory gates."""
from copy import deepcopy
from collections import Counter
from datetime import datetime,timezone
import json
from pathlib import Path
import uuid
from urllib.parse import urlencode,urlsplit

import requests

from appfront_contract import AppFrontError,SOURCE_SCHEMA,digest,origin,instant
from appfront_data import parse_directory,parse_catalog,parse_detail,INTERPRETATION_VERSION
from appfront_browser import AppFrontBrowser
from appfront_capture_storage import artifact,now,read,observe,validate_packet
from appfront_inventory_receipts import validate_inventory_document
from appfront_lifecycle import (validate_age,scan,select,summarize,task,compatibility,product_signature,validate_batch_publication)
from camoufox_rest_client import CamoufoxRestClient
from menu_capture_control import Pacing,run_capture
from menu_capture_storage import atomic_json,atomic_write,load_checkpoint,capture_lock
from menu_virtualized_discovery import Observation,discover_static
from scrape_network_policy import require_capture_proxy


def capture(args,client=None,*,browser_class=AppFrontBrowser):
    from scrape_appfront_menu import classify
    # The caller's requested scope is durable; shared products are keyed without it.
    scope=args.scope if args.scope!='explicit_items'else'explicit_items'if args.item_id or args.item_ids else'ordinary_menu'
    validate_age(args.max_age_hours)
    if args.max_request_attempts<1:raise ValueError('Attempts must be positive')
    if args.detail_limit<0:raise ValueError('Detail limit must be nonnegative')
    if not args.item_id and not args.item_ids and args.mean_per_category is None and args.per_category is None:raise AppFrontError('batch_selection_policy_required')
    output=Path(args.output);run_id=args.run_id or uuid.uuid4().hex;tab=None;opened=False;closed=False;current=None;phase='checkpoint';work=None
    pacing=Pacing({'request':args.request_delay,'retry':args.retry_delay})
    pacing.draw('request');pacing.draw('retry')
    evidence={};report={'schema_version':1,'platform':'appfront','workflow_version':2,'source_url':origin(args.url),'branch_id':args.branch_id,
        'order_mode':'pickup','run_id':run_id,'started_at':now(),'status':'running','complete':False,'progress':{'successful':0}}
    save=lambda label,value:artifact(output,label,value,run_id)
    with capture_lock(str(output)+'.lock'):
        def persist():
            if work is not None:
                work.update(last_attempt=deepcopy(report),current_evidence=deepcopy(evidence));atomic_json(str(output)+'.checkpoint.json',work)
            atomic_json(str(output)+'.attempts.json',report)
        def stage(name,operation,*,retry=False):
            nonlocal phase
            phase=name;report['phase']=name;persist()
            def attempt():
                try:return {'value':operation(),'diagnostic':{'outcome':'success','retryable':False}}
                except (AppFrontError,requests.RequestException)as error:return {'error':error,'diagnostic':classify(error,name)}
            def record(packet,diagnostics):
                work['stages'].append({'phase':name,'run_id':run_id,'attempts':diagnostics});persist()
            result=run_capture(attempt,lambda p:p['diagnostic'],record,max_attempts=args.max_request_attempts if retry else 1,pacing=pacing)
            if'error'in result.value:raise result.value['error']
            return result.value['value']
        try:
            work=load_checkpoint(str(output)+'.checkpoint.json',schema_version=1)or{'schema_version':1,'platform':'appfront','source_url':origin(args.url),
                'branch_id':args.branch_id,'units':{},'captures':[],'stages':[]}
            if work.get('platform')!='appfront'or work.get('source_url')!=origin(args.url)or work.get('branch_id')!=args.branch_id:raise AppFrontError('checkpoint_identity_mismatch')
            if any(s.get('run_id')==run_id for s in work['stages']):raise AppFrontError('run_id_reused')
            persist();client=client or CamoufoxRestClient(args.server,args.user or'appfront-batch-'+run_id,geo_mode=args.geo_mode)
            require_capture_proxy(client.proxy,'AppFront persistent capture')
            if args.proxy_kind not in ('static','datacenter'):raise AppFrontError('datacenter_route_required')
            health=client.test_health if getattr(client,'test_health',None)else requests.get(args.server.rstrip('/')+'/health',timeout=10).json()
            if health.get('backend')!='official-camoufox'or health.get('headless')is not False:raise AppFrontError('official_headed_backend_required')
            url=origin(args.url)+'/order/?'+urlencode({'branchId':args.branch_id,'branchName':args.branch_name or'','servingOptionType':'pickup'})
            opened=True;tab=stage('open',lambda:client.open_tab(url,args.latitude,args.longitude,args.timezone))
            if client.route_verified is not True or not client.egress_evidence:raise AppFrontError('proxy_egress_unverified')
            evidence['runtime']=save('runtime',{'backend':'official-camoufox','headless':False,'egress':client.egress_evidence})
            browser=browser_class(client,tab,save,pacing,source_url=args.url);stage('native_ready',browser.wait)
            def source(label,url,identity=None,schedule=None):
                packet=stage(label+'_get',lambda:browser.get(url,identity,schedule or{}),retry=True)
                reference=save(label,packet);validate_packet(packet);evidence[label]=reference;persist();return packet
            directory=source('directory',origin(args.url)+'/shared-data.json')
            identity=parse_directory(directory['body'],source_url=directory['requested_url'],branch_id=args.branch_id,
                expected_name=args.branch_name,expected_address=args.branch_address)
            if work.get('identity')and any(work['identity'].get(k)!=identity.get(k)for k in ('business_id','branch_id','address','pos_inner_menu_id','serving_option_id')):raise AppFrontError('checkpoint_identity_changed')
            schedule,native=stage('native_pickup',lambda:browser.prepare(identity,requested=args.pickup_at))
            if schedule['kind']=='preview':raise AppFrontError('preview_cannot_plan_complete_discovery_batch')
            context={k:identity[k]for k in ('source_origin','business_id','branch_id','pos_inner_menu_id','serving_option_id','timezone')}
            context.update(source_schema=SOURCE_SCHEMA,order_mode='pickup',scope=scope,schedule=schedule)
            work.update(identity=identity,context=context,workflow_version=2);report.update(context=context,context_verified=True)
            evidence['setup']=save('setup',{'context':context,'identity':identity,'native':native,'actions':browser.actions});persist()
            first=source('initial_catalog',browser.url(identity),identity,schedule);validate_packet(first,context)
            current=parse_catalog(first['body'],context,request_url=first['requested_url'])
            observe(output,current,evidence['initial_catalog'],first,run_id,'initial')
            resources=browser.resources()if hasattr(browser,'resources')else client.evaluate(tab,"performance.getEntriesByType('resource').map(r=>r.name).filter(u=>/best-sellers\\.json|appfront\\.ai/.test(u))")
            evidence['resources']=save('resources',resources)
            bestseller=next((u for u in resources if urlsplit(u).path=='/best-sellers.json'and origin(u)==origin(args.url)),None)
            if not bestseller:raise AppFrontError('popularity_resource_not_observed')
            source('best_sellers',bestseller,identity,schedule)
            origins={urlsplit(u).scheme+'://'+urlsplit(u).netloc for u in resources if(urlsplit(u).hostname or'').endswith('.appfront.ai')and'/BeengoWebService/rest/'in u}
            if len(origins)!=1:raise AppFrontError('availability_origin_not_observed')
            source('availability',origins.pop()+'/BeengoWebService/rest/BusinessService/getBranchesAvailability?businessId='+identity['business_id'],identity,schedule)
            frames=[]
            def mounted():
                state=browser.state();frames.append(save('native-frame',state));return Observation(state['cards'],{'url':state['url']})
            discovered=discover_static(mounted,lambda card:card.get('occurrence_id')or(card['sectionId'],card['name'],card.get('text')),
                max_observations=4,min_observations=3,stable_frames=2,timeout_s=15,settle=lambda:pacing.pause('request'))
            evidence['discovery']=save('native-discovery',{'items':discovered.items,'state':discovered.progress,'frames':frames})
            final=source('final_catalog',browser.url(identity),identity,schedule);validate_packet(final,context)
            state=browser.state();evidence['native_final']=save('native-final',state)
            document={'schema_version':1,'platform':'appfront','kind':'inventory_validation_evidence','run_id':run_id,'context':context,
                'identity':identity,'evidence':deepcopy(evidence),'inventory_version':current['inventory_version'],'interpretation_version':INTERPRETATION_VERSION}
            inventory=stage('inventory_validation',lambda:validate_inventory_document(document,max_age_hours=args.max_age_hours))
            evidence['inventory']=save('inventory-evidence',document);work['inventory']=evidence['inventory'];persist()
            results,rejected=scan(work,inventory,max_age_hours=args.max_age_hours)
            initial_rejections=deepcopy(rejected);work['reuse_rejections']=initial_rejections
            if rejected:work.setdefault('reuse_rejection_history',[]).append({'run_id':run_id,'observed_at':now(),
                'phase':'before_reacquisition','rejections':deepcopy(rejected)})
            baseline={k for k,v in results.items()if v['supported']};work['baseline_keys']=sorted(baseline)
            plan,mapping=select(work,inventory,results,scope=scope,requested_ids=args.item_ids or([args.item_id]if args.item_id else[]),
                mean=args.mean_per_category,count=args.per_category,seed=args.sample_seed)
            report['progress']=summarize(inventory,work['selection'],results,scope=scope,latest_attempt_valid=False);persist()
            count=0
            for key in plan['pending_keys']:
                if args.detail_limit and count>=args.detail_limit:break
                ident=mapping[key]['item_id'];report['current_task_key']=key;persist()
                packet=source('detail_'+ident,browser.url(identity,ident),identity,schedule);validate_packet(packet,context,ident)
                parsed=parse_detail(packet['body'],inventory['catalog'],ident,request_url=packet['requested_url'])
                if key in work['units']:
                    work.setdefault('unit_history',[]).append({'task_key':key,'unit':deepcopy(work['units'][key]),
                        'reason':'reacquired_after_incompatible_or_stale_evidence'})
                work['units'][key]={'unit_version':2,'run_id':run_id,'item_id':ident,'task':mapping[key]['task'],'packet':evidence['detail_'+ident],
                    'inventory':evidence['inventory'],'runtime':evidence['runtime'],'status':'success'if parsed['detail_supported']else'unsupported',
                    'max_age_hours':args.max_age_hours,
                    'compatibility':compatibility(inventory),'product_signature':product_signature(inventory['catalog']['products'][ident]),'acquired_at':packet['finished_at']}
                count+=1;persist()
                results,rejected=scan(work,inventory,max_age_hours=args.max_age_hours)
                work['reuse_rejections']=list({(r['task_key'],r['reason']):r for r in[*initial_rejections,*rejected]}.values())
                report['progress']=summarize(inventory,work['selection'],results,scope=scope,latest_attempt_valid=False);persist()
            post=source('post_catalog',browser.url(identity),identity,schedule);validate_packet(post,context)
            post_catalog=parse_catalog(post['body'],context,request_url=post['requested_url'])
            if post_catalog['inventory_version']!=inventory['catalog']['inventory_version']:raise AppFrontError('inventory_changed_during_capture')
            state=browser.state();evidence['post_native']=save('post-native',state)
            mounted_key=lambda rows:Counter((r['sectionId'],r['name'],r.get('text'))for r in rows)
            if mounted_key(state['cards'])!=mounted_key(inventory['native']['cards']):raise AppFrontError('native_inventory_changed')
            atomic_write(str(output)+'.png',client.screenshot(tab));atomic_write(str(output)+'.txt',state.get('text','').encode())
            client.close_tab(tab,strict=True);tab=None;client.close_session(strict=True);closed=True
            observe(output,post_catalog,evidence['post_catalog'],post,run_id,'final',inventory=inventory)
            summary=summarize(inventory,work['selection'],results,scope=scope)
            receipts={k:work['units'][k]for k in results}
            value={'schema_version':1,'workflow_version':2,'platform':'appfront','interpretation_version':INTERPRETATION_VERSION,'source_url':origin(args.url),
                'identity':identity,'context':context,'inventory_evidence':evidence['inventory'],'inventory_version':current['inventory_version'],
                'products':current['products'],'result':current['result'],'offers':inventory['evaluation']['offers'],'popularity':inventory['popularity'],
                'coverage':inventory['gate'],'selection':deepcopy(work['selection']),'detail_receipts':receipts,'details':{v['item_id']:v['detail']for v in results.values()},
                'completion':summary,'complete':summary['complete'],'status':'complete'if summary['complete']else'partial','evidence':evidence,
                'capture_run':{'run_id':run_id,'started_at':report['started_at'],'finished_at':now(),'backend':'official-camoufox','proxy_verified':True,'cleanup_verified':True}}
            validate_batch_publication(value,max_age_hours=args.max_age_hours);atomic_json(output,value)
            report.update(status=value['status'],complete=value['complete'],progress=summary,successful=len(results),new_successful=len({k for k,v in results.items()if v['supported']}-baseline),
                finished_at=now(),cleanup_verified=True)
            work['captures'].append({'run_id':run_id,'output':str(output),'status':value['status']});persist();return value
        except BaseException as error:
            report.update(status='interrupted'if isinstance(error,KeyboardInterrupt)else'failed',finished_at=now(),diagnostic=classify(error,phase));persist()
            if current is not None and evidence.get('initial_catalog'):
                reference=evidence['initial_catalog'];packet=read(reference,run_id)
                observe(output,current,reference,packet,run_id,'incomplete',warning=report['diagnostic']['kind'],failed_at=report['finished_at'])
            raise
        finally:
            if opened and not closed:
                try:
                    if tab:client.close_tab(tab,strict=True)
                    client.close_session(strict=True);report['cleanup_verified']=True
                except Exception:report['cleanup_verified']=False
                persist()
