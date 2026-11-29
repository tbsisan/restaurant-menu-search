"""Clover adapter for shared static discovery; retain every rejected observation."""
from pathlib import Path

import requests

from clover_catalog import CatalogError, CatalogNotReady
from clover_fulfillment import FulfillmentError
from clover_browser_interactions import dismiss_known_blockers
from clover_capture_control import BrowserResponseError
from clover_capture_storage import DISCOVERY_METHOD, archive, fingerprint, rebuild
from menu_capture_storage import atomic_json
from menu_virtualized_discovery import Observation, discover_static

POLICY = {'max_observations':61, 'stable_frames':2, 'min_observations':3, 'timeout_s':15}
SETTLE_S = .25


def discover_menu(client, tab, expression, output, source_url, *, include_options=True,
                  pacing, label, policy=None, mode=None,on_observation=None):
    policy = {**POLICY, **(policy or {})}
    observations, latest = [], {}
    last_snapshot=None;last_artifact=None
    observation_started=False;last_progress={}
    progress_path = Path(str(output)+'.discovery.json')

    def publish(items=None, progress=None):
        nonlocal observation_started,last_progress
        if progress is not None:last_progress=progress
        atomic_json(progress_path, {'schema_version':1, 'method':DISCOVERY_METHOD,
            'source_url':source_url, 'attempt_label':label, 'complete':False,
            'policy':{**policy, 'settle_s':SETTLE_S}, 'observations':observations,
            'traversal':progress})
        if on_observation is not None and progress and progress.get('phase')=='finished' and progress.get('stop_reason')!='inventory_stable':
            observation_started=True
            on_observation(latest.get('capture'),latest.get('snapshot',last_snapshot),
                latest.get('artifact',last_artifact),progress,False)

    def read():
        nonlocal last_snapshot,last_artifact
        try:snapshot = client.evaluate(tab, expression)
        except RuntimeError as error:
            raise BrowserResponseError('Camoufox evaluation response was unusable') from error
        reference = archive(output,'catalog-snapshot' if on_observation is not None else label+'-snapshot',snapshot)
        last_snapshot,last_artifact=snapshot,reference
        observation = {'number':len(observations)+1, 'artifact':reference, 'status':'received'}
        observations.append(observation)
        publish()  # Retain evidence before interpreting any source fields.
        if isinstance(snapshot,dict) and snapshot.get('known_blocker') is not None:
            observation.update(status='blocker_cleared',dismissed=dismiss_known_blockers(client,tab))
            return Observation([],{'ready':False,'reason':'recognized_blocker_cleared'})
        try:
            capture = rebuild(snapshot, source_url, include_options)
            if mode is not None and not (capture['fulfillment'].get('verified') is True and
                                        capture['fulfillment'].get('mode')==mode):
                raise FulfillmentError('Clover fulfillment changed or could not be verified as '+mode)
        except CatalogNotReady as error:
            observation.update(status='not_ready', reason=str(error))
            return Observation([], {'ready':False, 'reason':str(error)})
        except CatalogError as error:
            observation.update(status='rejected', error_type=type(error).__name__, reason=str(error))
            raise
        observation.update(status='validated', signature=fingerprint(capture))
        latest.update(capture=capture, snapshot=snapshot, artifact=reference)
        return Observation(capture['items'], {'ready':True, 'signature':observation['signature']})

    publish()
    try:
        result = discover_static(read, lambda item:(item['section_id'], item['item_id']),
            **policy, ready=lambda observation:observation.info['ready'], on_progress=publish,
            settle=lambda:pacing.pause('static_discovery'), browser_errors=(requests.RequestException,))
    except KeyboardInterrupt:
        # SIGINT may arrive immediately after a durable progress write, while
        # the shared loop is still inside its publisher. Do not replay a
        # history callback which already started committing.
        if on_observation is not None and not observation_started:
            on_observation(latest.get('capture'),latest.get('snapshot',last_snapshot),
                latest.get('artifact',last_artifact),{**last_progress,'stop_reason':'interrupted'},False)
        raise
    if result.error is not None:raise result.error
    if result.progress['stop_reason'] != 'inventory_stable':
        raise CatalogNotReady('Clover catalog did not become ready: '+result.progress['stop_reason'])
    # Shared discovery accumulates historical items. Publish the latest complete
    # snapshot, never that union (which can contain items removed during load).
    proof = {'schema_version':1, 'method':DISCOVERY_METHOD, 'source_url':source_url,
        'options_captured':include_options, 'policy':{**policy, 'settle_s':SETTLE_S},
        'traversal':result.progress, 'observations':observations}
    capture = latest['capture']
    capture['raw_artifact']=latest['artifact']
    if on_observation is not None:
        pointer=on_observation(capture,latest['snapshot'],latest['artifact'],result.progress,True)
        capture['observation']=pointer
        proof.update(observation=pointer,observation_system=True)
    capture.update(raw_artifact=latest['artifact'], complete=include_options,
        completion={'schema_version':1, 'method':DISCOVERY_METHOD, 'scope':'catalog',
            'inventory_complete':True, 'options_complete':include_options,
            'artifact':archive(output, label+'-inventory-proof', proof)})
    return capture, latest['snapshot']
