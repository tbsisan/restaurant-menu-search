#!/usr/bin/env python3
"""Resumable Cash App Local bulk worker using the shared official browser."""
from __future__ import annotations
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import signal
import uuid
import math
from zoneinfo import ZoneInfo
import requests
from camoufox_rest_client import CamoufoxRestClient,ProxyVerificationError
from cashapp_browser import CashAppBrowser, selection_from_state
from cashapp_contract import (CashAppError, canonical_url, context, identity, request_url,
    validate_request, fulfillment, completion, require_supported)
from cashapp_data import decode_packet, extract_catalog
from cashapp_runtime import (now, save_object, read_object, checked_capture, record_history,
    reconcile_interrupted_history, DEFAULT_MAX_AGE_HOURS)
from menu_capture_storage import atomic_json, load_checkpoint, capture_lock
from menu_capture_control import Pacing, run_capture
from scrape_network_policy import require_capture_proxy


def classify(error, phase):
    code = getattr(error, 'code', None) or ('browser_egress_unverified' if isinstance(error,ProxyVerificationError) else
        'interrupted' if isinstance(error, KeyboardInterrupt) else
        'browser_transport' if isinstance(error, requests.RequestException) else 'operation_failed')
    return {'kind': code, 'phase': phase, 'outcome': 'failure',
        'retryable': code in ('browser_transport', 'source_transient'), 'recovery_required': False,
        'error_type': type(error).__name__}


def sanitize_rejected_packet(value):
    import re
    packet=deepcopy(value)
    body=packet.get('body','')
    body=re.sub(r'''(?i)(\b(?:accessToken|csrfToken|access_token|csrf_token)\b["']?\s*[:=]\s*["'])[^"']+''',r'\1[REDACTED]',body)
    if body!=packet.get('body'):
        packet['body']=body;packet['sanitized_secret_fields']=True
    return packet


def capture(args, *, client_class=CamoufoxRestClient, browser_class=CashAppBrowser):
    require_supported(args.order_mode, args.requested_time)
    for key in ('page_size','location_page_size','max_request_attempts'):
        if type(getattr(args,key)) is not int or getattr(args,key)<1:raise CashAppError('invalid_worker_settings')
    if not math.isfinite(args.max_age_hours) or args.max_age_hours<=0:raise CashAppError('invalid_freshness_policy')
    for value,limit in ((args.latitude,90),(args.longitude,180)):
        if not math.isfinite(value) or not -limit<=value<=limit:raise CashAppError('invalid_geolocation')
    ZoneInfo(args.timezone)
    output = Path(args.output).resolve(); source_url = canonical_url(args.url)
    run_id = args.run_id or uuid.uuid4().hex
    report = {'schema_version': 1, 'platform': 'cashapp', 'source_url': source_url, 'order_mode': 'pickup',
        'run_id': run_id, 'started_at': now(), 'status': 'running', 'complete': False,
        'saved_units': 0, 'phase': 'initializing'}
    phase = 'initializing'; work = None; client = None; tab = None; browser = None; parsed = None; packet = None
    pacing = Pacing({'request': args.request_delay, 'retry': args.retry_delay})
    pacing.draw('request');pacing.draw('retry')
    def save(label, value): return save_object(output, value)
    def screenshot():
        from menu_capture_storage import atomic_write
        import hashlib
        body=client.screenshot(tab);key=hashlib.sha256(body).hexdigest()
        return atomic_write(Path(str(output)+'.artifacts')/(key+'.png'),body)
    def persist():
        report['phase'] = phase
        work['last_attempt'] = deepcopy(report)
        atomic_json(str(output) + '.checkpoint.json', work)
        atomic_json(str(output) + '.attempts.json', report)
    def cleanup():
        nonlocal tab
        if client is not None:
            if tab is not None: client.close_tab(tab, strict=True); tab = None
            client.close_session(strict=True)
        report['cleanup_verified'] = True
    with capture_lock(str(output) + '.lock'):
        work = load_checkpoint(str(output) + '.checkpoint.json', schema_version=1)
        if work is None: work = {'schema_version': 1, 'platform': 'cashapp', 'source_url': source_url, 'acquisitions': [], 'captures': []}
        if work.get('platform') != 'cashapp' or work.get('source_url') != source_url: raise CashAppError('checkpoint_identity_mismatch')
        reconcile_interrupted_history(output,work,max_age_hours=args.max_age_hours)
        persist()
        try:
            phase = 'backend'; persist()
            # This worker supports the observed US English fulfillment controls.
            # GeoIP can choose es-US on a US exit; use session-location so the
            # restaurant market context applies cleanly on warmed proxy-locked
            # fleet profiles while retaining the datacenter proxy/egress guard.
            client = client_class(args.server, args.user, geo_mode='session-location')
            require_capture_proxy(client.proxy, 'Cash App full bulk capture')
            if args.proxy_kind not in ('static', 'datacenter'): raise CashAppError('datacenter_proxy_required')
            health = requests.get(args.server.rstrip('/') + '/health', timeout=10).json() if client_class is CamoufoxRestClient else client.health_info
            if health.get('backend') != 'official-camoufox' or type(health.get('headless')) is not bool:
                raise CashAppError('official_backend_required')
            if getattr(args, 'require_headed', False) and health.get('headless') is not False:
                raise CashAppError('official_headed_backend_required')
            backend_ref = save('backend', {**{k:health[k] for k in ('backend','headless')},
                'requested_context':{'geo_mode':'session-location','locale':'en-US','timezone':args.timezone,
                    'geolocation':{'latitude':args.latitude,'longitude':args.longitude}}})
            phase = 'browser_open'; persist()
            tab = client.open_tab(args.url, args.latitude, args.longitude, args.timezone)
            if not client.route_verified or not client.egress_evidence: raise CashAppError('browser_egress_unverified')
            egress_ref = save('egress', client.egress_evidence)
            work['runtime_evidence']={'run_id':run_id,'backend':backend_ref,'egress':egress_ref};persist()
            browser = browser_class(client, tab, pacing)
            state = browser.ready()
            if canonical_url(state['url']) != source_url or state['profile']['cashtag'].lower() != source_url.rsplit('/',1)[1].lower(): raise CashAppError('identity_mismatch')
            brand = state['profile']['brand_token']; hint = args.expected_location_id
            if hint is None:
                import re
                match = re.search(r'/l/(CALL_[A-Za-z0-9_-]+)/pickup', args.url)
                hint = match[1] if match else None
            stub = {'order_mode':'pickup','requested_time':None,'currency':'USD','brand_token':brand,'location_token':hint}

            def fetch(url, label, envelope):
                nonlocal phase
                phase = label; persist()
                def attempt():
                    ref = None
                    try:
                        value = browser.get(url)
                        if value.get('status')!=200 or str(value.get('content_type','')).split(';')[0].lower()!='application/json':
                            value=sanitize_rejected_packet(value)
                        ref = save(label, value)
                        if value.get('status') in (408,429,500,502,503,504): raise CashAppError('source_transient')
                        decode_packet(value, envelope)
                        return {'value': value, 'reference': ref, 'diagnostic': {'outcome': 'success', 'retryable': False,'artifact':ref}}
                    except (CashAppError, requests.RequestException) as error:
                        return {'diagnostic': {**classify(error,phase),'artifact':ref}, 'reference':ref}
                def checkpoint(value, attempts):
                    work.setdefault('request_attempts', {})[label] = {'attempts': attempts, 'reference': value.get('reference')};persist()
                result = run_capture(attempt, lambda x: x['diagnostic'], checkpoint,
                    max_attempts=args.max_request_attempts, pacing=pacing)
                if result.stop_reason != 'success': raise CashAppError(result.attempts[-1]['kind'])
                return result.value['value'], result.value['reference']

            locations_packet, locations_ref = fetch(request_url(stub,'locations',args.location_page_size),'locations','nearby_locations')
            locations = decode_packet(locations_packet,'nearby_locations')
            if locations.get('page_info',{}).get('has_more') is not False: raise CashAppError('unsupported_location_pagination')
            candidates = [l for l in locations['local_locations'] if not hint or l['token'] == hint]
            if len(candidates) != 1: raise CashAppError('ambiguous_location')
            location = candidates[0]; ident = identity(source_url,brand,location,expected_location=hint); ctx = context(ident)
            if work.get('identity') and work['identity'] != ident: raise CashAppError('identity_changed')
            work['identity'] = ident; work['context'] = ctx; persist()
            phase = 'native_pickup'; persist()
            selection = browser.pickup(save,expected_location=ident['location_token'])
            native_screenshot=screenshot() if client_class is CamoufoxRestClient else None
            before = fulfillment(location, selection, observed_at=selection['observed_at'])
            filters_packet, filters_ref = fetch(request_url(ctx,'catalog/filters',args.page_size),'filters','filters')
            phase = 'catalog'; persist()
            packet, packet_ref = fetch(request_url(ctx,'catalog',args.page_size),'catalog','catalog')
            validate_request(packet['requested_url'],ctx,'catalog',args.page_size)
            acquisition = {'run_id':run_id,'packet':packet_ref,'identity':ident,'context':ctx,
                'acquired_at':packet['started_at'],'stage':'acquired','page_size':args.page_size,
                'runtime':{'backend':backend_ref,'egress':egress_ref}}
            work['acquisitions'].append(acquisition);report['saved_units'] = 1;persist()
            # A closed preview remains useful source work, but is never a done menu.
            phase = 'extraction'; persist()
            parsed = extract_catalog(packet['body']); parsed_ref = save('parsed',parsed)
            acquisition.update(stage='extracted', parsed=parsed_ref);persist()
            state_after = browser.state()
            selection_after = selection_from_state(selection['settings'],state_after)
            if state_after.get('bar') != selection.get('bar'): selection_after['asap_selected'] = False
            after = fulfillment(location,selection_after,observed_at=selection_after['observed_at'])
            native_ref = save('native',{'before':state,'selection':selection,'selection_after':selection_after,'after':state_after})
            proof_ref = save('proof',{'backend':backend_ref,'egress':egress_ref,'locations':locations_ref,
                'filters':filters_ref,'native':native_ref,'screenshot':native_screenshot})
            summary = completion(terminal=parsed['terminal'],graph_valid=True,nonempty=bool(parsed['items']),
                fulfillment_verified=before['accepted'] and after['accepted'],latest_attempt_valid=True,warnings=parsed['warnings'])
            phase = 'cleanup';persist();cleanup()
            result = {'schema_version':1,'platform':'cashapp','source_schema':'cashapp-local-catalog-v1',
                'source_url':source_url,'run_id':run_id,'identity':ident,'context':ctx,'proof':proof_ref,
                'catalog_packet':packet_ref,'parsed':parsed_ref,'page_size':args.page_size,'location_page_size':args.location_page_size,
                'status':'complete' if summary['complete'] else 'partial','complete':summary['complete'],
                'completion':summary,'fulfillment':before,'cleanup_verified':True,'published_at':now(),
                'coverage':parsed['counts'],'menu_sections':parsed['menu_sections'],
                'limits':['delivery','scheduled_pickup','pagination_beyond_observed_first_page','checkout_arithmetic','quantity_enforcement']}
            phase = 'validation';persist();checked_capture(result,max_age_hours=args.max_age_hours,require_headed=getattr(args,'require_headed',False))
            candidate_ref=save('capture',result)
            work['pending_publication']={'reference':candidate_ref,'run_id':run_id,'stage':'validated'}
            acquisition['stage']='validated';persist()
            record_history(output,ident,ctx,parsed,packet,run_id,summary['complete'])
            phase = 'publication';persist()
            ref = candidate_ref;atomic_json(output,result);work['captures'].append(ref)
            work['pending_publication']['stage']='published'
            acquisition['stage'] = 'published';work['status'] = result['status']
            report.update(status=result['status'],complete=result['complete'],finished_at=now(),capture=ref,
                successful=parsed['counts']['items'],stop_reason='scoped_menu_complete' if result['complete'] else 'preview_or_partial')
            persist();return result
        except BaseException as error:
            report.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',
                diagnostic=classify(error,phase),finished_at=now(),complete=False)
            work['status'] = report['status']
            if browser is not None:
                try:report['rejected_native_state']=save('rejected-native',browser.state())
                except Exception:pass
                if client_class is CamoufoxRestClient:
                    try:report['rejected_native_screenshot']=screenshot()
                    except Exception:pass
            try: cleanup()
            except Exception as cleanup_error: report['cleanup_error_type'] = type(cleanup_error).__name__
            persist(); raise


def parser():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('url');p.add_argument('output',type=Path)
    p.add_argument('--user',required=True);p.add_argument('--run-id');p.add_argument('--order-mode',default='pickup')
    p.add_argument('--requested-time');p.add_argument('--expected-location-id');p.add_argument('--server',default='http://localhost:9377')
    p.add_argument('--page-size',type=int,default=100);p.add_argument('--location-page-size',type=int,default=10)
    p.add_argument('--max-request-attempts',type=int,default=2);p.add_argument('--max-age-hours',type=float,default=DEFAULT_MAX_AGE_HOURS)
    p.add_argument('--request-delay',type=float,nargs=2,default=(1.,2.));p.add_argument('--retry-delay',type=float,nargs=2,default=(3.,6.))
    p.add_argument('--latitude',type=float,default=42.20);p.add_argument('--longitude',type=float,default=-83.20)
    p.add_argument('--timezone',default='America/Detroit');p.add_argument('--proxy-kind',default=os.environ.get('CAMOUFOX_PROXY_KIND',os.environ.get('CAMOFOX_PROXY_KIND')))
    p.add_argument('--require-headed',action='store_true')
    return p


def main():
    def interrupted(*_):raise KeyboardInterrupt
    signal.signal(signal.SIGTERM,interrupted)
    try: result=capture(parser().parse_args());print(json.dumps({'status':result['status'],'complete':result['complete'],'coverage':result['coverage']}));return 0
    except KeyboardInterrupt:return 130
    except Exception as error:print(json.dumps({'status':'failed','kind':getattr(error,'code',type(error).__name__)}));return 2


if __name__=='__main__':raise SystemExit(main())
