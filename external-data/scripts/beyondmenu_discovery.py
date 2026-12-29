"""One browser-session HTML request plus shared static inventory validation."""
from pathlib import Path
from datetime import datetime, timezone
import time

import requests

from beyondmenu_catalog import CatalogError, CatalogNotReady, RENDERED_CATALOG_JS, parse_catalog, validate_rendered
from beyondmenu_fulfillment import FulfillmentError, guarded_expression, html_state, verify_context
from beyondmenu_capture_control import BrowserRequestError
from beyondmenu_capture_storage import archive as store_artifact
from menu_capture_storage import atomic_json
from menu_virtualized_discovery import Observation, discover_static


POLICY = {'max_observations': 61, 'stable_frames': 2, 'min_observations': 3, 'timeout_s': 15}
SETTLE_S = .25
METHOD = 'beyondmenu_server_html_and_rendered_inventory_v1'

# REST has no navigation-response-body endpoint. This is an explicit extra GET
# in the existing browser session, not page.content()/outerHTML or a direct
# requests call. Record its URL/status and compare it with the mounted document.
DOCUMENT_JS = r'''(async () => {
  const requested_url=location.href,controller=new AbortController();
  const timer=setTimeout(()=>controller.abort(),15000);
  try {
    const response=await fetch(requested_url,{method:'GET',credentials:'same-origin',
      cache:'no-store',signal:controller.signal});
    return {method:'browser_session_document_get',requested_url,response_url:response.url,
      status:response.status,content_type:response.headers.get('content-type'),
      retry_after:response.headers.get('retry-after'),html:await response.text()};
  } catch(error) {return {method:'browser_session_document_get',requested_url,error:'document_request_failed'};}
  finally {clearTimeout(timer);}
})()'''


def archive(output, label, value):
    return store_artifact(output,'catalog',label,value,extension='.html' if isinstance(value,str) else '.json')


def check_request(document,artifact):
    if isinstance(document,dict) and (document.get('error')=='document_request_failed' or
            isinstance(document.get('status'),int) and document['status']!=200):
        raise BrowserRequestError(document.get('status'),artifact=artifact,retry_after=document.get('retry_after'))


def discover_catalog(client, tab, source_url, output, *, before_read=None, policy=None, settle=None,fulfillment=None,on_observation=None):
    state={'catalog':None,'capture':None,'evidence':{},'progress':{},'recorded':False}
    def record(complete):
        if on_observation is None or state['recorded']:return None
        state['recorded']=True
        return on_observation(state['capture'],state['catalog'],state['evidence'],state['progress'],complete,fulfillment)
    try:
        return _discover_catalog(client,tab,source_url,output,before_read=before_read,policy=policy,
            settle=settle,fulfillment=fulfillment,state=state,record=record)
    except BaseException as error:
        state['progress']={**state['progress'],'stop_reason':'interrupted' if isinstance(error,KeyboardInterrupt)
            else state['progress'].get('stop_reason') or 'discovery_failed'}
        record(False)
        raise


def _discover_catalog(client, tab, source_url, output, *, before_read, policy, settle,fulfillment,state,record):
    """Accept only stable current observations, never their accumulated union."""
    policy = {**POLICY, **(policy or {})}
    report_path = Path(str(output)+'.catalog.json')
    document = client.evaluate(tab, guarded_expression(DOCUMENT_JS,fulfillment), timeout=45)
    metadata = {key:value for key,value in document.items() if key!='html'} if isinstance(document, dict) else {'error':'invalid_document_response'}
    metadata['rating_observed_at'] = datetime.now(timezone.utc).isoformat()
    html = document.get('html') if isinstance(document, dict) else None
    source_artifact = archive(output, 'source', html) if isinstance(html, str) else None
    metadata_artifact = archive(output, 'document', metadata)
    state['evidence'].update(source_artifact=source_artifact,document_artifact=metadata_artifact)
    observations, latest = [], {}

    def publish(items=None, progress=None, **extra):
        if progress is not None:state['progress']=progress
        atomic_json(report_path, {'schema_version': 1, 'method': METHOD, 'source_url': source_url,
            'complete': False, 'source_artifact': source_artifact, 'document_artifact': metadata_artifact,
            'policy': {**policy, 'settle_s': SETTLE_S}, 'observations': observations,
            'traversal': progress, **extra})

    publish(status='source_received')
    try:
        check_request(document,source_artifact or metadata_artifact)
        if (not isinstance(document, dict) or document.get('status') != 200 or
                'text/html' not in str(document.get('content_type', '')).lower()):
            raise CatalogError('BeyondMenu document request did not return HTML successfully')
        catalog = parse_catalog(html, document.get('response_url'), source_url, observed_at=metadata['rating_observed_at'])
        state['catalog']=catalog
        if fulfillment is not None:
            verify_context(document.get('fulfillment_before'),fulfillment)
            verify_context(document.get('fulfillment_after'),fulfillment)
            verify_context(catalog['fulfillment_state'],fulfillment,source=True)
    except (CatalogError,FulfillmentError,BrowserRequestError) as error:
        publish(status='source_rejected', reason=str(error))
        raise

    def read():
        snapshot = client.evaluate(tab, RENDERED_CATALOG_JS)
        reference = archive(output, 'rendered', snapshot)
        state['evidence']['rendered_artifact']=reference
        observation = {'number': len(observations)+1, 'artifact': reference, 'status': 'received'}
        observations.append(observation)
        publish(status='checking_inventory')
        try:
            if fulfillment is not None:verify_context(snapshot.get('fulfillment_state'),fulfillment)
            capture = validate_rendered(catalog, snapshot, source_url)
        except CatalogNotReady as error:
            observation.update(status='not_ready', reason=str(error))
            return Observation([], {'ready': False, 'reason': str(error)})
        except (CatalogError,FulfillmentError) as error:
            observation.update(status='rejected', reason=str(error))
            raise
        observation.update(status='validated')
        latest.update(capture=capture, snapshot=snapshot)
        state['capture']=capture
        return Observation(capture['result'], {'ready': True, 'sections': capture['sections'],
                                             'restaurant': capture['restaurant']})

    result = discover_static(read, lambda item:(item['section_id'], item['item_id']),
        **policy, before_read=before_read, ready=lambda observation: observation.info['ready'],
        on_progress=publish, settle=settle or (lambda:time.sleep(SETTLE_S)),
        browser_errors=(requests.RequestException,))
    if result.error is not None:
        raise result.error
    if result.progress['stop_reason'] != 'inventory_stable':
        raise CatalogNotReady('BeyondMenu inventory validation incomplete: '+result.progress['stop_reason'])
    proof = {'schema_version': 1, 'method': METHOD, 'source_url': source_url,
        'source_artifact': source_artifact, 'document_artifact': metadata_artifact,
        'observations': observations, 'traversal': result.progress,
        'policy': {**policy, 'settle_s': SETTLE_S}, 'inventory': latest['capture']['inventory'],
        'fulfillment':fulfillment}
    pointer=record(True)
    if pointer is not None:proof.update(observation=pointer,observation_system=True)
    proof_artifact = archive(output, 'inventory-proof', proof)
    capture = latest['capture']
    if pointer is not None:capture['observation']=pointer
    capture.update(complete=False, catalog_complete=True,
        final_url=latest['snapshot']['restaurant']['url'], raw_artifact=source_artifact,
        completion={'scope': 'served_document', 'inventory_complete': True,
                    'options_complete': False, 'fulfillment_complete': False, 'artifact': proof_artifact})
    publish(status='inventory_validated', inventory_complete=True,
            accepted_artifact=proof_artifact, progress=result.progress)
    return capture


def verify_server_context(client,tab,fulfillment,output,*,catalog_capture=None,on_observation=None):
    document=client.evaluate(tab,guarded_expression(DOCUMENT_JS,fulfillment),timeout=45)
    if isinstance(document,dict) and isinstance(document.get('html'),str):
        reference=archive(output,'final-context-source',document['html'])
    else:reference=archive(output,'final-context-rejected',document)
    metadata={k:v for k,v in document.items() if k!='html'} if isinstance(document,dict) else {}
    metadata['source_artifact']=reference
    archive(output,'final-context',metadata)
    check_request(document,reference)
    if not isinstance(document,dict) or document.get('status')!=200:
        raise FulfillmentError('Cannot verify final server ordering context')
    verify_context(document.get('fulfillment_before'),fulfillment)
    verify_context(document.get('fulfillment_after'),fulfillment)
    state=html_state(document.get('html'),document.get('response_url'))
    verify_context(state,fulfillment,source=True)
    if catalog_capture is not None:
        from beyondmenu_observation_history import source_matches
        catalog=parse_catalog(document['html'],document['response_url'],catalog_capture['source_url'])
        if not source_matches(catalog,catalog_capture):
            if on_observation is not None:
                on_observation(None,catalog,{'source_artifact':reference},
                    {'stop_reason':'final_catalog_changed'},False,fulfillment)
            raise CatalogNotReady('BeyondMenu catalog changed during detail capture')
    return {'source_artifact':reference,'state':state}
